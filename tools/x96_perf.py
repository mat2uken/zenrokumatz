"""Compare externally pinned, offline benchmark reports; never sample a live system."""
from fractions import Fraction
import hashlib

from x96_artifacts import MIB, SHA
from x96_boot import parse_object
from x96_fleet import fields, match, number, validate_fleet
from x96_release import RELEASE

MAX_REPORT = MIB
MAX_MS = 7 * 24 * 3600 * 1000
QUALITY = ("drops", "recording_gaps", "wrong_sid", "oom_events", "swap_events",
           "cma_failures", "main_content_deletions")
UNIT_FIELDS = ("sid", "input_sha256", "boot_login_ms", "boot_first_part_ms", "latency_ms",
               "cpu_bp", "mem_kib", "cm", "quality")


def _samples(value, low_count, high_count, low_value, high_value, label):
    if type(value) is not list or not low_count <= len(value) <= high_count:
        raise ValueError(f"{label}: unexpected sample count")
    return [number(v, low_value, high_value, label) for v in value]


def _cm(value):
    if type(value) is not list or not 3 <= len(value) <= 300:
        raise ValueError("CM: unexpected sample count")
    assets, times = [], []
    for raw in value:
        row = fields(raw, ("copy_sha256", "media_ms", "detect_ms"), "CM sample")
        pin = match(row["copy_sha256"], SHA, "CM copy SHA-256")
        length = number(row["media_ms"], 1, MAX_MS, "CM media milliseconds")
        elapsed = number(row["detect_ms"], 1, MAX_MS, "CM detection milliseconds")
        assets.append((pin, length))
        times.append(Fraction(elapsed * 3600000, length))
    return sorted(assets), times


def _read_report(raw, pin, fleet, scenario_sha256):
    match(pin, SHA, "independent benchmark report SHA-256")
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_REPORT:
        raise ValueError("expected bounded benchmark report bytes")
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("benchmark report differs from its independent SHA-256")
    report = fields(parse_object(raw, "benchmark report"),
                    ("schema", "release", "scenario_sha256", "build", "units"), "benchmark report")
    number(report["schema"], 1, 1, "benchmark schema")
    match(report["release"], RELEASE, "benchmark release")
    if report["scenario_sha256"] != scenario_sha256:
        raise ValueError("benchmark scenario differs from the independent record")
    build = fields(report["build"], ("cold_ms", "warm_ms", "cache_mixed"), "all-unit build")
    if type(build["cache_mixed"]) is not bool:
        raise ValueError("all-unit build cache_mixed must be boolean")
    build = {**build, **{key: _samples(build[key], 3, 3, 1, MAX_MS, key) for key in ("cold_ms", "warm_ms")}}
    bench_units = fields(report["units"], fleet["units"], "benchmark units")
    units = {}
    for name, row in bench_units.items():
        unit = fleet["units"][name]
        sid = fleet["services"][unit["service"]]["sid"]
        raw_unit = fields(row, UNIT_FIELDS, "benchmark unit")
        number(raw_unit["sid"], sid, sid, "benchmark unit SID")
        match(raw_unit["input_sha256"], SHA, "benchmark unit input SHA-256")
        quality = fields(raw_unit["quality"], QUALITY, "benchmark quality")
        for key in QUALITY:
            number(quality[key], 0, 2**31 - 1, f"quality {key}")
        unit_data = dict(raw_unit)
        for key in ("boot_login_ms", "boot_first_part_ms"):
            unit_data[key] = _samples(raw_unit[key], 3, 3, 1, MAX_MS, key)
        unit_data["latency_ms"] = _samples(raw_unit["latency_ms"], 20, 2000, 1, MAX_MS, "latency_ms")
        unit_data["cpu_bp"] = _samples(raw_unit["cpu_bp"], 20, 2000, 0, 10000, "cpu_bp")
        unit_data["mem_kib"] = _samples(raw_unit["mem_kib"], 20, 2000, 0, 2**63 - 1, "mem_kib")
        if len(unit_data["cpu_bp"]) != len(unit_data["mem_kib"]):
            raise ValueError("CPU and memory sampling windows differ")
        unit_data["cm_assets"], unit_data["cm_times"] = _cm(raw_unit["cm"])
        units[name] = unit_data
    return report["release"], build, units


def _p95(values):
    return sorted(values)[(95 * len(values) + 99) // 100 - 1]


def _median3(values):
    return sorted(values)[1]


def _metric(before, after, passed):
    return {"baseline": round(before), "candidate": round(after), "passed": passed}


def _ceiling(before, after, numerator, denominator):
    return _metric(before, after, after * denominator <= before * numerator)


def _check_unit(before, after):
    if before["input_sha256"] != after["input_sha256"] or before["cm_assets"] != after["cm_assets"]:
        raise ValueError("benchmark input copy or CM asset set differs between reports")
    for key in ("latency_ms", "cpu_bp", "mem_kib"):
        if len(before[key]) != len(after[key]):
            raise ValueError(f"{key}: baseline and candidate sample counts differ")
    if any(before["quality"].values()):
        raise ValueError("baseline must meet the recording quality requirements")
    metrics = {
        "login_max_ms": _ceiling(max(before["boot_login_ms"]), max(after["boot_login_ms"]), 11, 10),
        "first_part_max_ms": _ceiling(max(before["boot_first_part_ms"]), max(after["boot_first_part_ms"]), 11, 10),
        "latency_p95_ms": _ceiling(_p95(before["latency_ms"]), _p95(after["latency_ms"]), 11, 10),
        "cm_p95_ms_per_hour": _ceiling(_p95(before["cm_times"]), _p95(after["cm_times"]), 6, 5),
    }
    old_cpu, new_cpu = _p95(before["cpu_bp"]), _p95(after["cpu_bp"])
    metrics["cpu_p95_bp"] = _metric(old_cpu, new_cpu, new_cpu <= old_cpu + 500)
    old_mem, new_mem = min(before["mem_kib"]), min(after["mem_kib"])
    if not old_mem:
        raise ValueError("baseline with zero MemAvailable is not a comparison reference")
    metrics["mem_min_kib"] = _metric(old_mem, new_mem, 10 * new_mem >= 9 * old_mem)
    clean = not any(after["quality"].values())
    return {"sid": after["sid"], "metrics": metrics, "quality_violations": after["quality"],
            "passed": clean and all(row["passed"] for row in metrics.values())}


def compare_performance(fleet, baseline, candidate, *, baseline_sha256, candidate_sha256, scenario_sha256):
    """Compare all three units using reported values and bound test conditions.

    The caller supplies trusted independent report and scenario pins and must
    establish collection conditions and source/copy provenance separately.
    Valid failed thresholds return passed=False; malformed or incomparable
    reports raise ValueError. Never authorizes a rollout or claims real tests.
    """
    match(scenario_sha256, SHA, "independent benchmark scenario SHA-256")
    fleet = validate_fleet(fleet)
    if fleet["units"].keys() != {"unit1", "unit2", "unit3"}:
        raise ValueError("benchmark comparison requires the three registered units")
    base_id, base_build, base = _read_report(baseline, baseline_sha256, fleet, scenario_sha256)
    cand_id, cand_build, cand = _read_report(candidate, candidate_sha256, fleet, scenario_sha256)
    if base_id == cand_id:
        raise ValueError("different release labels are required for comparison")
    if base_build["cache_mixed"]:
        raise ValueError("baseline has mixed build cache")
    builds = {
        "cold_median_ms": _ceiling(_median3(base_build["cold_ms"]), _median3(cand_build["cold_ms"]), 1, 1),
        "warm_median_ms": _ceiling(_median3(base_build["warm_ms"]), _median3(cand_build["warm_ms"]), 4, 5),
        "cache_isolated": {"passed": not cand_build["cache_mixed"]},
    }
    units = {name: _check_unit(base[name], cand[name]) for name in fleet["units"]}
    passed = all(row["passed"] for row in (*units.values(), *builds.values()))
    return {"baseline_release": base_id, "candidate_release": cand_id, "build": builds, "units": units,
            "passed": passed, "deploy_authorized": False,
            "scope": "offline comparison of supplied measurements only; no capture, provenance or rollout approval"}
