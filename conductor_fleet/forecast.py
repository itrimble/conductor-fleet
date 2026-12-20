"""Learn finish times from completed work. The model has no authority to admit a job."""
import hashlib
import json
import math
from statistics import median

POLICY = "conductor/neighbor-1"
DAY = 86400
LEVELS = ("interactive", "throughput", "locality", "balanced")
WEIGHTS = {"tools": 3.0, "host": .6, "workspace": .55, "project": 1.1, "out": 1.3, "cmd": 1.7}
SIZES = {"source_bytes": .9, "memory_bytes": .65, "disk_bytes": .45}


def opaque(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def features(spec, host, project=None):
    """Keep paths, output names and commands out of prediction logs."""
    return prepare({
        "host": host, "os": spec.get("os") or "any", "workspace": spec.get("workspace"),
        "tools": opaque(sorted(spec.get("requires") or [])), "cmd": opaque((spec.get("argv") or [])[:2]),
        "out": opaque(spec.get("outputs")), "project": opaque(project or spec.get("project")),
        "source_bytes": spec.get("source_bytes"), "memory_bytes": spec.get("memory_bytes", spec.get("memory")),
        "disk_bytes": spec.get("disk_bytes", spec.get("disk"))
    })


def prepare(row):
    for key in SIZES:
        row[key + "_log"] = math.log2(max(0, int(row.get(key) or 0)) + 65536)
    return row


def distance(a, b):
    costs = sum(w for key, w in WEIGHTS.items() if a[key] != b[key])
    for key, weight in SIZES.items():
        costs += weight * min(4, abs(a[key + "_log"] - b[key + "_log"]))
    return costs


def predict(history, target):
    """Nearest runs with a fallback to fleet and workload medians for sparse histories."""
    if len(history) < 5:
        return {}
    rows = [r for r in history if r["os"] == target["os"]]
    if len(rows) < 3:
        rows = history
    cohort = [r for r in rows if r["tools"] == target["tools"]]
    if len(cohort) < 3:
        cohort = rows
    known = sorted((distance(r, target), -r["updated"], r["active"]) for r in rows)[:9]
    weighted = sorted((seconds, 1/(1+d)**2) for d, _, seconds in known)
    half = sum(weight for _, weight in weighted)/2
    total = 0
    near = weighted[-1][0]
    for seconds, weight in weighted:
        near = seconds
        total += weight
        if total >= half:
            break
    base = median(r["active"] for r in cohort)
    machine = [r["active"] for r in cohort if r["host"] == target["host"]]
    commands = [r["active"] for r in cohort if r["cmd"] == target["cmd"]]
    local = median(machine) if len(machine) >= 5 else base
    common = median(commands) if len(commands) >= 3 else base
    fleet = median(r["active"] for r in history)
    close = [point[-1] for point in known[:5]]
    confident = len(close) == 5 and known[4][0] <= 2.75 and max(close) <= 2.5 * min(close)
    anchor = near if len(close) == 5 and known[4][0] <= 5 else base
    family = median([near, common, local])
    estimate = near if confident else min(fleet, median([fleet, family, anchor]))
    return {"seconds": round(estimate, 3), "samples": len(machine), "comparisons": len(known),
            "scope": "neighbors" if confident else "blended", "history": len(history),
            "comparable": confident and len(machine) >= 5, "policy": POLICY}


def workload(spec):
    """The complete set of signals the optional local AI is allowed to see."""
    def bucket(n):
        return min(20, round(math.log2(1 + max(0, int(n or 0)) / 1048576)))
    os_name = spec.get("os")
    tools = set(spec.get("requires") or ())
    return {"os": os_name if os_name in ("macos", "linux", "windows") else "any",
            "inputs": bucket(spec.get("source_bytes")),
            "memory": bucket(spec.get("memory_bytes", spec.get("memory"))),
            "disk": bucket(spec.get("disk_bytes", spec.get("disk"))),
            "compiler": bool(tools.intersection({"cargo", "cmake", "cc", "swift", "xcodebuild", "clang",
                                                 "gcc", "g++", "make", "ninja", "rustc", "go", "dotnet"})),
            "media": bool(tools.intersection({"ffmpeg", "blender", "convert", "magick"})),
            "warm": spec.get("workspace") == "warm", "returnsFiles": bool(spec.get("outputs"))}


def validate_workload(data):
    if (not isinstance(data, dict) or data.keys() != workload({}).keys()
            or data["os"] not in ("macos", "linux", "windows", "any")
            or any(type(data[k]) is not int or not 0 <= data[k] <= 20 for k in ("inputs", "memory", "disk"))
            or any(type(data[k]) is not bool for k in ("compiler", "media", "warm", "returnsFiles"))):
        raise ValueError("Invalid workload summary")
    return data


def rank_hosts(history, spec, eligible, source, hint=None):
    """Apply bounded adjustments to a broker's existing headroom score.

    Estimates here already include staging. Do not add transfer time a second time.
    """
    hint = hint or {}
    level = hint.get("focus") if hint.get("focus") in LEVELS else "balanced"
    predictions = {host: predict(history, features(spec, host)) for score, host in eligible}
    strong = all(p.get("comparable") for p in predictions.values())
    center = median(p["seconds"] for p in predictions.values()) if strong else 0
    top = max(score for score, _ in eligible)
    forecasts, scores = {}, []
    for score, host in eligible:
        forecast = predictions[host]
        speed = 0
        if center > 0:
            scale = {"interactive": 1.25, "throughput": .65}.get(level, 1.0)
            speed = scale * max(-.65, min(.65, (center - forecast["seconds"])/center))
        # Locality is relevant only when there is actual input to transfer.
        locality = 0
        if source == host and spec.get("source_bytes", 0) > 0:
            factor = {"locality": .55, "interactive": .15}.get(level, 0)
            locality = factor * min(1, spec["source_bytes"] / (128 * 1024**2))
        value = score + min(.8, max(-.8, speed + locality))
        if top - score > 1.0:
            value = score
        scores.append((value, score, host))
        forecasts[host] = {"policy": POLICY, "focus": level, "adviser": hint.get("model"),
                           "finish": forecast.get("seconds"), "samples": forecast.get("samples", 0),
                           "history": forecast.get("history", 0), "scope": forecast.get("scope", "cold"),
                           "score": round(value, 3), "adjustment": round(value-score, 3), "rankedByTime": strong}
    return max(scores)[-1], forecasts
