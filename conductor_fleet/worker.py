"""One-shot trusted worker, also used on the originating machine."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

from . import placement, probes, projects, storage, store, wire
from .settings import TICKET, home, private, put_json, system


def ledger():
    db = sqlite3.connect(private(home()) / "worker.sqlite", timeout=8, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS execution(
        ticket TEXT PRIMARY KEY, host TEXT, memory INTEGER, disk INTEGER,
        at REAL, folder TEXT, result TEXT)""")
    return db


def reserve(db, header, host, base):
    with store.transaction(db):
        if db.execute("SELECT 1 FROM execution WHERE ticket=?", (header["ticket"],)).fetchone():
            return ["Ticket already recorded"]
        existing = [dict(r) for r in db.execute("SELECT * FROM execution WHERE result IS NULL")]
        if any(time.time() - r["at"] > store.TTL for r in existing):
            return ["Unreconciled worker ticket"]
        reasons = placement.blockers(host, header["spec"], existing, time.time())
        if not reasons:
            spec = header["spec"]
            db.execute("INSERT INTO execution VALUES(?,?,?,?,?,?,NULL)", (
                header["ticket"], host["name"], spec["memory"], spec["disk"], time.time(), str(base)))
        return reasons


def record(db, base, receipt):
    put_json(base / "receipt.json", receipt)
    db.execute("UPDATE execution SET result=?,at=? WHERE ticket=? AND result IS NULL",
               (store.encode(receipt), time.time(), receipt["ticket"]))


def report(db, ticket, out):
    item = db.execute("SELECT * FROM execution WHERE ticket=?", (ticket,)).fetchone()
    if not item:
        wire.put(out, {"state": "unknown", "ticket": ticket})
        return
    folder = Path(item["folder"])
    if not item["result"]:
        if (folder / "receipt.json").is_file():
            data = json.loads((folder / "receipt.json").read_bytes())
            if data.get("ticket") != ticket:
                raise ValueError("Mismatched worker receipt")
            record(db, folder, data)
        else:
            wire.put(out, {"state": "pending", "ticket": ticket})
            return
    else:
        data = json.loads(item["result"])
    wire.put(out, data)
    wire.send(out, folder / "results", data.get("outputs", []))


def stop(process):
    """Only the process group created for this ticket is eligible for timeout."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(process.pid)],
                       capture_output=True, timeout=10)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=10)


def run_command(db, base, header, config):
    spec, ticket = header["spec"], header["ticket"]
    work = base / "work"
    scratch = private(base / "scratch")
    before = time.monotonic()
    check = "failed"
    code = 1
    rows = []
    for name in spec["outputs"]:
        if storage.checked_path(work, name).exists():
            raise ValueError("Requested output exists in snapshot")
    # No shell expansion, dotfile loading, or inherited API keys. Commands
    # are trusted, user-submitted code and run as the signed-in user.
    flags = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    with (base / "output.log").open("xb") as log:
        try:
            process = subprocess.Popen(spec["argv"], cwd=work, env=wire.clean_environment(scratch, header["task"]),
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **flags)
        except OSError:
            return 127, "could not start command", [], 0
        refreshed = before
        try:
            while process.poll() is None:
                now = time.monotonic()
                total, free, _ = storage.disk_info(base)
                if now - before >= spec["timeout"]:
                    stop(process)
                    check = "time budget exceeded"
                    break
                if free < storage.reserve(total):
                    stop(process)
                    check = "drive reserve reached"
                    break
                if now - refreshed > 10:
                    db.execute("UPDATE execution SET at=? WHERE ticket=?", (time.time(), ticket))
                    refreshed = now
                try:
                    process.wait(timeout=.8)
                except subprocess.TimeoutExpired:
                    pass
            else:
                code = process.returncode
                if code == 0:
                    try:
                        rows = wire.outputs(work, spec["outputs"])
                        results = private(base / "results")
                        for row in rows:
                            src = storage.checked_path(work, row["name"])
                            dest = storage.checked_path(results, row["name"])
                            storage.exclusive_copy(src, dest, row["digest"], row["size"])
                        check = "passed"
                    except (OSError, ValueError):
                        check, rows = "output verification failed", []
        except BaseException:
            stop(process)
            raise
    return code, check, rows, round(time.monotonic() - before, 4)


def refusal(header, reason):
    return {k: header[k] for k in ("ticket", "task", "source", "host")} | {
        "state": "refused", "launched": False, "reason": reason}


def execute(db, header, inp, out, config):
    ticket, spec = header["ticket"], header["spec"]
    if not re.fullmatch("[0-9a-f]{16}", header["task"]):
        raise ValueError("Bad task identifier")
    wire.validate_spec(spec)
    if header["host"] != config["name"] or config.get("backend", "native") != "native":
        raise ValueError("Worker identity or backend mismatch")
    files = header["files"]
    size = wire.check(files, home() / "validation", spec["disk"])
    if size != spec["source_bytes"] or projects.fingerprint(files) != header["source"]:
        raise ValueError("Bad input manifest")
    if db.execute("SELECT 1 FROM execution WHERE ticket=?", (ticket,)).fetchone():
        return report(db, ticket, out)
    host = probes.local(config, spec["requires"])
    if reasons := placement.blockers(host, spec, [], time.time()):
        return wire.put(out, refusal(header, ", ".join(reasons)))
    try:
        base = storage.workspace(config, spec["disk"]) / "tickets" / ticket
    except (ValueError, OSError):
        return wire.put(out, refusal(header, "Working drive unavailable"))
    reasons = reserve(db, header, host, base)
    if reasons:
        if "Ticket already recorded" in reasons:
            return report(db, ticket, out)
        return wire.put(out, refusal(header, ", ".join(reasons)))
    base.mkdir(mode=0o700, parents=True, exist_ok=False)
    work = private(base / "work")
    try:
        wire.put(out, {"state": "ready", "ticket": ticket})
        wire.receive(inp, work, files, size)
        current = probes.local(config, spec["requires"])
        need = {**spec, "disk": max(1, spec["disk"] - size)}
        if placement.blockers(current, need, [], time.time()):
            raise ValueError("Pressure changed")
        if storage.disk_info(base)[1] < storage.reserve(storage.disk_info(base)[0]) + need["disk"]:
            raise ValueError("Storage changed")
    except (OSError, ValueError):
        reject = refusal(header, "Prelaunch validation failed")
        record(db, base, reject)
        return wire.put(out, reject)
    put_json(base / "launch.json", {"task": header["task"], "ticket": ticket, "at": time.time()})
    code, check, rows, elapsed = run_command(db, base, header, config)
    receipt = {key: header[key] for key in ("ticket", "source", "task", "host")}
    receipt.update(state="succeeded" if check == "passed" else "failed", os=system(),
                   outputs=rows, exit=code, check=check, elapsed=elapsed, at=time.time())
    record(db, base, receipt)
    # Retain only outputs, the local log and the receipt. Clean disposable
    # inputs after durable completion, never the original project.
    for name in ("work", "scratch"):
        shutil.rmtree(base / name, ignore_errors=True)
    report(db, ticket, out)


def serve_one(config, local=False, inp=None, out=None):
    inp, out = inp or sys.stdin.buffer, out or sys.stdout.buffer
    header = wire.get(inp)
    if not local and not config.get("acceptJobs"):
        raise ValueError("Worker disabled. Enable it explicitly on this machine.")
    if header.get("action") == "probe":
        return wire.put(out, probes.local(config, header.get("requires", [])))
    if not TICKET.fullmatch(header.get("ticket", "")):
        raise ValueError("Invalid ticket")
    db = ledger()
    try:
        if header.get("action") == "receipt":
            return report(db, header["ticket"], out)
        if header.get("action") == "run":
            return execute(db, header, inp, out, config)
        raise ValueError("Unknown worker action")
    finally:
        db.close()
