"""Durable queue and admission. Keep I/O and process launches outside transactions."""
from contextlib import contextmanager
from importlib.resources import files
import json
import secrets
import sqlite3
import time

from .placement import decide, family
from .settings import home, private

FINAL = ("succeeded", "failed", "cancelled", "skipped")
RUNNING = ("reserved", "running", "uncertain")
TTL = 90


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def connect(folder=None):
    path = private(folder or home()) / "queue.sqlite"
    db = sqlite3.connect(path, timeout=8, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not version:
        db.executescript(files("conductor_fleet").joinpath("migrations/001.sql").read_text("utf-8"))
    elif version != 1:
        db.close()
        raise ValueError("Unknown queue format. Upgrade Conductor.")
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def event(db, task, kind, detail="", at=None):
    db.execute("INSERT INTO event(at,task,kind,detail) VALUES(?,?,?,?)",
               (at or time.time(), task, kind, detail[:1024]))


def upsert(db, project):
    db.execute("""INSERT INTO project VALUES(:id,:name,:root,:kind,:editor,:seen)
        ON CONFLICT(id) DO UPDATE SET name=excluded.name,kind=excluded.kind,seen=excluded.seen,
        editor=COALESCE(NULLIF(excluded.editor,''),project.editor)""", project)


def task(db, identifier):
    row = db.execute("SELECT t.*,p.root,p.name FROM task t JOIN project p ON t.project=p.id WHERE t.id=?",
                     (identifier,)).fetchone()
    if not row:
        raise ValueError("Unknown task")
    return {**row, "spec": json.loads(row["spec"])}


def enqueue(db, project, spec, key, digest, now=None):
    now = time.time() if now is None else now
    with transaction(db):
        upsert(db, project)
        existing = db.execute("SELECT id,project,source,spec FROM task WHERE request_key=?", (key,)).fetchone()
        if existing:
            def execution(blob):
                return {k: v for k, v in blob.items() if k not in ("editor", "preference")}
            if (existing["project"], existing["source"], execution(json.loads(existing["spec"]))) != (
                    project["id"], digest, execution(spec)):
                raise ValueError("Submission key already used with different inputs")
            return existing["id"]
        # Dependencies must already exist, preventing cycles by construction.
        for dependency in spec.get("after", []):
            task(db, dependency)
        identifier = secrets.token_hex(8)
        db.execute("""INSERT INTO task(id,request_key,project,step,spec,state,created,updated,source)
                   VALUES(?,?,?,?,?,'queued',?,?,?)""",
                   (identifier, key, project["id"], spec["step"], encode(spec), now, now, digest))
        event(db, identifier, "queued", spec["step"], now)
        return identifier


def history(db):
    from .forecast import DAY, features
    # Read a compact projection. Source manifests may have many thousands of entries.
    rows = db.execute("""SELECT o.*, t.project, t.created, json_extract(t.spec,'$.os') AS os,
            json_extract(t.spec,'$.step') AS step, json_extract(t.spec,'$.memory') AS memory,
            json_extract(t.spec,'$.disk') AS disk, json_extract(t.spec,'$.source_bytes') AS source_bytes,
            json_extract(t.spec,'$.requires') AS tools, json_extract(t.spec,'$.outputs') AS outputs,
            json_extract(t.spec,'$.argv[0]') AS cmd, json_extract(t.spec,'$.argv[1]') AS arg
        FROM outcome o JOIN task t ON t.id=o.task WHERE o.passed=1 ORDER BY o.at DESC LIMIT 1200""")
    results = []
    for row in rows:
        r = dict(row)
        if 0 < r["elapsed"] < DAY * 7:
            r.update(argv=[v for v in (r.pop("cmd"), r.pop("arg")) if v is not None],
                     requires=json.loads(r.pop("tools") or "[]"), outputs=json.loads(r["outputs"] or "[]"))
            results.append({**features(r, r["host"]), "family": r["family"], "elapsed": r["elapsed"],
                            "updated": r["at"], "created": r["created"], "active": r["elapsed"]})
    return results


def pending(db):
    return [r[0] for r in db.execute("SELECT id FROM task WHERE state='queued' ORDER BY created,id")]


def _requeue(db, row, why, now):
    db.execute("DELETE FROM lease WHERE task=?", (row["id"],))
    db.execute("""UPDATE task SET state='queued',reason=?,host=NULL,ticket=NULL,updated=? WHERE id=?""",
               (why, now, row["id"]))
    event(db, row["id"], "queued", why, now)


def expire(db, now):
    for row in db.execute("""SELECT t.* FROM task t JOIN lease l ON l.task=t.id
                             WHERE l.expires<=? AND state IN ('running','reserved')""", (now,)).fetchall():
        if row["state"] == "reserved":
            _requeue(db, row, "Reservation expired before launch", now)
        else:
            uncertain(db, row["id"], row["ticket"], now)


def uncertain(db, identifier, ticket, now=None):
    now = time.time() if now is None else now
    changed = db.execute("""UPDATE task SET state='uncertain',reason='Receipt required',updated=?
                            WHERE state='running' AND id=? AND ticket=?""", (now, identifier, ticket))
    if changed.rowcount:
        event(db, identifier, "uncertain", "Awaiting worker receipt", now)


def _defer(db, row, why, now):
    if row["reason"] != why:
        db.execute("UPDATE task SET reason=?,updated=? WHERE id=?", (why, now, row["id"]))
        event(db, row["id"], "waiting", why, now)


def _dependencies(db, row, now):
    states = [task(db, dep)["state"] for dep in row["spec"].get("after", [])]
    if any(s in FINAL and s != "succeeded" for s in states):
        db.execute("UPDATE task SET state='skipped',reason='Dependency failed',updated=? WHERE id=?",
                   (now, row["id"]))
        event(db, row["id"], "skipped", "Dependency failed", now)
        return False
    if any(s != "succeeded" for s in states):
        _defer(db, row, "Waiting for prerequisite work", now)
        return False
    return True


def protected(db, row, hosts, now):
    """Protect an older runnable request, or the first slot it can use."""
    windows = {}
    older = db.execute("""SELECT id FROM task WHERE state='queued' AND
        (created < ? OR (created=? AND id < ?)) ORDER BY created,id LIMIT 128""",
                       (row["created"], row["created"], row["id"]))
    for previous in older.fetchall():
        old = task(db, previous[0])
        if old["reason"].startswith("Sync ") or any(
            task(db, dep)["state"] != "succeeded" for dep in old["spec"].get("after", [])
        ):
            continue
        for h in hosts:
            name = h["name"]
            old_spec = old["spec"]
            if old_spec.get("pin") and old_spec["pin"] != name:
                continue
            if old_spec.get("os", "any") not in ("any", h.get("os")):
                continue
            if set(old_spec.get("requires", [])) - set(h.get("tools", [])):
                continue
            if old_spec["memory"] > h.get("totalMemory", h.get("memory", 0)):
                continue
            if old_spec["disk"] > h.get("disk", 0):
                continue
            # Give the oldest request a chance to start. Limit the hold
            # to machines that match. Do not starve behind a permanently
            # blocked resource or an unsupervised submission.
            if now - old["updated"] <= 20 and not old["reason"]:
                windows[name] = 0
            elif old["reason"] and "execution slot" in old["reason"]:
                active = db.execute("""SELECT issued,spec FROM lease JOIN task ON lease.task=task.id
                                    WHERE lease.host=? AND task.state='running'""", (name,)).fetchall()
                if active:
                    remaining = min(r["issued"] + json.loads(r["spec"])["timeout"] - now for r in active)
                    windows[name] = min(windows.get(name, remaining), remaining)
    return windows


def reserve(db, identifier, hosts, sync_block="", now=None):
    now = time.time() if now is None else now
    with transaction(db):
        expire(db, now)
        row = task(db, identifier)
        if row["state"] != "queued" or not _dependencies(db, row, now):
            return None
        if sync_block:
            _defer(db, row, sync_block, now)
            return None
        spec = row["spec"]
        active = [dict(r) for r in db.execute("SELECT * FROM lease")]
        if any(r["root"] == row["root"] and (r["writer"] or spec.get("writer")) for r in active):
            _defer(db, row, "Another editor holds this worktree", now)
            return None
        held = {r[0] for r in db.execute("SELECT host FROM task WHERE state='uncertain'")}
        candidates = [{**h, "uncertain": h.get("uncertain") or h["name"] in held} for h in hosts]
        result = decide(candidates, spec, history(db), active, now, protected(db, row, hosts, now))
        selected = result["selected"]
        if selected or row["reason"] != result["explanation"]:
            db.execute("""INSERT INTO decision(task,at,policy,prediction,alternatives,selected,explanation)
                   VALUES(?,?,?,?,?,?,?)""", (identifier, now, result["policy"], encode(result["prediction"]),
                                             encode(result["alternatives"]), selected, result["explanation"]))
        if not selected:
            _defer(db, row, result["explanation"], now)
            return None
        ticket = secrets.token_hex(16)
        db.execute("""INSERT INTO lease VALUES(?,?,?,?,?,?,?,?,?)""", (
            identifier, selected, row["root"], int(spec.get("writer", False)), spec["memory"],
            spec["disk"], now, now + TTL, now))
        db.execute("""UPDATE task SET host=?,state='reserved',ticket=?,updated=?,reason=? WHERE id=?""",
                   (selected, ticket, now, result["explanation"], identifier))
        event(db, identifier, "reserved", selected, now)
        return task(db, identifier)


def begin(db, identifier, ticket, adapter, now=None):
    now = time.time() if now is None else now
    with transaction(db):
        expire(db, now)
        change = db.execute("""UPDATE task SET state='running',updated=?,attempts=attempts+1
                        WHERE id=? AND ticket=? AND state='reserved'""", (now, identifier, ticket))
        if change.rowcount != 1:
            return False
        db.execute("INSERT INTO run(task,ticket,started,adapter) VALUES(?,?,?,?)",
                   (identifier, ticket, now, adapter))
        event(db, identifier, "running", adapter, now)
        return True


def heartbeat(db, identifier, ticket):
    now = time.time()
    db.execute("""UPDATE lease SET renewed=?,expires=? WHERE task=? AND EXISTS
               (SELECT 1 FROM task WHERE id=? AND ticket=? AND state='running')""",
               (now, now + TTL, identifier, identifier, ticket))


def refused(db, identifier, ticket, reason):
    """Only an explicit prelaunch refusal can requeue an attempted transmission."""
    with transaction(db):
        row = task(db, identifier)
        if row["state"] not in ("running", "reserved", "uncertain") or row["ticket"] != ticket:
            raise ValueError("Unexpected prelaunch ticket")
        db.execute("DELETE FROM run WHERE task=? AND ticket=?", (identifier, ticket))
        _requeue(db, row, reason, time.time())


def finish(db, receipt):
    with transaction(db):
        identifier = receipt["task"]
        row = task(db, identifier)
        if any(row[k] != receipt[k] for k in ("ticket", "source", "host")):
            raise ValueError("Receipt does not match reservation")
        if row["state"] in FINAL:
            if get_receipt(db, identifier) == receipt:
                return
            raise ValueError("Conflicting terminal receipt")
        if row["state"] not in ("running", "uncertain"):
            raise ValueError("Missing launch record")
        successful = receipt["state"] == "succeeded"
        if receipt["state"] not in ("succeeded", "failed") or (successful and (
            receipt["check"] != "passed" or receipt["exit"] != 0 or not receipt.get("verified")
        )):
            raise ValueError("Unverified outcome")
        now = time.time()
        db.execute("INSERT INTO receipt VALUES(?,?,?)", (identifier, now, encode(receipt)))
        db.execute("UPDATE run SET ended=?,exit_code=? WHERE task=?", (now, receipt["exit"], identifier))
        db.execute("UPDATE task SET state=?,updated=?,reason=? WHERE id=?",
                   (receipt["state"], now, receipt["check"], identifier))
        db.execute("DELETE FROM lease WHERE task=?", (identifier,))
        db.execute("INSERT INTO outcome VALUES(?,?,?,?,?,?)", (
            identifier, row["host"], family(row["spec"], receipt["os"]),
            receipt["elapsed"], int(successful), now))
        event(db, identifier, receipt["state"], receipt["check"], now)


def cancel(db, identifier):
    with transaction(db):
        row = task(db, identifier)
        if row["state"] not in ("queued", "reserved"):
            raise ValueError("Only requests that have not launched can be withdrawn")
        db.execute("DELETE FROM lease WHERE task=?", (identifier,))
        db.execute("UPDATE task SET state='cancelled',updated=?,reason='Withdrawn' WHERE id=?",
                   (time.time(), identifier))
        event(db, identifier, "cancelled")


def get_receipt(db, identifier):
    row = db.execute("SELECT body FROM receipt WHERE task=?", (identifier,)).fetchone()
    return json.loads(row[0]) if row else None


def archive_receipt(db, receipt):
    db.execute("INSERT OR REPLACE INTO archive VALUES(:digest,:size,:volume,:verified)", receipt)


def archive_lookup(db, digest):
    row = db.execute("SELECT * FROM archive WHERE digest=?", (digest,)).fetchone()
    if not row:
        raise ValueError("Archive receipt not found")
    return dict(row)
