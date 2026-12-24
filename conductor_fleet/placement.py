"""Placement policy. A forecast can rank eligible hosts, never add one.

When the model names a machine, that name replaces the rank. A blocked
machine stays blocked.
"""
from dataclasses import dataclass, field
from . import forecast as model
import math
from statistics import median
import time

GIB = 1024 ** 3
POLICY = model.POLICY


@dataclass
class Forecast:
    history: list = field(default_factory=list)

    def estimate(self, family, host, platform):
        matching, siblings, same_os, all_runs = [], [], [], []
        for row in self.history:
            elapsed = row["elapsed"]
            if not row.get("passed", True) or not 0 < elapsed < 604800:
                continue
            all_runs.append(elapsed)
            if row["family"].partition("/")[0] == platform:
                same_os.append(elapsed)
            if row["family"] == family:
                siblings.append(elapsed)
                if row["host"] == host:
                    matching.append(elapsed)
        for level, data, minimum in (("machine", matching, 5), ("task", siblings, 3),
                                     ("system", same_os, 3), ("fleet", all_runs, 3)):
            if len(data) >= minimum:
                ordered = sorted(data)
                return {"seconds": round(median(data), 2),
                        "p90": round(ordered[math.ceil(len(data) * .9)-1], 2),
                        "samples": len(data), "scope": level}
        return {"seconds": 60, "p90": 300, "samples": 0, "scope": "cold"}


def family(spec, platform):
    tools = ",".join(sorted(set(spec.get("requires", []))))
    return platform + "/" + (tools or spec.get("step") or "check")


def transfer_cost(route, size, cached=False):
    if cached or route.get("kind") == "local" or size == 0:
        return 0
    # Until a completed transfer supplies a rate, these are scheduling priors.
    defaults = {"lan": 45, "tailscale-direct": 12, "tailscale-relay": 2, "wan": 4}
    rate = route.get("bytesPerSecond") or defaults.get(route.get("kind"), 6) * 1_000_000
    if route.get("medium") == "wi-fi" and not route.get("bytesPerSecond"):
        rate = min(rate, 16_000_000)
    latency = max(0, route.get("ms") or 0) / 1000
    return round(size / max(1, rate) + latency * 3, 3)


def rank(prediction, transfer, load=0, queued=0):
    # A small tail penalty keeps sparse, highly variable runners from winning
    # on a lucky median. Never treat the p90 as a guaranteed upper bound.
    runtime = prediction["seconds"] * (1 + max(0, min(load, 1)) * .35)
    extra = max(0, prediction["p90"] - prediction["seconds"])
    return round(queued + runtime + .1 * min(extra, 3 * runtime) + transfer, 3)


def blockers(host, spec, reserved, now):
    if not host.get("online"):
        return [host.get("reason") or "offline"]
    reasons = []
    if not -5 <= now - host.get("at", 0) <= 45:
        reasons.append("stale readings")
    if host.get("paused"):
        reasons.append("maintenance")
    if host.get("uncertain"):
        reasons.append("waiting for a receipt")
    if spec.get("pin") and spec["pin"] != host["name"]:
        reasons.append("pinned elsewhere")
    if spec.get("os", "any") not in ("any", host.get("os")):
        reasons.append("requires " + spec["os"])
    have = set(host.get("tools", ()))
    missing = []
    for tool in spec.get("requires", ()):
        # Godot 4 installs the binary as godot4. Either name satisfies the project.
        if tool in have or (tool == "godot" and "godot4" in have):
            continue
        missing.append(tool)
    if missing:
        reasons.append("missing " + ", ".join(sorted(missing)))
    needed = sorted({item for item in spec.get("capabilities") or () if isinstance(item, str) and item})
    if needed:
        # A host that has not reported a card is treated as having none, so a
        # special toolchain cannot land on an old or silent machine.
        absent = [item for item in needed if item not in set(host.get("capabilities") or ())]
        if absent:
            reasons.append("missing capability " + ", ".join(absent))
    if host["name"] in spec.get("tooNew", ()):
        reasons.append(f"its newer macOS can make an app that will not open on macOS {spec['min_macos']}")
    if host.get("syncBlock"):
        reasons.append(host["syncBlock"])
    if host.get("pressure"):
        reasons.extend(host["pressure"])
    if host.get("benchmark") or host.get("gpuLock"):
        reasons.append("benchmark or GPU reservation")
    if host.get("slots", 0) <= len(reserved):
        reasons.append("no execution slot")
    if host.get("route", {}).get("kind") == "unreachable":
        reasons.append("network unavailable")
    if host.get("protected") and not spec.get("interactive"):
        reasons.append("foreground session protected")
    for key, noun in (("memory", "RAM"), ("disk", "working space")):
        free = (host.get(key) or 0) - sum(row[key] for row in reserved)
        need = spec[key]
        if free < need:
            reasons.append(f"{noun} short by {math.ceil((need-free)/GIB*10)/10:.1f} GiB")
    if any(r.startswith("RAM ") or r in ("memory pressure", "active swapping") for r in reasons):
        reasons += memory_notes(host)
    return list(dict.fromkeys(reasons))


def memory_notes(host):
    """Why memory is short. A smaller request does not help a machine that has no room at all."""
    notes = []
    if "RAM reserve" in (host.get("pressure") or ()):
        notes.append("no room for a job of any size")
    used = [f"{row['name']} {row['bytes'] / GIB:.1f} GiB" for row in host.get("holding") or ()]
    if used:
        notes.append("largest in memory: " + ", ".join(used))
    return notes


# Conditions that end by themselves. The broker checks them again before it starts a job.
PASSING = ("RAM short by", "working space short by", "memory pressure", "RAM reserve", "disk reserve", "CPU busy",
           "thermal pressure", "active swapping", "direct build", "reserved locally", "benchmark or GPU reservation",
           "no execution slot", "no room for a job of any size", "largest in memory: ")


def later(rows):
    """Machines that suit the job but are busy right now."""
    return [row["host"] for row in rows if row["blockers"] and all(b.startswith(PASSING) for b in row["blockers"])]


def too_new(hosts, spec, proven=()):
    """Macs whose macOS is newer than the oldest one an app must open on.

    Such a Mac can leave its own version in the app. One that already made this app correctly is fine. When no
    Mac that is old enough can do the job, none is ruled out, and the finished app is still checked. A Mac that is
    busy counts. One that is off, on hold or without a needed tool does not.
    """
    wanted, now = int(spec["min_macos"].split(".")[0]), time.time()
    macs = {h["name"]: h["macos"] for h in hosts if h.get("os") == "macos" and h.get("macos")}
    able = [h["name"] for h in hosts if h.get("online") and not h.get("paused")
            and not any(reason.startswith(("requires ", "missing ")) for reason in blockers(h, spec, [], now))]
    if not any(macs.get(name, wanted + 1) <= wanted for name in able):
        return []
    return sorted(name for name, version in macs.items() if version > wanted and name not in proven)


def decide(hosts, spec, history=(), leases=(), now=None, protect=None, choice=None):
    """protect maps machine to seconds until a waiting reservation.

    A younger task can fill a gap if its conservative estimate fits. The worker
    enforces the wall budget, so unknown and uncapped work cannot displace it.
    choice is one machine the model already named. It is used only when that
    machine has no blocker. The time rank does not replace it.
    """
    now = time.time() if now is None else now
    guesses = Forecast(history)
    data = [r for r in history if r.get("active") and r.get("passed", True)
            and now - model.DAY*7 <= r["created"] <= r["updated"] < now]
    hint = spec.get("preference") or {}
    focus = hint.get("focus") if hint.get("focus") in model.LEVELS else "balanced"
    rows = []
    for host in hosts:
        name = host["name"]
        active = [r for r in leases if r["host"] == name]
        reasons = blockers(host, spec, active, now)
        platform = host.get("os", "unknown")
        forecast = guesses.estimate(family(spec, platform), name, platform)
        adjusted = model.predict(data, model.features(spec, name, spec.get("project_id")))
        if adjusted and (adjusted["comparable"] or forecast["scope"] != "machine"):
            forecast = {**adjusted, "p90": max(adjusted["seconds"], forecast["p90"])}
        xfer = transfer_cost(host.get("route", {}), spec.get("source_bytes", 0), host.get("cached"))
        cost = rank(forecast, xfer, host.get("load", 0))
        # The local advisor can influence close calls only. Keep the time estimate literal.
        penalty = ({"interactive": .05 * max(0, forecast["p90"] - forecast["seconds"]),
                    "throughput": .10 * host.get("load", 0) * forecast["seconds"],
                    "locality": .25 * xfer}.get(focus, 0))
        priority = cost + min(.125 * cost, max(0, penalty))
        window = (protect or {}).get(name)
        if window is not None and max(spec.get("timeout", math.inf), forecast["p90"]) + xfer + 5 > window:
            reasons.append("reserved for an earlier task")
        rows.append({"host": name, "blockers": reasons, "estimate": forecast,
                     "finish": cost, "transfer": xfer, "local": host.get("local", False),
                     "priority": round(priority, 3), "focus": focus, "adviser": hint.get("model"),
                     "samples": forecast["samples"], "scope": forecast["scope"]})
    possible = [r for r in rows if not r["blockers"]]
    if choice is not None:
        picked = next((r for r in possible if r["host"] == choice), None)
        if picked is None:
            return {"policy": POLICY, "selected": None, "prediction": {}, "alternatives": rows,
                    "explanation": "The model named a machine that cannot take this job."}
        return {"policy": POLICY, "selected": picked["host"], "prediction": picked["estimate"],
                "alternatives": rows,
                "explanation": f"{picked['host']} was chosen by the model and meets every requirement"}
    best = min(possible, key=lambda r: (r["priority"], not r["local"], r["host"]), default=None)
    if best is None:
        detail = " • ".join(f"{r['host']} — {', '.join(r['blockers'])}" for r in rows)
        return {"policy": POLICY, "selected": None, "prediction": {}, "alternatives": rows,
                "explanation": detail or "No machine has reported in"}
    seconds = round(best["finish"])
    explanation = f"{best['host']} meets every requirement"
    if len(possible) > 1:
        explanation += (" and has the lowest estimated finish time" if focus == "balanced" else
                        " and ranks first for " + focus + " work")
    if best["estimate"]["samples"]:
        explanation += f" (about {max(1, seconds)}s, including transfer)"
    else:
        explanation += " (learning from the first runs)"
    return {"policy": POLICY, "selected": best["host"], "prediction": best["estimate"],
            "alternatives": rows, "explanation": explanation}
