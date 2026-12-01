"""Read-only recording evidence; not boot artifact/SHA, A/V or CM verification."""

import http.client
import json
import re
import time
import urllib.error
import urllib.request

from x96_fleet import get_unit, ipv4, number

SAMPLE_INTERVAL_SECONDS = 40
MIN_PUSH_DELTA = 3
HTTP_TIMEOUT_SECONDS = 8
STB_MAX_BYTES = 4096
NAS_MAX_BYTES = 64 * 1024
NAS_MAX_NODES = 16  # pix_stream_manager.c: MAX_NODES
MAX_COUNTER = (1 << 64) - 1


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_get(url, *, max_bytes):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(url, method="GET")
    with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        if response.status != 200:
            raise ValueError(f"{url}: expected HTTP 200, got {response.status}")
        length = response.headers.get("Content-Length")
        if length is not None:
            if not re.fullmatch(r"[0-9]{1,10}", length):
                raise ValueError(f"{url}: invalid Content-Length")
            length = int(length)
            if length > max_bytes:
                raise ValueError(f"{url}: response exceeds {max_bytes} bytes")
        raw = response.read(max_bytes + 1)
        if length is not None and len(raw) != length:
            raise ValueError(f"{url}: response length does not match Content-Length")
        return raw


def _get_text(http_get, url, max_bytes):
    try:
        raw = http_get(url, max_bytes=max_bytes)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise ValueError(f"{url}: HTTP {exc.code}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError(f"{url}: HTTP request failed: {exc}") from exc
    if not isinstance(raw, bytes) or len(raw) > max_bytes:
        raise ValueError(f"{url}: expected a response of at most {max_bytes} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{url}: invalid UTF-8") from exc


def _json(text, label):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_value):
        raise ValueError("non-finite JSON constant")

    try:
        return json.loads(text, object_pairs_hook=unique, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{label}: invalid JSON: {exc}") from exc


def _status(text, channel, sample):
    label = f"/v1/status ({sample})"
    row = _json(text, label)
    if not isinstance(row, dict):
        raise ValueError(f"{label}: expected an object")
    if row.get("capturing") is not True:
        raise ValueError(f"{label}: capturing must be true")
    readers = number(row.get("readers"), 1, 1, f"{label}.readers")
    if row.get("channel") != channel:
        raise ValueError(f"{label}: channel does not match {channel}")
    counters = {key: number(row.get(key), 0, MAX_COUNTER, f"{label}.{key}")
                for key in ("totalPushed", "totalDropped")}
    return {"channel": channel, "capturing": True, "readers": readers, **counters}


def _program_sid(text):
    services = []
    for line in text.split("\n"):
        key, _, value = line.rstrip("\r").partition("=")
        if key == "service":
            services.append(value)
    if len(services) != 1 or not re.fullmatch(r"[0-9]{1,5}", services[0]):
        raise ValueError("/v1/program: expected exactly one decimal service= line")
    return number(int(services[0]), 1, 65535, "/v1/program service")


def _nas_node(text, host, port, channel):
    label = "/api/nodes"
    nodes = _json(text, label)
    if not isinstance(nodes, list) or len(nodes) > NAS_MAX_NODES:
        raise ValueError(f"{label}: expected a list of at most {NAS_MAX_NODES} nodes")
    active = []
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("host"), str):
            raise ValueError(f"{label}: expected a node object with a host string")
        if not 1 <= len(node["host"]) <= 63 or type(node.get("enabled")) is not bool:
            raise ValueError(f"{label}: invalid host length or enabled flag")
        # Old disabled assignments do not compete with the recording node.
        if node["host"] == host and node["enabled"]:
            active.append(node)
    if len(active) != 1:
        raise ValueError(f"{label}: expected one enabled node for {host}, got {len(active)}")
    node = active[0]
    if number(node.get("port"), 1, 65535, f"{label}.port") != port or node.get("channel") != channel:
        raise ValueError(f"{label}: enabled node does not match {host}:{port} channel {channel}")
    if node.get("recording") is not True or node.get("state") != "recording":
        raise ValueError(f"{label}: enabled node for {host} is not recording")
    node_id = node.get("id")
    if not isinstance(node_id, str) or not 1 <= len(node_id) <= 95 or not node_id.isprintable():
        raise ValueError(f"{label}: invalid node id for {host}")
    return {key: node[key] for key in ("id", "host", "port", "channel", "enabled", "recording", "state")}


def check_recording(fleet, unit_id, *, http_get=_http_get, sleep=time.sleep):
    """Return JSON-serializable observations, or raise ValueError on failure.

    Use an explicitly selected validated inventory (from load_fleet).
    Optional transport and sleep functions allow offline checks. This procedure
    does not open a stream, start a capture, or verify boot SHA, A/V or CM.
    """
    if fleet is None:
        raise ValueError("a trusted local inventory is required")
    unit = get_unit(fleet, unit_id)
    service = fleet["services"][unit["service"]]
    host = ipv4(unit["ipv4"], f"{unit_id}.ipv4")
    port = number(unit["port"], 1, 65535, f"{unit_id}.port")
    channel, sid = service["channel"], service["sid"]
    nas_host = ipv4(fleet["nas"]["ipv4"], "nas.ipv4")
    nas_port = number(fleet["nas"]["manager_port"], 1, 65535, "nas.manager_port")

    if http_get is _http_get and (host.startswith("192.0.2.") or nas_host.startswith("192.0.2.")):
        raise ValueError("the example inventory is for offline tests only")

    base = f"http://{host}:{port}"
    status_url = base + "/v1/status"
    before = _status(_get_text(http_get, status_url, STB_MAX_BYTES), channel, "before")
    sleep(SAMPLE_INTERVAL_SECONDS)
    after = _status(_get_text(http_get, status_url, STB_MAX_BYTES), channel, "after")
    pushed_delta = after["totalPushed"] - before["totalPushed"]
    if pushed_delta < MIN_PUSH_DELTA:
        raise ValueError(f"/v1/status: totalPushed changed by {pushed_delta}; need at least {MIN_PUSH_DELTA}")
    if after["totalDropped"] != before["totalDropped"]:
        raise ValueError("/v1/status: totalDropped changed")

    observed_sid = _program_sid(_get_text(http_get, base + "/v1/program", STB_MAX_BYTES))
    if observed_sid != sid:
        raise ValueError(f"/v1/program: service is {observed_sid}; expected {sid}")
    nodes_url = f"http://{nas_host}:{nas_port}/api/nodes"
    node = _nas_node(_get_text(http_get, nodes_url, NAS_MAX_BYTES), host, port, channel)
    return {
        "unit": unit_id, "host": host, "port": port, "channel": channel, "sid": observed_sid,
        "interval_seconds": SAMPLE_INTERVAL_SECONDS, "pushed_delta": pushed_delta,
        "status_before": before, "status_after": after, "nas": node,
        "scope": "Passive recording evidence only; not boot artifact/SHA, A/V or CM verification.",
    }
