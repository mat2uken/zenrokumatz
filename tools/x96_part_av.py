"""Inspect only a local, externally pinned copy of a finalized NAS MP4 part."""
from pathlib import Path

from mp4_fragment_stats import read_box_header
from x96_artifacts import MIB
from x96_boot import parse_object
from x96_fleet import match, number
from x96_offline_probe import pinned_regular_snapshot, run_fd_probe

MAX_MP4 = 2048 * MIB
PROBE_TIMEOUT = 240
MAX_REPORT = 16 * 1024
MIN_WIDTH = 1280
MIN_HEIGHT = 720


def _check_mp4_boxes(source, size):
    pos, kinds = 0, []
    while pos < size and len(kinds) < 5:
        source.seek(pos)
        if source.read(4) == bytes(4):
            raise ValueError("recording part contains an unbounded MP4 box")
        box = read_box_header(source, pos, size)
        if box is None:
            raise ValueError("recording part contains a truncated MP4 box")
        kind, body, end = box
        if kind != b"free" and body == end:
            raise ValueError("recording part contains an empty MP4 box")
        kinds.append(kind)
        pos = end
    if pos != size or kinds not in ([b"ftyp", b"moov", b"mdat"], [b"ftyp", b"moov", b"free", b"mdat"]):
        raise ValueError("expected a finalized NAS MP4, not a staging fragment or another container")


def _probe(snapshot, ffprobe):
    # Do not allow external tracks or any protocol other than the held FD.
    options = ["-format_whitelist", "mov", "-f", "mov", "-enable_drefs", "0",
               "-use_absolute_path", "0", "-max_streams", "4", "-threads", "2",
               "-fd", "0", "-i", "fd:", "-count_frames",
               "-show_entries", "stream=codec_type,codec_name,width,height,channels,nb_read_frames",
               "-of", "json"]
    return run_fd_probe(snapshot, ffprobe, options, timeout=PROBE_TIMEOUT, limit=MAX_REPORT)


def _read_streams(raw):
    if len(raw) > MAX_REPORT:
        raise ValueError("ffprobe report exceeded the size limit")
    result = parse_object(raw, "ffprobe report")
    streams = result.get("streams")
    # Recent ffprobe versions include these empty containers even when only
    # stream fields are requested. A nonempty program/group is out of scope.
    if (result.keys() - {"streams", "programs", "stream_groups"}
            or any(result.get(name, []) != [] for name in ("programs", "stream_groups"))
            or not isinstance(streams, list) or len(streams) != 2):
        raise ValueError("recording part must contain one video and one audio stream")
    selected = {}
    for stream in streams:
        if not isinstance(stream, dict):
            raise ValueError("invalid ffprobe stream report")
        kind = stream.get("codec_type")
        if kind not in ("video", "audio") or kind in selected:
            raise ValueError("recording part must contain one video and one audio stream")
        frames = int(match(stream.get("nb_read_frames"), r"[1-9][0-9]{0,8}", "decoded frame count"))
        codec = stream.get("codec_name")
        if kind == "video":
            if codec not in ("h264", "hevc"):
                raise ValueError("expected H.264 or HEVC video")
            width = number(stream.get("width"), MIN_WIDTH, 7680, "video width")
            height = number(stream.get("height"), MIN_HEIGHT, 4320, "video height")
            selected[kind] = {"codec": codec, "width": width, "height": height, "decoded_frames": frames}
        else:
            if codec != "aac":
                raise ValueError("expected AAC audio")
            channels = number(stream.get("channels"), 1, 8, "audio channels")
            selected[kind] = {"codec": codec, "channels": channels, "decoded_frames": frames}
    return selected


def check_part_av(mp4: Path, *, mp4_sha256: str, ffprobe: Path) -> dict:
    """Scan a bounded pinned MP4 snapshot; no live reader or external track.

    This checks a structural and decoded-frame floor, not the source SID,
    perceptual quality, continuous time, A/V sync, or commercial detection.
    The caller supplies a trusted ffprobe with the seekable fd protocol.
    """
    with pinned_regular_snapshot(mp4, mp4_sha256, low=24, high=MAX_MP4, label="MP4") as (snapshot, size):
        _check_mp4_boxes(snapshot, size)
        snapshot.seek(0)
        selected = _read_streams(_probe(snapshot, ffprobe))
    return {"mp4_sha256": mp4_sha256, **selected,
            "scope": "offline decoded frames and resolution floor only; no SID, A/V sync or CM proof"}
