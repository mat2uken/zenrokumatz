/*
 * stb_linux_pipe.c - fMP4 を標準入力から受け、dtv_android と同じ HTTP で配信する
 *
 * Android 版は MediaCodec が作ったサンプルを fmp4_sink が断片化し、RamSpool に
 * 積んで stb_http で配信する。Linux 版では ffmpeg が同じ fMP4（ftyp + moov +
 * moof/mdat の繰り返し）を吐けるので、ここでは断片の切り出しだけを行う。
 *
 *   ffmpeg ... -movflags +frag_keyframe+empty_moov+default_base_moof -f mp4 pipe:1
 *        | stb_linux_pipe --port 40774 --allowed-ip 192.168.99.80
 *
 * 端末のストレージには書かない。積む先は RamSpool（メモリ）だけ。
 */
#define _GNU_SOURCE
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <arpa/inet.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <time.h>

#include "feature_tap.h"
#include "mdns_announce.h"
#include "ram_spool.h"
#include "stb_http.h"

static volatile int g_stop;

/* CM feature sideband; see feature_tap.c. */
static FeatureTap g_feat;

/*
 * Program boundary. dtv_android writes a top level "pixb" box in front of the
 * fragment that starts a new program so the NAS recorder can close the
 * previous one. eit_watch supplies the program identity; this process turns a
 * change into the box.
 */
typedef struct {
    int service_id;
    int event_id;
    int64_t start_ms;
    int64_t duration_ms;
    int64_t wall_ms;
    char name[256];
    int continues;
    int stops;
    int valid;
} ProgramInfo;

static ProgramInfo g_program;
static int g_have_program;
static time_t g_last_boundary_at;
static uint32_t g_last_events[4];

/* Zero is not an event ID. Retain only the four most recent boundaries. */
static int recent_event(uint32_t event)
{
    if (!event)
        return 0;
    for (size_t i = 0; i < sizeof(g_last_events) / sizeof(g_last_events[0]); i++)
        if (event == g_last_events[i])
            return 1;
    return 0;
}

static void remember_event(uint32_t event)
{
    memmove(g_last_events + 1, g_last_events, sizeof(g_last_events) - sizeof(g_last_events[0]));
    g_last_events[0] = event;
}

/*
 * 「別の番組になったか」だけを判断する。
 *
 * eit_watch は番組の開始時刻が現在時刻に一致するイベントを採る。番組表の
 * 開始時刻にまだ変わっていないだけの番組が混ざると、同じ番組を別イベント
 * として短く報告してしまう。そのたびに区切ると 1 番組が 3〜4 本に分かれる。
 *
 * - EIT が番組の継続（後続セクションあり）を示していれば、別イベントでも
 *   同じ番組として扱う。継続を知った後は 0x00 のセクションが少し続いても
 *   継続のままとする（長い番組の先頭セクションは 0x00 になる）。
 * - 継続が分からないときは、開始時刻が以前より後ろへ動いた場合だけ
 *   次の番組と扱う。
 * - 開始時刻が同じままなら、番組名の揺れだけなので分けない。
 * - 開始時刻が分からないときは、イベント ID の変化で判断する。
 */
static int program_changed(const ProgramInfo *prev, const ProgramInfo *cur)
{
    if (cur->event_id == prev->event_id)
        return 0;
    if (cur->continues)
        return 0;
    if (cur->start_ms > 0 && prev->start_ms > 0)
        return cur->start_ms > prev->start_ms;
    return 1;
}

static void read_program_file(const char *path, ProgramInfo *out)
{
    if (!path)
        return;
    FILE *f = fopen(path, "r");
    if (!f)
        return;
    ProgramInfo p = {0};
    char line[512];
    while (fgets(line, sizeof(line), f)) {
        size_t n = strlen(line);
        while (n > 0 && (line[n - 1] == '\n' || line[n - 1] == '\r'))
            line[--n] = '\0';
        if (!strncmp(line, "service=", 8)) p.service_id = atoi(line + 8);
        else if (!strncmp(line, "event=", 6)) p.event_id = atoi(line + 6);
        else if (!strncmp(line, "start=", 6)) p.start_ms = atoll(line + 6);
        else if (!strncmp(line, "duration=", 9)) p.duration_ms = atoll(line + 9);
        else if (!strncmp(line, "wall=", 5)) p.wall_ms = atoll(line + 5);
        else if (!strncmp(line, "continues=", 10)) p.continues = atoi(line + 10);
        else if (!strncmp(line, "stops=", 6)) p.stops = atoi(line + 6);
        else if (!strncmp(line, "name=", 5)) snprintf(p.name, sizeof(p.name), "%s", line + 5);
    }
    fclose(f);
    if (p.service_id > 0 && p.event_id > 0) {
        p.valid = 1;
        *out = p;
    }
}

/*
 * moof の中に映像トラックの traf があるか。ffmpe は音声だけの moof を
 * 出すことがあり、そこで番組を区切るとセグメントの音声だけが前倒しに
 * なり、A/V の長さがずれる。区切りは映像を含む moof に限る。
 */
static int moof_has_video(const uint8_t *body, size_t len)
{
    size_t off = 0;
    while (off + 8 <= len) {
        uint32_t size = ((uint32_t)body[off] << 24) | ((uint32_t)body[off+1] << 16) |
                        ((uint32_t)body[off+2] << 8) | body[off+3];
        if (size < 8 || off + size > len)
            break;
        if (memcmp(body + off + 4, "traf", 4) == 0) {
            const uint8_t *t = body + off + 8;
            size_t tlen = size - 8;
            size_t toff = 0;
            while (toff + 8 <= tlen) {
                uint32_t ts = ((uint32_t)t[toff] << 24) | ((uint32_t)t[toff+1] << 16) |
                              ((uint32_t)t[toff+2] << 8) | t[toff+3];
                if (ts < 8 || toff + ts > tlen)
                    break;
                if (memcmp(t + toff + 4, "tfhd", 4) == 0 && ts >= 16) {
                    /*
                     * tfhd layout: size(4) type(4) version+flags(4) track_id(4).
                     * Reading at +8 returned the version flags, so the video
                     * track was never recognised and no programme boundary was
                     * ever emitted.
                     */
                    uint32_t track = ((uint32_t)t[toff+12] << 24) | ((uint32_t)t[toff+13] << 16) |
                                     ((uint32_t)t[toff+14] << 8) | t[toff+15];
                    if (track == 1)     /* ffmpeg: 1=video, 2=audio */
                        return 1;
                }
                toff += ts;
            }
        }
        off += size;
    }
    return 0;
}

/* 44 バイトの pixb ボックス。レイアウトは dtv_android の emit_boundary_box と同じ。 */
static void build_boundary_box(const ProgramInfo *p, uint8_t box[44])
{
    memset(box, 0, 44);
    box[3] = 44;
    memcpy(box + 4, "pixb", 4);
    box[8] = 1;
    box[12] = (uint8_t)(p->service_id >> 8);
    box[13] = (uint8_t)p->service_id;
    box[14] = (uint8_t)(p->event_id >> 8);
    box[15] = (uint8_t)p->event_id;
    for (int i = 0; i < 8; i++) {
        box[20 + i] = (uint8_t)((uint64_t)p->start_ms >> (56 - 8 * i));
        box[28 + i] = (uint8_t)((uint64_t)p->duration_ms >> (56 - 8 * i));
        box[36 + i] = (uint8_t)((uint64_t)p->wall_ms >> (56 - 8 * i));
    }
}

/*
 * 番組名を運ぶ pixn ボックス。pixb の直後に置き、ペイロードは UTF-8 の
 * 番組名そのまま（終端なし）。名前が空のときは箱を作らない。
 * 録画側は pixb で番組を切り、pixn でその番組の名前を知る。
 */
static size_t build_name_box(const ProgramInfo *p, uint8_t *box, size_t cap)
{
    size_t n = strlen(p->name);
    if (n == 0 || 8 + n > cap)
        return 0;
    uint32_t size = (uint32_t)(8 + n);
    box[0] = (uint8_t)(size >> 24);
    box[1] = (uint8_t)(size >> 16);
    box[2] = (uint8_t)(size >> 8);
    box[3] = (uint8_t)size;
    memcpy(box + 4, "pixn", 4);
    memcpy(box + 8, p->name, n);
    return 8 + n;
}

static void on_sig(int sig)
{
    (void)sig;
    g_stop = 1;
}

/* Picks the IPv4 address of the interface that carries the LAN. */
static int primary_ipv4(struct in_addr *out)
{
    struct ifaddrs *list = NULL;
    if (getifaddrs(&list) != 0)
        return -1;
    int found = -1;
    for (struct ifaddrs *ifa = list; ifa; ifa = ifa->ifa_next) {
        if (!ifa->ifa_addr || ifa->ifa_addr->sa_family != AF_INET)
            continue;
        if (!(ifa->ifa_flags & IFF_UP) || (ifa->ifa_flags & IFF_LOOPBACK))
            continue;
        struct sockaddr_in *sin = (struct sockaddr_in *)ifa->ifa_addr;
        if (strncmp(ifa->ifa_name, "eth", 3) == 0) {
            *out = sin->sin_addr;
            found = 0;
            break;
        }
        if (found != 0) {
            *out = sin->sin_addr;
            found = 0;
        }
    }
    freeifaddrs(list);
    return found;
}

/*
 * Instance name from the address, in the same form the Android build uses so
 * the NAS shows one entry per box. Two boxes on the same /24 must not announce
 * the same name or they hide each other.
 */
static void instance_name(struct in_addr ip, char *out, size_t size)
{
    const uint8_t *b = (const uint8_t *)&ip.s_addr;
    snprintf(out, size, "pixstb-%02x%02x%02x%02x", b[0], b[1], b[2], b[3]);
}

/* 標準入力から len バイト読み切る。戻り値: 0=成功, -1=EOF/エラー */
static int read_full(int fd, void *buf, size_t len)
{
    uint8_t *p = buf;
    size_t got = 0;
    while (got < len) {
        ssize_t n = read(fd, p + got, len - got);
        if (n < 0) {
            if (errno == EINTR) {
                if (g_stop)
                    return -1;
                continue;
            }
            return -1;
        }
        if (n == 0)
            return -1;
        got += (size_t)n;
    }
    return 0;
}

static uint32_t rd32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static uint64_t rd64(const uint8_t *p)
{
    return ((uint64_t)rd32(p) << 32) | (uint64_t)rd32(p + 4);
}

/*
 * ボックスをひとつ読む。ヘッダは caller が読み済みの前提で、
 * 本体だけを buf へ読む。size にはヘッダ込みの総長を返す。
 */
static int read_box_body(int fd, uint8_t *hdr, uint64_t *total_size,
                         uint8_t **body, size_t *body_len)
{
    uint64_t size = rd32(hdr);
    size_t hdr_len = 8;

    if (size == 1) {
        uint8_t ext[8];
        if (read_full(fd, ext, sizeof(ext)) != 0)
            return -1;
        size = rd64(ext);
        hdr_len = 16;
    } else if (size == 0) {
        /* ファイル末尾まで。ライブ用途では来ない想定。 */
        return -1;
    }
    if (size < hdr_len || size > (64u * 1024 * 1024))
        return -1;

    size_t n = (size_t)(size - hdr_len);
    uint8_t *p = malloc(n ? n : 1);
    if (!p)
        return -1;
    if (n && read_full(fd, p, n) != 0) {
        free(p);
        return -1;
    }
    *total_size = size;
    *body = p;
    *body_len = n;
    return 0;
}


/*
 * 映像トラックの tfdt（その断片の先頭サンプルの復号時刻）を返す。
 * 解析側のレコードをこの時刻に合わせると、エンコーダーがフレームを
 * 落としても両者の時間軸が離れない。
 */
static int moof_video_tfdt(const uint8_t *body, size_t len, int64_t *out)
{
    size_t off = 0;
    while (off + 8 <= len) {
        uint32_t size = ((uint32_t)body[off] << 24) | ((uint32_t)body[off+1] << 16) |
                        ((uint32_t)body[off+2] << 8) | body[off+3];
        if (size < 8 || off + size > len)
            break;
        if (memcmp(body + off + 4, "traf", 4) == 0) {
            const uint8_t *t = body + off + 8;
            size_t tlen = size - 8;
            size_t toff = 0;
            int video = 0;
            int64_t when = -1;
            while (toff + 8 <= tlen) {
                uint32_t ts = ((uint32_t)t[toff] << 24) | ((uint32_t)t[toff+1] << 16) |
                              ((uint32_t)t[toff+2] << 8) | t[toff+3];
                if (ts < 8 || toff + ts > tlen)
                    break;
                if (memcmp(t + toff + 4, "tfhd", 4) == 0 && ts >= 16) {
                    uint32_t track = ((uint32_t)t[toff+12] << 24) | ((uint32_t)t[toff+13] << 16) |
                                     ((uint32_t)t[toff+14] << 8) | t[toff+15];
                    if (track == 1)
                        video = 1;
                } else if (memcmp(t + toff + 4, "tfdt", 4) == 0 && ts >= 16) {
                    int version = t[toff + 8];
                    if (version == 1 && ts >= 20) {
                        when = 0;
                        for (int i = 0; i < 8; i++)
                            when = (when << 8) | t[toff + 12 + i];
                    } else {
                        when = 0;
                        for (int i = 0; i < 4; i++)
                            when = (when << 8) | t[toff + 12 + i];
                    }
                }
                toff += ts;
            }
            if (video && when >= 0) {
                *out = when;
                return 1;
            }
        }
        off += size;
    }
    return 0;
}

/* moov から映像トラックの timescale を採る。 */
static uint32_t g_video_timescale;

static uint32_t box_size_at(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | p[3];
}

/* mdia の中の hdlr と mdhd を読み、映像トラックなら timescale を返す。 */
static uint32_t mdia_video_timescale(const uint8_t *p, size_t len)
{
    size_t off = 0;
    int video = 0;
    uint32_t scale = 0;
    while (off + 8 <= len) {
        uint32_t size = box_size_at(p + off);
        if (size < 8 || off + size > len)
            break;
        const uint8_t *body = p + off + 8;
        size_t blen = size - 8;
        if (memcmp(p + off + 4, "hdlr", 4) == 0 && blen >= 12) {
            /* size(4) type(4) version+flags(4) pre_defined(4) handler(4) */
            if (memcmp(body + 8, "vide", 4) == 0)
                video = 1;
        } else if (memcmp(p + off + 4, "mdhd", 4) == 0 && blen >= 16) {
            int version = body[0];
            size_t at = version == 1 ? 20 : 12;
            if (at + 4 <= blen)
                scale = box_size_at(body + at);
        }
        off += size;
    }
    return video ? scale : 0;
}

static void moov_timescale(const uint8_t *body, size_t len)
{
    if (g_video_timescale > 0)
        return;
    size_t off = 0;
    while (off + 8 <= len) {
        uint32_t size = box_size_at(body + off);
        if (size < 8 || off + size > len)
            break;
        if (memcmp(body + off + 4, "trak", 4) == 0) {
            const uint8_t *t = body + off + 8;
            size_t tlen = size - 8;
            size_t toff = 0;
            while (toff + 8 <= tlen) {
                uint32_t ts = box_size_at(t + toff);
                if (ts < 8 || toff + ts > tlen)
                    break;
                if (memcmp(t + toff + 4, "mdia", 4) == 0) {
                    uint32_t scale = mdia_video_timescale(t + toff + 8, ts - 8);
                    if (scale > 0) {
                        g_video_timescale = scale;
                        return;
                    }
                }
                toff += ts;
            }
        }
        off += size;
    }
}

/* 初期化セグメント（ftyp + moov）を組み立てるための可変バッファ */
typedef struct {
    uint8_t *data;
    size_t size;
    size_t cap;
} Buf;

static int buf_append(Buf *b, const void *src, size_t n)
{
    if (b->size + n > b->cap) {
        size_t ncap = b->cap ? b->cap : 65536;
        while (ncap < b->size + n)
            ncap *= 2;
        uint8_t *p = realloc(b->data, ncap);
        if (!p)
            return -1;
        b->data = p;
        b->cap = ncap;
    }
    memcpy(b->data + b->size, src, n);
    b->size += n;
    return 0;
}

/* Adapts buf_append() to the feature tap's append callback. */
static int append_to_frag(void *ctx, const void *data, size_t len)
{
    return buf_append((Buf *)ctx, data, len);
}

int main(int argc, char **argv)
{
    int port = 40774;
    const char *allowed_ip = NULL;
    size_t spool_mb = 192;
    const char *channel = "";
    const char *display = "X96Max-P";
    const char *program_file = "/dev/shm/pix/program.txt";
    const char *epg_file = "/dev/shm/pix/epg.json";
    const char *logo_dir = "/var/lib/pix/logos";
    const char *feature_file = "";
    const char *feature_audio_file = "";
    const char *feature_black_file = "";
    size_t feature_max_mb = 384;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
            port = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--allowed-ip") == 0 && i + 1 < argc) {
            allowed_ip = argv[++i];
        } else if (strcmp(argv[i], "--spool-mb") == 0 && i + 1 < argc) {
            spool_mb = (size_t)atoi(argv[++i]);
        } else if (strcmp(argv[i], "--channel") == 0 && i + 1 < argc) {
            channel = argv[++i];
        } else if (strcmp(argv[i], "--display") == 0 && i + 1 < argc) {
            display = argv[++i];
        } else if (strcmp(argv[i], "--program-file") == 0 && i + 1 < argc) {
            program_file = argv[++i];
        } else if (strcmp(argv[i], "--epg-file") == 0 && i + 1 < argc) {
            epg_file = argv[++i];
        } else if (strcmp(argv[i], "--logo-dir") == 0 && i + 1 < argc) {
            logo_dir = argv[++i];
        } else if (strcmp(argv[i], "--feature-file") == 0 && i + 1 < argc) {
            feature_file = argv[++i];
        } else if (strcmp(argv[i], "--feature-audio-file") == 0 && i + 1 < argc) {
            feature_audio_file = argv[++i];
        } else if (strcmp(argv[i], "--feature-black-file") == 0 && i + 1 < argc) {
            feature_black_file = argv[++i];
        } else if (strcmp(argv[i], "--feature-max-mb") == 0 && i + 1 < argc) {
            feature_max_mb = (size_t)atoi(argv[++i]);
        } else {
            fprintf(stderr, "usage: %s [--port N] [--allowed-ip LIST] "
                            "[--spool-mb N] [--channel NAME] [--display NAME] "
                            "[--program-file PATH] [--epg-file PATH] "
                            "[--feature-file PATH] [--feature-audio-file PATH] "
                            "[--feature-black-file PATH] [--feature-max-mb N] "
                            "[--logo-dir DIR]\n",
                    argv[0]);
            return 2;
        }
    }

    feature_tap_init(&g_feat, feature_file, feature_audio_file, feature_black_file,
                     feature_max_mb * 1024 * 1024);

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);
    signal(SIGPIPE, SIG_IGN);

    RamSpool *spool = ram_spool_create(spool_mb * 1024 * 1024);
    if (!spool) {
        fprintf(stderr, "cannot create the spool\n");
        return 1;
    }

    StbHttpConfig cfg = {
        .port = port,
        .allowed_ip = allowed_ip,
        .spool = spool,
        .stop_flag = &g_stop,
        .idle_timeout_sec = 0,
        .program_path = program_file,
        .epg_path = epg_file,
        .logo_dir = logo_dir,
    };
    StbHttpServer *srv = stb_http_start(&cfg);
    if (!srv) {
        fprintf(stderr, "cannot listen on port %d\n", port);
        ram_spool_destroy(spool);
        return 1;
    }
    fprintf(stderr, "stb_linux_pipe: HTTP on 0.0.0.0:%d, spool %zu MB, channel '%s'\n",
            port, spool_mb, channel);

    /*
     * Announce the _pixstb._tcp service the NAS manager listens for. The
     * network may still be coming up when init starts us, so retry for a
     * while before giving up; discovery is optional and the HTTP server keeps
     * working without it.
     */
    MdnsAnnouncer *mdns = NULL;
    char host[64];
    struct in_addr addr;
    for (int attempt = 0; attempt < 60 && !g_stop; attempt++) {
        if (primary_ipv4(&addr) == 0) {
            instance_name(addr, host, sizeof(host));
            MdnsAnnounceConfig acfg = {
                .port = port,
                .host = host,
                .display = display,
                .channel = atoi(channel),
                .addr = addr,
            };
            mdns = mdns_announce_start(&acfg);
            if (mdns) {
                char ip[32];
                inet_ntop(AF_INET, &addr, ip, sizeof(ip));
                fprintf(stderr, "stb_linux_pipe: announced %s as '%s' at %s:%d\n",
                        host, display, ip, port);
                break;
            }
        }
        sleep(2);
    }
    if (!mdns)
        fprintf(stderr, "stb_linux_pipe: no IPv4 address; mDNS stays off\n");

    Buf init = {0};
    Buf frag = {0};
    uint32_t seq = 0;
    int have_init = 0;

    uint8_t hdr[16];
    while (!g_stop) {
        if (read_full(STDIN_FILENO, hdr, 8) != 0)
            break;

        char type[5] = {0};
        memcpy(type, hdr + 4, 4);

        uint64_t total = 0;
        uint8_t *body = NULL;
        size_t body_len = 0;
        if (read_box_body(STDIN_FILENO, hdr, &total, &body, &body_len) != 0) {
            fprintf(stderr, "stb_linux_pipe: bad box '%s'\n", type);
            free(body);
            break;
        }

        /*
         * ftyp と moov は初期化セグメント、moof と mdat は断片。
         * 断片は moof で開始し、続く mdat までを 1 単位として積む。
         */
        if (strcmp(type, "ftyp") == 0 || strcmp(type, "moov") == 0) {
            if (frag.size > 0) {
                /* 途中で初期化セグメントが来たら、溜めていた断片は捨てる */
                frag.size = 0;
            }
            if (buf_append(&init, hdr, 8) != 0 ||
                (body_len && buf_append(&init, body, body_len) != 0)) {
                free(body);
                break;
            }
            if (strcmp(type, "moov") == 0 && body_len > 0)
                moov_timescale(body, body_len);
            if (strcmp(type, "moov") == 0 && init.size > 0 && !have_init) {
                if (ram_spool_set_init(spool, init.data, init.size) == 0) {
                    fprintf(stderr, "stb_linux_pipe: init segment %zu bytes\n",
                            init.size);
                    have_init = 1;
                }
            }
        } else if (strcmp(type, "moof") == 0) {
            if (have_init) {
                frag.size = 0;
                /*
                 * Feature sideband. Only a reader that asked for features gets
                 * these boxes, and a failure here must never stop the capture:
                 * the records are dropped and counted instead.
                 */
                feature_tap_poll(&g_feat);
                /*
                 * A new reader starts from this fragment. Records collected
                 * before it describe media that was never sent, so move the
                 * sideband timeline to start here and stay in step with the
                 * file the recorder is building.
                 */
                if (stb_http_take_feature_restart(srv)) {
                    feature_tap_rebase(&g_feat);
                    fprintf(stderr, "stb_linux_pipe: sideband aligned to the reader\n");
                }
                /*
                 * Anchor only when records are waiting. An anchor that outlives
                 * its fragment would move a much later batch by a stale amount.
                 */
                if (g_video_timescale > 0 && feature_tap_pending(&g_feat) > 0) {
                    int64_t ticks = 0;
                    if (moof_video_tfdt(body, body_len, &ticks))
                        feature_tap_set_anchor(&g_feat,
                                               ticks * 1000000 / g_video_timescale);
                }
                if (stb_http_feature_version(srv) > 0) {
                    if (feature_tap_build_boxes(&g_feat, append_to_frag, &frag) < 0)
                        fprintf(stderr, "stb_linux_pipe: cannot append pixf\n");
                } else {
                    feature_tap_discard(&g_feat);
                }
                /*
                 * A new program has to be announced before the fragment that
                 * carries it. The recorder cuts on these boxes.
                 */
                ProgramInfo cur;
                memset(&cur, 0, sizeof(cur));
                read_program_file(program_file, &cur);
                /*
                 * 同じ番組のまま名前だけ後から分かることがある（EIT の
                 * セクションによっては記述子が付かない）。継続が分かって
                 * いる番組では、別イベントに見えても同じセグメントの名前
                 * として送り直す。録画側は同じイベントの pixb では分割せず、
                 * 別イベントの pixb では分割してしまうので、ここで区切ると
                 * 1 番組が数本に分かれる。直近に区切った番組へ戻る揺れも
                 * 同じ理由で区切らない。
                 */
                int same_program = g_have_program && cur.valid &&
                                   !program_changed(&g_program, &cur);
                int name_update = same_program && cur.name[0] &&
                                  strcmp(cur.name, g_program.name) != 0;
                if (name_update && moof_has_video(body, body_len)) {
                    uint8_t box[44];
                    build_boundary_box(&cur, box);
                    if (buf_append(&frag, box, sizeof(box)) == 0) {
                        uint8_t nb[8 + 256];
                        size_t nl = build_name_box(&cur, nb, sizeof(nb));
                        if (nl > 0)
                            buf_append(&frag, nb, nl);
                        snprintf(g_program.name, sizeof(g_program.name), "%s", cur.name);
                        fprintf(stderr, "stb_linux_pipe: name update service=%d event=%d name=%s\n",
                                cur.service_id, cur.event_id, cur.name);
                    }
                }

                int recent = same_program || recent_event(cur.event_id);
                /*
                 * 別イベントに見える切り替わりは、番組が本当に変わったのか
                 * EIT の揺れなのかを後から確かめられるよう、根拠を残す。
                 * 直近に区切った番組へ戻る揺れを無視するときも同じ記録を残す。
                 */
                if (cur.valid && g_have_program &&
                    cur.event_id != g_program.event_id &&
                    moof_has_video(body, body_len)) {
                    fprintf(stderr,
                            "stb_linux_pipe: event switch from=%d(%lld,%d) "
                            "to=%d(%lld,%d) name=%d cut=%d\n",
                            g_program.event_id, (long long)g_program.start_ms,
                            g_program.continues, cur.event_id,
                            (long long)cur.start_ms, cur.continues,
                            name_update, recent ? 0 : 1);
                }
                if (cur.valid && !recent &&
                    moof_has_video(body, body_len)) {
                    uint8_t box[44];
                    build_boundary_box(&cur, box);
                    if (buf_append(&frag, box, sizeof(box)) == 0) {
                        /*
                         * 番組名も同じ切れ目に載せる。録画側は EPG サービス
                         * に頼らず、この箱だけでファイル名を決められる。
                         */
                        uint8_t name_box[8 + 256];
                        size_t name_len = build_name_box(&cur, name_box,
                                                         sizeof(name_box));
                        if (name_len > 0)
                            buf_append(&frag, name_box, name_len);
                        if (g_have_program)
                            remember_event(g_program.event_id);
                        g_program = cur;
                        g_have_program = 1;
                        fprintf(stderr, "stb_linux_pipe: boundary service=%d event=%d name=%s\n",
                                cur.service_id, cur.event_id, cur.name);
                        /*
                         * The recorder opens a new sidecar for the next
                         * programme. Records still buffered here belong to the
                         * programme that just ended; flushing them would make
                         * the new sidecar cover more time than its media.
                         */
                        feature_tap_rebase(&g_feat);
                    }
                }
                if (buf_append(&frag, hdr, 8) != 0 ||
                    (body_len && buf_append(&frag, body, body_len) != 0)) {
                    free(body);
                    break;
                }
            }
        } else if (strcmp(type, "mdat") == 0) {
            if (have_init && frag.size > 0) {
                if (buf_append(&frag, hdr, 8) != 0 ||
                    (body_len && buf_append(&frag, body, body_len) != 0)) {
                    free(body);
                    break;
                }
                if (ram_spool_push(spool, seq, frag.data, frag.size) == 0) {
                    seq++;
                    if ((seq % 20) == 0) {
                        size_t used = 0, maxb = 0, count = 0;
                        uint64_t pushed = 0, dropped = 0;
                        ram_spool_stats(spool, &used, &maxb, &pushed, &dropped,
                                        &count);
                        fprintf(stderr,
                                "stb_linux_pipe: %u fragments, spool %.1f/%.0f MB, "
                                "dropped=%llu\n",
                                seq, used / 1048576.0, maxb / 1048576.0,
                                (unsigned long long)dropped);
                    }
                }
                frag.size = 0;
            }
        }
        free(body);
    }

    fprintf(stderr, "stb_linux_pipe: input closed after %u fragments\n", seq);
    if (mdns)
        mdns_announce_stop(mdns);
    free(init.data);
    free(frag.data);
    stb_http_stop(srv);
    ram_spool_destroy(spool);
    return 0;
}
