"""Measure the machine and project inventory without opening editor content."""
import ctypes
import os
from pathlib import Path
import re
import shutil
import sys
import time

from . import capabilities, connections, projects, runaway, storage
from .settings import GIB, paths, system

KNOWN_TOOLS = ("git", "python3", "python", "node", "npm", "cargo", "go", "cmake", "clang",
               "dotnet", "java", "xcodebuild", "swift", "make", "ffmpeg")
# Extra binaries that prove a skill. They are not assumed to exist.
CAPABILITY_TOOLS = ("godot", "godot4", "blender", "gcc", "ps3recomp", "docker", "podman",
                    "distrobox", "msbuild", "unrealeditor")
EDITORS = {"code": "VS Code", "code.exe": "VS Code", "visual studio code": "VS Code",
           "xcode": "Xcode", "zed": "Zed", "codex": "Codex", "claude": "Claude Code",
           "opencode": "OpenCode", "cursor": "Cursor", "cursor.exe": "Cursor",
           "devenv.exe": "Visual Studio", "idea": "IntelliJ IDEA", "nvim": "Neovim"}


def memory():
    if sys.platform.startswith("linux"):
        values = {k: int(v.split()[0]) * 1024 for k, v in
                  (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
        capacity, available = values["MemTotal"], values["MemAvailable"]
        # Respect container limits when probing inside cgroup v2.
        try:
            limit = int(Path("/sys/fs/cgroup/memory.max").read_text())
            current = int(Path("/sys/fs/cgroup/memory.current").read_text())
            return min(limit, capacity), max(0, min(available, limit - current))
        except (OSError, ValueError):
            return capacity, available
    if os.name == "nt":
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("more", ctypes.c_uint64 * 5)]
        state = Status()
        state.length = ctypes.sizeof(state)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
            return state.total, state.available
    if sys.platform == "darwin":
        capacity = int(connections.read(["/usr/sbin/sysctl", "-n", "hw.memsize"]).strip() or 0)
        raw = connections.read(["/usr/bin/vm_stat"])
        block = re.search(r"page size of (\d+)", raw)
        if block:
            free = sum(int(v) for v in re.findall(r"Pages (?:free|inactive|speculative):\s+(\d+)", raw))
            return capacity, min(free * int(block[1]), capacity)
    return 0, 0


def editor_names():
    if os.name == "nt":
        import csv
        lines = connections.read(["tasklist.exe", "/fo", "csv", "/nh"]).splitlines()
        names = [r[0] for r in csv.reader(lines) if r]
    else:
        lines = connections.read(["ps", "-x", "-o", "comm="]).splitlines()
        names = [Path(line.strip()).name for line in lines]
    return sorted({EDITORS[n.casefold()] for n in names if n.casefold() in EDITORS})


def statbar():
    if sys.platform == "darwin":
        binary = "/Applications/StatBar.app/Contents/MacOS/StatBar"
        if Path(binary).is_file():
            return connections.read_object([binary, "--snapshot", "--json"]) or {}
    if sys.platform.startswith("linux") and shutil.which("statbar"):
        value = connections.read_object(["statbar", "show", "--json"]) or {}
        if not 0 <= time.time() - value.get("time", 0) < 45:
            return {}
        by_id = {row["id"]: row for row in value.get("rows", [])}
        out = {"memory": {"pressure": "warning" if by_id.get("mem", {}).get("severity", 0) >= 3 else "normal"},
               "thermalState": "serious" if by_id.get("temp", {}).get("severity", 0) >= 3 else "nominal"}
        if by_id.get("cpu", {}).get("fraction") is not None:
            out["cpuPercent"] = by_id["cpu"]["fraction"] * 100
        return out
    return {}


def integrity():
    """Btrfs counters survive reboots. Surface the observation without resetting it."""
    if not sys.platform.startswith("linux"):
        return []
    events = []
    for stats in Path("/sys/fs/btrfs").glob("*/devinfo/*/error_stats"):
        try:
            for line in stats.read_text().splitlines():
                key, value = line.split()
                if int(value) > 0:
                    events.append({"kind": key, "count": int(value)})
        except (OSError, ValueError):
            continue
    return events


def cpu_sample():
    if os.name == "nt":
        values = [ctypes.c_uint64() for _ in range(3)]
        if ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(v) for v in values)):
            return values[0].value, values[1].value + values[2].value
    if sys.platform.startswith("linux"):
        parts = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]
        return int(parts[3]), sum(map(int, parts))
    return None


def local(config, requires=(), drives=None):
    """StatBar can narrow admission. System memory is the independent fallback."""
    then = cpu_sample()
    stats = statbar()
    drives = drives if drives is not None else storage.volumes(config)
    # A single job can use the largest eligible drive. The worker still prefers
    # scratch for jobs that fit there, after it knows their exact size.
    working = max(storage.working_volumes(drives), key=lambda r: r["available"], default=None)
    total, available = memory()
    reserve = min(6 * GIB, max(1536 * 1024**2, int(.14 * total)))
    usable = max(0, available - reserve)
    ready = stats.get("readiness", {})
    if "availableForJobBytes" in ready:
        usable = min(usable, max(ready["availableForJobBytes"], 0))
    pressure = []
    level = (stats.get("memory") or {}).get("pressure", "unknown")
    if level in ("warning", "critical", "high", "serious"):
        pressure.append("memory pressure")
    thermal = stats.get("thermalState") or ""
    if thermal.startswith(("critical", "serious")):
        pressure.append("thermal pressure")
    if stats.get("swapOutBytesPerSecond", 0) > 16 * 1024 ** 2:
        pressure.append("active swapping")
    cpu = stats.get("cpuPercent")
    if cpu is None and then:
        time.sleep(.12)
        now = cpu_sample()
        if now and now[1] > then[1]:
            cpu = 100 * (1 - (now[0]-then[0]) / (now[1]-then[1]))
    if cpu is None and hasattr(os, "getloadavg"):
        cpu = 100 * os.getloadavg()[0] / max(1, os.cpu_count() or 1)
    load = round(max(0, min(1, (cpu or 0) / 100)), 3)
    if load >= .86:
        pressure.append("CPU pressure")
    hogs = runaway.watch(act=config.get("client") is not True)
    if any(item["action"] == "stop" for item in hogs):
        pressure.append("runaway process")
    errors = integrity()
    if errors:
        pressure.append("storage integrity review")
    if not working:
        pressure.append("working drive reserve")
    slots = max(0, min(8, int(config.get("slots", 1)), int(ready.get("buildSlots", 8))))
    tools = sorted(t for t in set(KNOWN_TOOLS).union(CAPABILITY_TOOLS).union(requires)
                   if re.fullmatch(r"[A-Za-z0-9][-A-Za-z0-9_.+]{0,62}", t) and shutil.which(t))
    runtimes = capabilities.observe(paths(config))
    skills = capabilities.card(system(), tools, environments=runtimes,
                               hardware={"memoryBytes": total})["skills"]
    return {"name": config.get("name", "local"), "os": system(), "local": True, "online": True,
            "at": time.time(), "route": {"kind": "local"}, "pressure": pressure, "slots": slots,
            "memory": usable, "totalMemory": total, "disk": working["available"] if working else 0,
            "volume": working["name"] if working else None, "load": load, "tools": tools,
            "capabilities": skills, "environments": runtimes,
            "statbar": bool(stats), "editors": editor_names(), "integrity": errors,
            "runaways": hogs, "paused": bool(config.get("paused")),
            "protected": bool(config.get("protectDesktop"))}


def inventory(config):
    """Return only names, resource totals, and counts. Never return repository roots."""
    from .editor import editors
    items = projects.discover(config)
    try:
        projects.remember(items)
    except (OSError, ValueError):
        pass
    sync = connections.sessions()
    sessions = []
    for row in sync["items"]:
        item = {k: row[k] for k in ("name", "state", "mode", "peer", "conflicts", "cycles", "ignoredCaches")}
        item["projects"] = [Path(folder).name for folder, _ in row["roots"]]
        item["issues"] = sorted(set("Git metadata" if p.startswith(".git/") else
                                    "Log file" if p.endswith(".log") else "Project file" for p in row["paths"]))
        sessions.append(item)
    return {"at": time.time(), "name": config.get("name", "local"), "editors": editor_names(),
            "connections": editors(), "sync": {"available": sync["available"], "items": sessions},
            "projects": [{k: p[k] for k in ("id", "name", "kind", "os", "tools", "capabilities")} for p in items],
            "volumes": storage.volumes(config), "integrity": integrity()}
