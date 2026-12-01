"""Select reported transport-stream PIDs in memory, without inspecting media."""
import json
import math

from x96_fleet import get_unit, match, number, validate_fleet


_MAX_BYTES = 128 * 1024
_MAX_INT = (1 << 31) - 1  # ffprobe reports stream indices and A/V dimensions/counts as int.
_MIN_PID, _MAX_PID = 0x20, 0x1FFE  # Excludes low system/SI PIDs and the null PID.
_NO_PCR = 0x1FFF


def _unique_keys(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError("duplicate JSON key")
        row[key] = value
    return row


def _reject_constant(_value):
    raise ValueError("non-finite JSON number")


def _finite_float(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def _programs(raw):
    if type(raw) is not bytes or not 1 <= len(raw) <= _MAX_BYTES:
        raise ValueError("TS program report: expected at most 128 KiB of UTF-8 JSON bytes")
    try:
        root = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys,
                          parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        pass
    else:
        if type(root) is dict and root.keys() == {"programs"} and type(root["programs"]) is list:
            return root["programs"]
        raise ValueError("TS program report: expected only the top-level programs array")
    # Decoder exceptions can retain the report contents.
    raise ValueError("TS program report: malformed UTF-8 JSON or duplicate key")


def _stream_identity(row):
    if type(row) is not dict:
        raise ValueError("program stream: expected object")
    index = number(row.get("index"), 0, _MAX_INT, "program stream.index")
    token = match(row.get("id"), r"0x[1-9a-f][0-9a-f]{0,3}", "program stream.id (hex PID)")
    pid = number(int(token, 16), _MIN_PID, _MAX_PID, "program stream.id (PID)")
    return index, pid


def _target_av(streams):
    av = {}
    for row, (_, pid) in streams:
        kind = row.get("codec_type")
        if kind in ("data", "subtitle"):
            continue
        if kind not in ("video", "audio"):
            raise ValueError("target SID: invalid or unsupported stream codec_type")
        if kind in av:
            raise ValueError("target SID: expected exactly one video and one audio stream")
        av[kind] = row, pid
    if av.keys() != {"video", "audio"}:
        raise ValueError("target SID: expected exactly one video and one audio stream")

    video, video_pid = av["video"]
    audio, audio_pid = av["audio"]
    video_codec = video.get("codec_name")
    if video_codec not in ("mpeg2video", "h264", "hevc"):
        raise ValueError("target SID: expected MPEG-2, H.264 or HEVC video")
    if audio.get("codec_name") != "aac":
        raise ValueError("target SID: expected AAC audio")
    return {
        "video_pid": video_pid,
        "audio_pid": audio_pid,
        "video_codec": video_codec,
        "width": number(video.get("width"), 1280, _MAX_INT, "target SID video width"),
        "height": number(video.get("height"), 720, _MAX_INT, "target SID video height"),
        "audio_codec": "aac",
        "channels": number(audio.get("channels"), 1, _MAX_INT, "target SID audio channels"),
    }


def select_ts_program(fleet, unit_id, raw: bytes) -> dict:
    """Compare a saved ffprobe program summary to the validated fleet SID.

    Require program_id, pmt_pid, pcr_pid and nested streams for each program,
    plus index and canonical ffprobe hex id on every stream. Require codec_type
    within the target and codec/shape fields for its A/V. Other nested fields
    (such as side_data_list) are ignored, but still checked for duplicate keys.
    A non-target program may report the no-PCR sentinel instead of a PCR PID.
    This reports the document's claims only; it neither reads TS packets nor
    establishes provenance or authorizes launch. Malformed or ambiguous input
    raises ValueError. No I/O is performed.
    """
    unit = get_unit(validate_fleet(fleet), unit_id)
    sid = fleet["services"][unit["service"]]["sid"]
    program_ids, pmt_pids, other_pids = set(), set(), set()
    target = None

    for row in _programs(raw):
        if type(row) is not dict:
            raise ValueError("program: expected object")
        program_id = number(row.get("program_id"), 1, 65535, "program.program_id")
        pmt = number(row.get("pmt_pid"), _MIN_PID, _MAX_PID, "program.pmt_pid")
        pcr_max = _MAX_PID if program_id == sid else _NO_PCR
        pcr = number(row.get("pcr_pid"), _MIN_PID, pcr_max, "program.pcr_pid")
        if program_id in program_ids:
            raise ValueError("TS program report: duplicate program_id")
        if pmt in pmt_pids:
            raise ValueError("TS program report: duplicate pmt_pid")
        program_ids.add(program_id)
        pmt_pids.add(pmt)

        streams = row.get("streams")
        if type(streams) is not list:
            raise ValueError("program.streams: expected array")
        indexed = [(stream, _stream_identity(stream)) for stream in streams]
        elementary_pids = {pid for _, (_, pid) in indexed}
        pids = elementary_pids | {pmt}
        if pcr != _NO_PCR:
            pids.add(pcr)
        if program_id != sid:
            other_pids.update(pids)
            continue

        if len(elementary_pids) != len(indexed):
            raise ValueError("target SID: duplicate elementary PID")
        if len({index for _, (index, _) in indexed}) != len(indexed):
            raise ValueError("target SID: duplicate stream index")
        if pmt == pcr or pmt in elementary_pids:
            raise ValueError("target SID: PMT PID conflicts with PCR or elementary PID")
        # A program may carry its PCR on an elementary PID or on a dedicated PID.
        target = pmt, pcr, pids, indexed

    if target is None:
        raise ValueError("TS program report: target SID absent")
    pmt, pcr, pids, indexed = target
    if pids & other_pids:
        raise ValueError("target SID: PID shared with another program")
    return {
        "unit": unit_id, "sid": sid, "pmt_pid": pmt, "pcr_pid": pcr,
        **_target_av(indexed),
        "scope": "offline report comparison only; not source or provenance proof or launch authorization",
    }
