"""Coordinate a native queue across editors and a set of opt-in SSH workers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from . import connections, probes, projects, storage, store, wire
from .settings import check_name, command, paths, private, home


def peer_command(config, alias):
    if alias == config["name"]:
        return [*command(), "_local"]
    if check_name(alias) not in config.get("peers", []):
        raise ValueError("Worker is no longer enrolled")
    return [*connections.ssh(alias), "conductor", "peer"]


def probe_remote(config, alias, requires, tails):
    routing = connections.route(alias, tails)
    unavailable = {"name": alias, "route": routing, "online": False, "at": time.time()}
    if routing["kind"] == "unreachable":
        return unavailable
    try:
        message = {"action": "probe", "requires": requires}
        result = subprocess.run(peer_command(config, alias), capture_output=True,
                                input=store.encode(message).encode() + b"\n", timeout=20, check=True)
        row = json.loads(result.stdout)
        if row["name"] != alias:
            return {**unavailable, "reason": "worker identity mismatch"}
        return {**row, "local": False, "route": routing}
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        return {**unavailable, "reason": "worker unavailable"}


def hosts(config, requires=(), drives=None):
    peers = config.get("peers", [])
    tails = connections.tailnet() if peers else {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        requests = [pool.submit(probes.local, config, requires, drives)]
        requests.extend(pool.submit(probe_remote, config, alias, requires, tails) for alias in peers)
        return [request.result() for request in requests]


def submit(db, config, root, spec, extras=(), key=None):
    """Explicit submission is the only source of executable commands."""
    if config.get("backend", "native") != "native":
        raise ValueError("Use the configured broker")
    wire.validate_spec(spec)
    root = root.resolve(strict=True)
    if root in [p.resolve() for p in paths(config)]:
        raise ValueError("Submit one project at a time")
    from .observation import guard_all
    origin = projects.editor()
    project = projects.project(root, origin)
    blocked = guard_all(config, root)
    if blocked:
        raise ValueError(blocked + ". No snapshot taken. Resolve before submission.")
    if spec.get("pin") and spec["pin"] not in [config["name"], *config.get("peers", [])]:
        raise ValueError("Pinned worker is not enrolled")
    source = projects.manifest(root, extras)
    if set(spec["outputs"]).intersection(r["name"] for r in source["files"]):
        raise ValueError("An output would overwrite an input")
    from . import planning
    hint = planning.preference(config, {**spec, "source_bytes": source["size"]})
    base = storage.workspace(config, source["size"] * 2 + 1048576)
    from .retention import locked
    with locked(private(home()) / "inputs.lock", create=True):
        snapshot, location = projects.capture(root, extras, base)
        if snapshot != source:
            raise ValueError("Project changed. Review the source and resubmit.")
        blocked = guard_all(config, root)
        if blocked:
            raise ValueError(blocked)
        meta = {**spec, "snapshot": str(location), "files": source["files"], "source_bytes": source["size"],
                "disk": spec["disk"] + source["size"], "editor": origin, "preference": hint,
                "project_id": project["id"]}
        # Identical active work from two editors should share the same receipt.
        if not key:
            fingerprint = hashlib.sha256(store.encode([project["id"], source["digest"], spec]).encode()).hexdigest()
            key = "auto-" + fingerprint
            existing = db.execute("SELECT id,state FROM task WHERE request_key=?", (key,)).fetchone()
            if existing and existing["state"] not in store.FINAL:
                return existing["id"]
            if existing:
                db.execute("UPDATE task SET request_key=? WHERE id=? AND request_key=?",
                           (key + "-" + existing["id"], existing["id"], key))
        return store.enqueue(db, project, meta, key, source["digest"])


@contextmanager
def heartbeat(identifier, ticket, folder):
    finished = threading.Event()
    def refresh():
        db = store.connect(folder)
        try:
            while not finished.wait(12):
                store.heartbeat(db, identifier, ticket)
        finally:
            db.close()
    thread = threading.Thread(target=refresh, daemon=True)
    thread.start()
    try:
        yield
    finally:
        finished.set()
        thread.join(10)


def verify_identity(row, message):
    if message.get("ticket") != row["ticket"]:
        raise ValueError("Mismatched ticket")
    if message.get("state") in ("pending", "unknown", "ready"):
        return
    if message.get("task") != row["id"] or any(message.get(k) != row[k] for k in ("host", "source")):
        raise ValueError("Receipt mismatch")


def collect(row, receipt, stream):
    verify_identity(row, receipt)
    if receipt["state"] not in ("succeeded", "failed"):
        raise ValueError("No terminal receipt")
    output = receipt["outputs"]
    spec = row["spec"]
    if receipt["state"] == "succeeded":
        if [r["name"] for r in output] != spec["outputs"]:
            raise ValueError("Worker did not return the declared outputs")
    elif output:
        raise ValueError("Unexpected output from failed work")
    root = Path(spec["snapshot"]).parent.parent
    if not root.is_dir() or not Path(spec["snapshot"]).is_dir():
        raise ValueError("Original working volume is offline")
    destination = private(root / "results") / row["id"]
    size = wire.check(output, destination, spec["disk"])
    total, free, _ = storage.disk_info(root)
    if free - storage.reserve(total) < size:
        raise ValueError("Insufficient space for results")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="receive-") as temp:
        incoming = Path(temp) / "files"
        incoming.mkdir()
        wire.receive(stream, incoming, output, size)
        if not destination.exists():
            incoming.rename(destination)
        for item in output:
            storage.verify_blob(storage.checked_path(destination, item["name"]), item["digest"], item["size"])
    fields = ("task", "host", "ticket", "source", "state", "os", "outputs", "exit", "check", "elapsed", "at")
    selected = {k: receipt[k] for k in fields}
    return {**selected, "verified": True}


def exchange(db, config, row, reconcile=False):
    ticket, spec, identifier = row["ticket"], row["spec"], row["id"]
    header = {"action": "receipt" if reconcile else "run", "ticket": ticket}
    if not reconcile:
        controls = ("step", "os", "timeout", "disk", "memory", "requires", "outputs", "source_bytes",
                    "argv", "pin", "interactive")
        header.update(task=identifier, source=row["source"], host=row["host"], files=spec["files"],
                      spec={k: spec[k] for k in controls if k in spec})
    folder = Path(db.execute("PRAGMA database_list").fetchone()[2]).parent
    transport = peer_command(config, row["host"])
    if not reconcile and not store.begin(db, identifier, ticket, "local" if row["host"] == config["name"] else "ssh"):
        return
    try:
        with heartbeat(identifier, ticket, folder), tempfile.TemporaryFile() as errors:
            with subprocess.Popen(transport, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors) as proc:
                # A network failure leaves the ticket for reconciliation. Killing
                # the transport cannot authorize a second execution.
                timer = threading.Timer((60 if reconcile else spec["timeout"] + 180), proc.kill)
                timer.daemon = True
                timer.start()
                try:
                    wire.put(proc.stdin, header)
                    response = wire.get(proc.stdout)
                    verify_identity(row, response)
                    if response["state"] == "ready" and not reconcile:
                        wire.send(proc.stdin, Path(spec["snapshot"]), spec["files"])
                        response = wire.get(proc.stdout)
                        verify_identity(row, response)
                    proc.stdin.close()
                    if response["state"] == "refused" and response.get("launched") is False:
                        store.refused(db, identifier, ticket, response["reason"])
                    elif response["state"] in ("pending", "unknown"):
                        store.uncertain(db, identifier, ticket)
                    else:
                        store.finish(db, collect(row, response, proc.stdout))
                finally:
                    timer.cancel()
                    if not proc.stdin.closed:
                        proc.stdin.close()
    except BaseException:
        store.uncertain(db, identifier, ticket)
        raise


def tick(db, config, only=None):
    """One scheduler pass. Reservations are serialized, processes can overlap."""
    with store.transaction(db):
        store.expire(db, time.time())
    ids = [i for i in store.pending(db) if not only or i in only]
    if not ids:
        return []
    tasks = [store.task(db, i) for i in ids[:128]]
    requires = sorted({tool for row in tasks for tool in row["spec"]["requires"]})
    from .observation import guard_all, sync_snapshot
    candidates = hosts(config, requires)
    sync = sync_snapshot(config)
    admitted = []
    for row in tasks:
        why = guard_all(config, Path(row["root"]), sync)
        picked = store.reserve(db, row["id"], candidates, why)
        if picked:
            admitted.append(picked)
        if len(admitted) == 8:
            break
    return admitted


def run_one(config, row, folder=None):
    db = store.connect(folder)
    try:
        exchange(db, config, row)
    finally:
        db.close()


def drain(config, only=None, once=False, stop=None):
    db = store.connect()
    try:
        with ThreadPoolExecutor(max_workers=8) as runners:
            running = set()
            while stop is None or not stop.is_set():
                for future in tuple(running):
                    if future.done():
                        running.remove(future)
                        future.exception()  # ambiguous handoffs are in the queue
                if not store.pending(db) and not running:
                    return
                if len(running) < 8:
                    for row in tick(db, config, only):
                        running.add(runners.submit(run_one, config, row))
                if once or (only and not any(t in only for t in store.pending(db))):
                    return
                if stop:
                    stop.wait(4)
                else:
                    time.sleep(4)
    finally:
        db.close()
