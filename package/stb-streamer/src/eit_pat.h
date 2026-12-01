/* PAT evidence shared by the offline inspector and the opt-in live selector. */
#ifndef EIT_PAT_H
#define EIT_PAT_H

#include <stddef.h>
#include <stdint.h>

static int current_long_section(const uint8_t *sec, size_t len)
{
    return len >= 8 && (sec[1] & 0xb0) == 0xb0 && (sec[5] & 0xc1) == 0xc1 && sec[6] <= sec[7];
}

/* Call only for PID 0 / table 0, after the demux has checked the CRC. */
typedef struct {
    int ts_id, version, number, last_section;
    int pmt_pid, target_rows, conflicting_pids;
} PatSection;

static int pat_decode(const uint8_t *sec, size_t len, int service_id, PatSection *out)
{
    if (!current_long_section(sec, len) || len < 12 || len > 1024 ||
        (len - 12) % 4 || (sec[1] & 0xf0) != 0xb0)
        return 0;
    PatSection row = {
        .ts_id = (sec[3] << 8) | sec[4], .version = (sec[5] >> 1) & 0x1f,
        .number = sec[6], .last_section = sec[7], .pmt_pid = -1,
    };
    for (size_t i = 8; i < len - 4; i += 4) {
        int sid = (sec[i] << 8) | sec[i + 1];
        int pid = ((sec[i + 2] & 0x1f) << 8) | sec[i + 3];
        if ((sec[i + 2] & 0xe0) != 0xe0 || (sid != 0 && (pid < 0x20 || pid == 0x1fff)))
            return 0;
        if (sid != service_id)
            continue;
        if (row.pmt_pid >= 0 && row.pmt_pid != pid)
            row.conflicting_pids = 1;
        row.pmt_pid = pid;
        row.target_rows++;
    }
    *out = row;
    return 1;
}

/* One version and at most one section carrying the target mapping. */
typedef struct {
    int initialized, ts_id, version, last_section, remaining;
    int pmt_pid, target_section;
    uint8_t seen[32];
} PatSnapshot;

static int pat_record(PatSnapshot *p, const PatSection *s)
{
    if (!p->initialized) {
        *p = (PatSnapshot){
            .initialized = 1, .ts_id = s->ts_id, .version = s->version,
            .last_section = s->last_section, .remaining = s->last_section + 1,
            .pmt_pid = -1, .target_section = -1,
        };
    }
    uint8_t *seen = &p->seen[s->number / 8];
    uint8_t bit = (uint8_t)(1u << (s->number % 8));
    if (s->conflicting_pids || p->ts_id != s->ts_id || p->version != s->version ||
        p->last_section != s->last_section ||
        ((*seen & bit) && (s->pmt_pid >= 0) != (p->target_section == s->number)) ||
        (s->pmt_pid >= 0 && p->pmt_pid >= 0 &&
         (s->pmt_pid != p->pmt_pid || p->target_section != s->number)))
        return 0;

    if (!(*seen & bit)) {
        *seen |= bit;
        p->remaining--;
    }
    if (s->pmt_pid >= 0) {
        p->pmt_pid = s->pmt_pid;
        p->target_section = s->number;
    }
    return 1;
}

typedef struct {
    PatSnapshot snapshot;
    int tracking, ts_id, version;
    int ready, conflict;
    int pinned, pmt_pid;
} LivePat;

static int live_pat_block(LivePat *live)
{
    int was_ready = live->ready;
    live->conflict = 1;
    live->ready = 0;
    return was_ready;
}

/* CRC has already been checked. Return whether published metadata must be
 * invalidated, even if the replacement PAT is complete in this section. */
static int live_pat_section(LivePat *live, const uint8_t *sec, size_t len, int service_id)
{
    if (len < 10)  /* Truncated before the current/next flag (excluding CRC). */
        return live_pat_block(live);
    if (!(sec[5] & 1))  /* The future table is not evidence about current PAT. */
        return 0;

    PatSection s = {.ts_id = (sec[3] << 8) | sec[4], .version = (sec[5] >> 1) & 0x1f};
    int valid = pat_decode(sec, len, service_id, &s);
    if (live->pinned && live->ts_id != s.ts_id)
        return live_pat_block(live);

    int new_snapshot = !live->tracking || live->ts_id != s.ts_id;
    if (!new_snapshot) {
        /* 5-bit serial order: 1–15 steps ahead, 16 ambiguous, 17–31 old.
         * Do not advance for ambiguous evidence or clear a conflict on replay. */
        unsigned delta = (unsigned)(s.version - live->version) & 31u;
        if (delta == 16 || (delta > 16 && !valid))
            return live_pat_block(live);
        if (delta > 16)
            return 0;
        new_snapshot = delta != 0;
    }

    PatSnapshot *p = &live->snapshot;
    int was_ready = live->ready;
    if (new_snapshot) {
        live->tracking = 1;
        live->ts_id = s.ts_id;
        live->version = s.version;
        p->initialized = 0;
        live->conflict = 0;
    }
    if (live->conflict)
        return 0;
    if (!valid || s.target_rows > 1 ||
        (live->pinned && s.pmt_pid >= 0 && s.pmt_pid != live->pmt_pid) || !pat_record(p, &s))
        return live_pat_block(live);

    live->ready = p->remaining == 0 && p->pmt_pid >= 0;
    if (live->ready && !live->pinned) {
        live->pinned = 1;
        live->pmt_pid = p->pmt_pid;
    }
    return was_ready && new_snapshot;
}
#endif
