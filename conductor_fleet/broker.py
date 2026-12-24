"""Optional adapter for a pre-existing Build Fleet installation.

Only the broker can admit work. Its JSON is projected through allowlists before
reaching a browser, editor or local assistant. The API never exposes argv.
"""
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

from . import capabilities, projects
from .settings import check_name, GIB

ACTIVE = {"reserved", "running", "staging", "collecting", "cancelling"}
STEPS = {"staging": "Preparing files", "executing": "Running", "building": "Building",
         "collecting": "Collecting outputs", "recovering": "Checking receipt",
         "compiling": "Compiling", "testing": "Testing"}
KNOWN = {"codex": "Codex", "claude": "Claude Code", "claude-code": "Claude Code",
         "opencode": "OpenCode", "zed": "Zed", "cursor": "Cursor", "vscode": "VS Code",
         "vs-code": "VS Code", "xcode": "Xcode", "hermes": "Hermes", "pi": "Pi",
         "claude-app": "Claude", "chatgpt-app": "ChatGPT", "mcode": "MCode", "t3": "T3",
         "grok-bot": "Grok", "grok": "Grok", "qwen": "Qwen", "cli": "CLI", "conductor": "Conductor"}


def editor_name(value):
    return KNOWN.get(str(value).lower().replace(" ", "-"), "Other editor")


def binary(config):
    p = Path(config["buildctl"]).expanduser()
    if not p.is_absolute() or not p.is_file():
        raise ValueError("Choose a trusted absolute broker executable")
    return str(p)


def status(config, age=36):
    try:
        result = subprocess.run([binary(config), "status", "--cached", "--max-age", str(age), "--json"],
                                capture_output=True, timeout=88, check=True, stdin=subprocess.DEVNULL)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Check the broker status command and its SSH connection (exit {exc.returncode})") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("The broker status command timed out") from exc
    raw = json.loads(result.stdout)
    if not isinstance(raw.get("machines"), dict) or not isinstance(raw.get("jobs"), list):
        raise ValueError("Fleet status incomplete")
    return raw


class Waiting(ValueError):
    """No machine is ready yet. Asking again later can succeed."""


def past_runs(jobs, project, argv=None):
    """Seconds that finished runs of one project took, by machine. With argv, only runs of that command count."""
    from .sizing import command
    runs = {}
    for job in jobs:
        spec = job.get("spec") or {}
        if job.get("state") != "succeeded" or not job.get("host") or spec.get("project") != project:
            continue
        if argv and (not spec.get("argv") or command(spec["argv"]) != command(argv)):
            continue
        start = next((p.get("at") for p in spec.get("phaseHistory") or [] if p.get("phase") == "executing"), None)
        if isinstance(start, (int, float)) and (job.get("updated") or 0) > start:
            runs.setdefault(job["host"], []).append(job["updated"] - start)
    return runs


def _survey(config, spec, project):
    """Every machine's fitness for the job, with Macs that are too new for the finished app ruled out."""
    from . import placement
    snapshot = status(config)
    hosts = [host_summary(alias, machine, snapshot, config) for alias, machine in snapshot["machines"].items()]
    target = spec.get("min_macos")
    if target:
        major = int(target.split(".")[0])
        checked = [j for j in snapshot["jobs"] if (j.get("spec") or {}).get("min_macos")
                   and int(j["spec"]["min_macos"].split(".")[0]) <= major]
        spec = {**spec, "tooNew": placement.too_new(hosts, spec, past_runs(checked, project, spec.get("argv")))}
    return snapshot, hosts, placement.decide(hosts, spec)


def _allowed(survey):
    """Every machine the broker may still pick from, when a newer macOS ruled some out. Otherwise nothing."""
    never = ("its newer macOS ", "requires ", "missing ")
    if not any(b.startswith(never[0]) for row in survey["alternatives"] for b in row["blockers"]):
        return []
    return [row["host"] for row in survey["alternatives"] if not any(b.startswith(never) for b in row["blockers"])]


def _model_host(config, spec, identity, project=None, others=None):
    """The machine to use first, or None to leave the choice to the broker's fixed rules.

    others, when given, is filled with the machines the job may use instead: in the model's order after its first
    choice if this broker can move a job, or all that are allowed when the model did not choose and some are not.
    """
    from . import decisions, placement, planning
    others = [] if others is None else others
    others.clear()
    snapshot, hosts, survey = _survey(config, spec, project)
    eligible = []
    for row in survey["alternatives"]:
        if not row["blockers"] and row["host"] not in eligible:
            eligible.append(row["host"])
    if not eligible:
        reason = survey.get("explanation") or "No machine can take this job"
        never = ("requires ", "missing ", "pinned elsewhere", "its newer macOS ")
        lasting = all(any(b.startswith(never) for b in row["blockers"]) for row in survey["alternatives"])
        if lasting:
            raise ValueError(reason)
        raise Waiting(reason)
    can_move = moves(config, snapshot)
    busy = placement.later(survey["alternatives"]) if can_move else []
    if len(eligible) == 1:
        # Nothing to choose, so no model is loaded or kept waiting.
        print(f"Only {eligible[0]} can take this job now", file=sys.stderr, flush=True)
        others.extend(busy)
        return eligible[0]
    facts = planning.machine_facts(hosts, survey, past_runs(snapshot["jobs"], project, spec.get("argv")))
    summary = {"os": spec.get("os") or "any", "step": str(spec.get("step") or "build"),
               "memoryGiB": round(spec["memory"] / GIB, 1), "diskGiB": round(spec["disk"] / GIB, 1),
               "tools": [item for item in spec.get("requires") or [] if isinstance(item, str)], "machines": facts}
    if not config.get("plannerHost"):
        raise ValueError("Choose the computer that runs the model in Conductor's settings")
    ranked, picked = [], None
    while len(ranked) < len(eligible):
        left = [host for host in eligible if host not in ranked]
        if len(left) == 1:
            ranked += left
            break
        try:
            answer = planning.ask_planner(config, left, {**summary, "machines": {h: facts[h] for h in left}},
                                          None if ranked else identity)
            if answer.get("host") not in left:
                raise ValueError("The model named a machine that cannot take this job.")
        except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError):
            break
        ranked.append(answer["host"])
        picked = picked or answer
        if not can_move:
            break
    if not picked:
        print("The model did not choose. The fixed rules place this job", file=sys.stderr, flush=True)
        others.extend(_allowed(survey))
        return None
    if can_move:
        others.extend(ranked[1:] + [h for h in eligible if h not in ranked] + busy)
    decisions.remember_choice(identity, {**picked, "others": others})
    return picked["host"]


def moves(config, snapshot):
    """Whether a waiting job can go to the next machine on its list. The running broker and the command must agree."""
    if snapshot.get("inOrder") is not True:
        return False
    try:
        told = subprocess.run([binary(config), "run", "--help"], capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return False
    return "--in-order" in (told.stdout or "")


def _await_model(config, spec, identity, project, wait, others=None):
    """Ask until a machine can take the job or the wait runs out."""
    until, pause, told = time.monotonic() + wait, 5, None
    while True:
        try:
            return _model_host(config, spec, identity, project, others)
        except Waiting as exc:
            if time.monotonic() + pause > until:
                raise
            if str(exc) != told:
                told = str(exc)
                print(f"Waiting • {told}", file=sys.stderr, flush=True)
            time.sleep(pause)
            pause = min(60, pause * 2)


def invoke(config, root, spec, origin=None, key=None, wait=0):
    from .observation import guard_all
    if error := guard_all(config, root):
        raise ValueError(error)
    if (root / ".git").exists():
        unmerged = subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false",
                                   "ls-files", "-u", "-z"], capture_output=True, check=True, timeout=15)
        if unmerged.stdout:
            raise ValueError("Resolve Git conflicts before submitting")
    agent = (origin or projects.editor()).replace(" ", "-").lower()
    identity = key or secrets.token_hex(8)
    if not re.fullmatch("[0-9a-f]{16}", identity):
        raise ValueError("Use a sixteen-character lowercase hexadecimal request ID")
    pin = spec.get("pin")
    others = []
    if config.get("advise") and not pin:
        pin = _await_model(config, spec, identity, root.name, wait, others)
    elif spec.get("min_macos") and not pin:
        others = _allowed(_survey(config, spec, root.name)[2])
    args = [binary(config), "run", "--project", str(root), "--agent", agent,
            "--request-id", identity, "--memory-gb", str(spec["memory"] / 1e9),
            "--disk-gb", str(spec["disk"] / 1e9)]
    if spec["os"] != "any":
        args += ["--os", spec["os"]]
    if spec.get("min_macos"):
        args += ["--min-macos", spec["min_macos"]]
    if pin:
        args += ["--host", check_name(pin)]
        if others:
            args += ["--in-order"]
    for name in others:
        args += ["--host", check_name(name)]
    for field, flag in (("outputs", "--output"), ("requires", "--requires")):
        for value in spec[field]:
            args += [flag, value]
    if sys.platform == "darwin":
        args += ["--background"]
    # On Linux the existing broker uses foreground supervision.
    args.extend(["--", *spec["argv"]])
    print(f"Broker request {identity}", file=sys.stderr, flush=True)
    sent = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=sys.stderr)
    if sent.returncode:
        raise RuntimeError(f"Broker returned {sent.returncode}. Check request {identity} before resubmitting.")
    return {"id": identity, "adapter": "buildctl",
            "state": "submitted" if sys.platform == "darwin" else "completed"}


def local_receipt(config, identifier):
    if not re.fullmatch("[a-f0-9]{16}", identifier):
        return None
    root = config.get("results")
    if not root:
        return None
    try:
        file = Path(root).expanduser() / identifier / "receipt.json"
        data = json.loads(file.read_bytes())
        return data if data.get("id") == identifier else None
    except (OSError, ValueError):
        return None


def receipt_summary(config, job, data=None):
    spec = job["spec"]
    record = data or local_receipt(config, job["id"])
    if not record:
        return None
    expected = job.get("host")
    aliases = config.get("machines", {}).get(expected, {}).get("aliases", [])
    identity = record.get("host")
    match = (record.get("id") == job["id"] and expected and (identity == expected or identity in aliases)
             and bool(record.get("source_digest"))
             and record["source_digest"] == spec.get("source_digest")
             and record.get("argv") == spec.get("argv") and record.get("launched") is True
             and record.get("exit_code") == job.get("result"))
    return {"verified": match, "exit": record.get("exit_code"),
            "elapsed": max(0, (record.get("finished") or 0) - (record.get("started") or 0)),
            "outputs": len(spec.get("outputs", [])), "check": "receipt matched" if match else "review required"}


def alternatives(items):
    choices = []
    for entry in items:
        ram, disk = entry.get("memory") or {}, entry.get("disk") or {}
        explanations = []
        if ram.get("shortfallBytes"):
            explanations.append(f"RAM short by {ram['shortfallBytes'] / GIB:.1f} GiB")
        if disk.get("shortfallBytes"):
            explanations.append(f"Disk short by {disk['shortfallBytes'] / GIB:.1f} GiB")
        reason = entry.get("reason", "")
        if not entry.get("selected") and not explanations and entry.get("score") is None:
            explanations.append(next((text for prefix, text in [
                ("memory", "Memory pressure"), ("disk", "Disk reserve"), ("needs macos", "Requires macOS"),
                ("needs linux", "Requires Linux"), ("needs windows", "Requires Windows"),
                ("needs", "Platform mismatch"), ("SSH", "Unreachable"), ("CPU", "CPU busy"),
                ("maintenance", "Maintenance"), ("lab", "Lab is busy"), ("missing", "Missing tools"),
                ("active", "Local work active"), ("build slots", "All slots in use"),
                ("awaiting", "Waiting for receipt"), ("thermal", "Thermal pressure")
            ] if reason.startswith(prefix)), "Not available"))
        forecast = entry.get("forecast") or {}
        choices.append({"host": entry["host"], "selected": bool(entry.get("selected")),
                        "external": disk.get("external") is True,
                        "blockers": explanations, "finish": forecast.get("finish"),
                        "transfer": forecast.get("transfer"), "samples": forecast.get("samples"),
                        "scope": forecast.get("scope"), "focus": forecast.get("focus"),
                        "rankedByTime": forecast.get("rankedByTime"), "adviser": forecast.get("adviser"),
                        "history": forecast.get("history"), "adjustment": forecast.get("adjustment")})
    return choices


def explain_memory(task, hosts):
    """Name what is using the memory on each machine that turned a waiting job away for memory."""
    from .placement import memory_notes
    if task["state"] != "queued":
        return task
    for choice in task["alternatives"]:
        if any(b.startswith("RAM short by") or b == "Memory pressure" for b in choice["blockers"]):
            notes = memory_notes(hosts.get(choice["host"]) or {})
            if notes:
                old = choice["host"] + " — " + ", ".join(choice["blockers"])
                choice["blockers"] = choice["blockers"] + notes
                task["reason"] = task["reason"].replace(old, old + ", " + ", ".join(notes), 1)
    return task


def task_summary(config, job):
    from .decisions import project_direction, remembered_choice
    spec = job.get("spec") or {}
    choices = alternatives(spec.get("decisions") or [])
    times = [p.get("at") for p in spec.get("phaseHistory", []) if p.get("phase") == "staging"]
    state = job.get("state", "unknown")
    why = ""
    if state == "queued":
        why = " • ".join(c["host"] + " — " + ", ".join(c["blockers"]) for c in choices if c["blockers"])
        if (job.get("supervision") or {}).get("state") == "stale":
            why = "Supervisor check overdue. " + why
    if state == "lost":
        why = "Check the original receipt before resubmitting."
    pins = spec.get("hosts") or []
    pin = pins[0] if len(pins) == 1 else None
    direction = project_direction(spec)
    if direction is None:
        saved = remembered_choice(job.get("id"))
        admitted = job.get("host")
        names = [saved["host"], *saved["others"]] if saved else []
        if saved and (admitted in names if admitted else pins and pins[0] == saved["host"]):
            moved = admitted and admitted != saved["host"]
            refusal = next((d.get("reason") for d in spec.get("decisions") or [] if d.get("host") == saved["host"]), None)
            direction = {"attempted": True, "succeeded": True, "reason": None, "rulesOnly": False,
                         "source": "model", "preferredHost": saved["host"], "fallbacks": saved["others"],
                         "ifBlocked": "wait", "why": saved["why"], "considered": [
                             {"host": saved["host"], "result": "refused", "reason": refusal or "no reason recorded"},
                             {"host": admitted, "result": "admitted", "reason": "next on the list"}] if moved else []}
    return {"id": job["id"], "project": Path(spec.get("project") or "Task").name,
            "step": (spec.get("os") or "Fleet").replace("macos", "macOS") + " build",
            "editor": editor_name(spec.get("agent")), "host": job.get("host"),
            "pin": pins[0] if len(pins) == 1 else None, "state": state,
            "created": job.get("created"), "updated": job.get("updated"), "started": times[0] if times else None,
            "phase": STEPS.get(spec.get("phase"), "Working") if state in ACTIVE else state.capitalize(),
            "supervisorLate": (job.get("supervision") or {}).get("state") == "stale",
            "reason": why, "memory": spec.get("memory_bytes", 0), "disk": spec.get("disk_bytes", 0),
            "sourceBytes": spec.get("source_bytes", 0), "alternatives": choices,
            "direction": direction,
            "receipt": receipt_summary(config, job) if state in ("succeeded", "failed") else None}


PROCESS_NAMES = {"com.apple.Virtualization.VirtualMachine": "a virtual machine", "omlx-server": "a local AI model",
                 "ollama": "a local AI model"}


def memory_holders(machine, floor=GIB):
    """The largest processes on a machine, counting memory that was compressed or moved to disk."""
    rows = (machine.get("memoryTelemetry") or {}).get("processes")
    totals = {}
    for row in rows if isinstance(rows, list) else ():
        size, name = (row.get("footprintBytes"), row.get("name")) if isinstance(row, dict) else (None, None)
        if isinstance(size, bool) or not isinstance(size, int) or not isinstance(name, str):
            continue
        if size < floor or len(name.split()) > 4 or not re.fullmatch(r"[\w .()+-]{1,40}", name):
            continue
        label = PROCESS_NAMES.get(name, name)
        totals[label] = totals.get(label, 0) + size
    return [{"name": name, "bytes": size} for name, size in sorted(totals.items(), key=lambda t: -t[1])[:3]]


def macos_major(machine):
    """26 from a reading such as "Tahoe 26.6.2"."""
    found = re.search(r"\b(\d{1,3})(\.\d+)*$", str(machine.get("os") or ""))
    return int(found[1]) if found and machine.get("os_family") == "macos" else None


def host_summary(alias, machine, snapshot, config):
    fleet = config.get("machines", {}).get(alias, {})
    stats = machine.get("statbar") or {}
    memory = stats.get("memory") or {}
    lab = machine.get("lab") or {}
    path = machine.get("route") or {}
    total = memory.get("totalBytes", 0)
    headroom = min(max(int(total * .12), 1_500_000_000), 5_000_000_000)
    reserved = [(j.get("spec") or {}) for j in snapshot["jobs"]
                if j.get("host") == alias and j.get("state") in ACTIVE]
    committed = sum(s.get("memory_bytes", 0) for s in reserved)
    available = max(0, memory.get("availableBytes", 0) - headroom - committed)
    disk = machine.get("free_disk") or 0
    footprint = sum(s.get("disk_bytes", 0) + s.get("source_bytes", 0) *
                    (1 if s.get("workspace") == "cold" else 2) for s in reserved)
    floor = max(15_000_000_000, min(80_000_000_000, int((machine.get("disk_total_bytes") or 0) * .08)))
    budget = max(0, disk - floor - footprint)
    tools = machine.get("tools", {})
    present = sorted(name for name, path in tools.items() if path)
    skills = capabilities.card(machine.get("os_family") or fleet.get("os") or "", present)["skills"]
    held = alias in (snapshot.get("maintenance") or {})
    readings = machine.get("at", 0)
    pressure = []
    if not memory:
        pressure.append("no memory reading")
    if memory.get("pressure") in ("critical", "warning", "high"):
        pressure.append("memory pressure")
    if not available:
        pressure.append("RAM reserve")
    if not budget:
        pressure.append("disk reserve")
    if (stats.get("cpuPercent") or 0) > 82:
        pressure.append("CPU busy")
    if (stats.get("thermalState") or "").startswith(("serious", "critical")):
        pressure.append("thermal pressure")
    if any(f.get("id") == "starved" for f in stats.get("findings", [])):
        pressure.append("active swapping")
    if machine.get("activeBuildProcesses") and not reserved:
        pressure.append("direct build")
    if any(item.get("host") == alias for item in snapshot.get("directReservations", [])):
        pressure.append("reserved locally")
    if snapshot.get("degraded"):
        pressure.append("broker disconnected")
    editors = sorted({editor_name(e.get("harness")) for e in machine.get("agentSessions", [])})
    detail = fleet.get("detail")
    return {"name": alias, "label": fleet.get("label", alias),
            "detail": detail.strip() if isinstance(detail, str) and detail.strip() and len(detail) <= 80 else "",
            "os": machine.get("os_family", fleet.get("os")), "macos": macos_major(machine),
            "tools": present, "capabilities": skills,
            "online": not machine.get("offline") and bool(readings), "at": readings,
            "local": alias == config["name"], "paused": held, "editors": editors,
            "sessions": len(machine.get("agentSessions") or []), "totalMemory": total, "memory": available,
            "disk": budget, "freeDisk": disk, "totalDisk": machine.get("disk_total_bytes", 0),
            "slots": max(0, fleet.get("slots", 1) - len(reserved)), "usedSlots": len(reserved),
            "holding": memory_holders(machine),
            "cores": machine.get("cpu_count"), "load": (stats.get("cpuPercent") or 0) / 100,
            "statbar": bool(stats.get("statBarVersion")), "pressure": pressure if not machine.get("offline") else [],
            "benchmark": bool(lab.get("benchmark")), "gpuLock": bool(lab.get("gpu_lock")),
            "route": {"kind": path.get("route", "unknown"), "ms": path.get("connectMs")},
            "reason": "Host did not answer" if machine.get("offline") else ""}


def project_status(config, snapshot):
    from .editor import observed
    hosts = {a: host_summary(a, m, snapshot, config) for a, m in snapshot["machines"].items()}
    return {"pulses": observed(config, snapshot), "backend": "Build Fleet", "connected": not snapshot.get("degraded"),
            "hosts": list(hosts.values()),
            "tasks": [explain_memory(task_summary(config, j), hosts) for j in snapshot["jobs"] if j.get("spec")],
            "at": snapshot.get("at", time.time())}
