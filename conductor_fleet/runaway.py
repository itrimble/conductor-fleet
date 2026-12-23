"""Name a process that is sitting on a core, and stop only an abandoned one.

A compile in a terminal, a model server, a copy, and anything Conductor did not
see lose its terminal are left running. The process that prompted this check
was an orphaned `bun run` wrapper: no terminal, parent launchd, one core for
days, and its child was idle. That shape is stopped. A system daemon is named
and left alone.
"""
import os
from pathlib import Path
import shlex
import signal
import sys
import time

from . import connections

HOT = 85.0
REPORT_CPU = 3 * 60
SYSTEM_CPU = 10 * 60
STOP_AFTER = 45 * 60
STOP_RATIO = 0.8
CHILD_CPU = 20.0
# Windows has no SIGKILL; its SIGTERM already ends the process outright.
HARD_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
KILL_AFTER = 8.0
KEEP = ("omlx", "ollama", "buildctl", "conductor", "buildfleet", "mutagen", "rsync",
        "ffmpeg", "halogen", "gufo", "llama", "vllm", "comfy", "bench-run",
        "aibenchmarksuite", "tailscale", "statbar", "windowserver", "kernel_task",
        "fseventsd", "coreaudiod", "mds_stores", "backupd", "photoanalysis", "cloudd")
SYSTEM_PREFIX = ("/system/", "/usr/libexec/", "/usr/sbin/", "/usr/bin/", "/sbin/",
                 "/bin/", "/library/apple/")
_sigterm_at = {}


def duration(text):
    """Parse [[dd-]hh:]mm:ss[.fraction] from ps. Minutes may exceed 59."""
    days = 0
    if "-" in text:
        day, text = text.split("-", 1)
        days = int(day)
    parts = text.split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours, minutes, seconds = 0, parts[0], parts[1]
    elif len(parts) == 1:
        hours, minutes, seconds = 0, 0, parts[0]
    else:
        raise ValueError("unreadable duration")
    return int(days * 86400 + float(hours) * 3600 + float(minutes) * 60 + float(seconds))


def parse_line(line):
    fields = line.split(None, 9)
    if len(fields) < 10:
        return None
    try:
        pid, ppid, state, cpu, age, used, tty, uid, comm, command = fields
        return {"pid": int(pid), "ppid": int(ppid), "state": state, "cpu": float(cpu),
                "age": duration(age), "cpu_seconds": duration(used), "tty": tty,
                "uid": int(uid), "comm": comm, "command": command.strip()}
    except (TypeError, ValueError):
        return None


def label(command):
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    if not parts:
        return "process"
    name = Path(parts[0]).name or "process"
    tail = next((Path(part).name for part in reversed(parts[1:]) if part and not part.startswith("-")), "")
    text = name if not tail or tail == name else f"{name} … {tail}"
    return text[:80]


def _system(row):
    exe = (row["command"].split(None, 1) or [""])[0].casefold()
    return exe.startswith(SYSTEM_PREFIX)


def _protected(row):
    if _system(row):
        return True
    blob = f"{row['comm']} {row['command']}".casefold()
    return any(word in blob for word in KEEP)


def _attached(row):
    return row["tty"] not in {"?", "??", "-"} or "+" in row["state"]


def classify(rows, uid, ancestors=()):
    """Return hot processes. action is stop only for an abandoned full core."""
    ancestors = set(ancestors)
    busy = {row["ppid"] for row in rows if row["cpu"] >= CHILD_CPU}
    found = []
    for row in rows:
        if row["pid"] in (0, 1) or row["cpu"] < HOT or not row["state"].startswith("R"):
            continue
        owned = row["uid"] == uid
        if not owned and row["cpu_seconds"] < SYSTEM_CPU:
            continue
        if owned and row["cpu_seconds"] < REPORT_CPU:
            continue
        age = max(row["age"], 1)
        abandoned = (owned and not _protected(row) and row["pid"] not in ancestors
                     and not _attached(row) and row["ppid"] == 1 and row["pid"] not in busy
                     and row["age"] >= STOP_AFTER and row["cpu_seconds"] >= STOP_AFTER
                     and row["cpu_seconds"] / age >= STOP_RATIO)
        found.append({"pid": row["pid"], "label": label(row["command"]), "cpu": round(row["cpu"], 1),
                      "age": row["age"], "cpuSeconds": row["cpu_seconds"],
                      "action": "stop" if abandoned else "watch", "stopped": False})
    found.sort(key=lambda item: (item["action"] != "stop", -item["cpu"], -item["age"]))
    return found[:8]


def sample():
    if os.name == "nt":
        return []
    column = "command=" if sys.platform == "darwin" else "args="
    text = connections.read(
        ["ps", "-ax", "-o", f"pid=,ppid=,stat=,pcpu=,etime=,time=,tty=,uid=,comm=,{column}"], timeout=8)
    return [row for line in text.splitlines() if (row := parse_line(line))]


def _signal(pid, sig):
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def watch(rows=None, killer=None, uid=None, now=None, ancestors=None, act=True):
    """Sample, name every hot process, and signal an abandoned one.

    The first look sends SIGTERM. A process still in that state eight seconds
    later gets SIGKILL. A missing process is not an error. A client passes
    act=False and only receives the names.
    """
    try:
        rows = sample() if rows is None else rows
        if uid is None:
            uid = os.getuid()
        if ancestors is None:
            by_pid = {row["pid"]: row for row in rows}
            ancestors = []
            pid = os.getpid()
            while pid and pid not in ancestors:
                ancestors.append(pid)
                parent = by_pid.get(pid)
                pid = parent["ppid"] if parent else 0
        findings = classify(rows, uid, ancestors)
    except (OSError, ValueError, TypeError):
        return []
    if not act:
        for item in findings:
            if item["action"] == "stop":
                item["action"] = "watch"
        return findings
    killer = killer or _signal
    clock = time.monotonic() if now is None else now
    live = {row["pid"] for row in rows}
    for item in findings:
        if item["action"] != "stop":
            continue
        pid = item["pid"]
        sent = _sigterm_at.get(pid)
        if sent is None:
            if killer(pid, signal.SIGTERM):
                _sigterm_at[pid] = clock
        elif clock - sent >= KILL_AFTER and killer(pid, HARD_KILL):
            item["stopped"] = True
    for pid in [pid for pid in _sigterm_at if pid not in live]:
        _sigterm_at.pop(pid, None)
    return findings
