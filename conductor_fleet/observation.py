"""The same limited view is used by the local app, CLI and editor protocol."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import subprocess
import threading
import time

from . import broker, connections, coordinator, planning, probes, store
from .settings import load

OPEN = ("queued", "reserved", "staging", "running", "collecting", "uncertain", "lost", "cancelling")
MAX_AGE = 90
SAFE_PRESSURE = {"RAM reserve", "memory pressure", "disk reserve", "working drive reserve",
                 "thermal pressure", "CPU pressure", "CPU busy", "active swapping", "storage integrity review",
                 "direct build", "reserved locally", "broker disconnected", "no memory reading",
                 "runaway process"}


def peer_inventory(alias, config, tails):
    # Inventory uses an installed, read-only one-shot command. No login shell
    # parameters or repository paths are supplied by an editor or model.
    routing = connections.route(alias, tails)
    result = {"name": alias, "route": routing, "online": False}
    if routing["kind"] == "unreachable":
        return result
    tool = config.get("inventoryCommand", "conductor")
    if tool not in ("conductor", "~/.local/bin/conductor", "~/.local/bin/conductor-observe"):
        raise ValueError("Unsupported inventory command")
    try:
        proc = subprocess.run([*connections.ssh(alias, config), tool, "inventory"],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True)
        if len(proc.stdout) > 4_000_000:
            raise ValueError("Oversized inventory")
        data = json.loads(proc.stdout)
        if data["name"] != alias or abs(time.time() - data["at"]) > MAX_AGE:
            raise ValueError("Inventory identity or clock mismatch")
        return {**data, **result, "online": True}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return result


def inventory(config):
    peers = config.get("inventoryPeers", config.get("peers", []))
    tails = connections.tailnet() if peers else {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        local = pool.submit(probes.inventory, config)
        work = [pool.submit(peer_inventory, peer, config, tails) for peer in peers]
        mine = {**local.result(), "online": True}
        return [mine] + [p.result() for p in work]


def other_end(root, config, inventories):
    """Use installation-specific project names only for the matching SSH peer."""
    for origin in inventories:
        if origin["name"] == config["name"]:
            continue
        for s in origin.get("sync", {}).get("items", []):
            if s.get("peer") != config["name"] or root.name not in s["projects"]:
                continue
            if s["state"] != "current":
                return f"Sync {s['name']} • {s['state']}"
            if s["mode"].startswith("one-way"):
                return "Read-only replica. Submit from the source machine."
    return ""


def sync_snapshot(config):
    """Read the controllers once per admission pass, even for a long queue."""
    controllers = config.get("syncControllers", [])
    data = []
    if controllers:
        with ThreadPoolExecutor(max_workers=4) as pool:
            tails = connections.tailnet()
            data = list(pool.map(lambda a: peer_inventory(a, config, tails), controllers))
    return connections.sessions(), data


def guard_all(config, root, snapshot=None):
    local, data = snapshot if snapshot is not None else sync_snapshot(config)
    reason = connections.guard(root, local, config)
    if reason:
        return reason
    for row in data:
        if not row.get("online") or not row.get("sync", {}).get("available"):
            scope = config.get("controllerProjects", {}).get(row["name"])
            if scope is None or root.name in scope:
                return "Sync controller unavailable"
    return other_end(root, config, data)


def details(db):
    active = []
    rows = db.execute("""SELECT t.*,p.name FROM task t JOIN project p ON p.id=t.project
        WHERE t.state IN ('queued','reserved','running','uncertain') OR t.id IN
        (SELECT id FROM task ORDER BY created DESC LIMIT 75) ORDER BY t.created DESC""")
    for row in rows:
        spec = json.loads(row["spec"])
        receipt = store.get_receipt(db, row["id"])
        decision = db.execute("""SELECT alternatives, explanation, at FROM decision
                              WHERE task=? ORDER BY seq DESC LIMIT 1""", (row["id"],)).fetchone()
        launched = db.execute("SELECT started FROM run WHERE task=?", (row["id"],)).fetchone()
        active.append({"id": row["id"], "project": row["name"], "step": row["step"],
                       "editor": spec.get("editor", "CLI"), "host": row["host"], "pin": spec.get("pin"),
                       "state": row["state"], "created": row["created"], "updated": row["updated"],
                       "started": launched[0] if launched else None, "phase": row["state"].capitalize(),
                       "reason": row["reason"], "memory": spec["memory"], "disk": spec["disk"],
                       "sourceBytes": spec.get("source_bytes", 0),
                       "explanation": decision["explanation"] if decision else "",
                       "decidedAt": decision["at"] if decision else None,
                       "alternatives": json.loads(decision["alternatives"]) if decision else [],
                       "receipt": {**{k: receipt[k] for k in ("check", "elapsed", "exit", "verified")},
                                   "outputs": len(receipt["outputs"])} if receipt else None})
    return active


def primary(config, drives=None):
    if config.get("backend") == "buildctl":
        return broker.project_status(config, broker.status(config))
    db = store.connect()
    try:
        tasks = details(db)
        hosts = coordinator.hosts(config, drives=drives)
        for h in hosts:
            used = sum(t["host"] == h["name"] and t["state"] in store.RUNNING for t in tasks)
            h.update(slots=max(0, h.get("slots", 0) - used), usedSlots=used)
        return {"at": time.time(), "backend": "Conductor", "tasks": tasks, "hosts": hosts, "connected": True}
    finally:
        db.close()


def catalog(config):
    try:
        return planning.models(config)
    except (OSError, ValueError, KeyError, TypeError):
        return []


def overview(config, current, observations, models):
    view = copy.deepcopy(current)
    devices = {h["name"]: h for h in view["hosts"]}
    names = {}
    volumes, sync, failures, controllers = [], [], [], []
    for row in observations:
        alias = row["name"]
        h = devices.get(alias)
        if not row.get("online"):
            failures.append(alias)
            continue
        if h:
            h.update(projects=len(row["projects"]), editors=sorted(set(h.get("editors", [])) | set(row["editors"])))
            if alias == config["name"]:
                h["route"] = {"kind": "local"}
            if row.get("route"):
                h["route"] = row["route"]
            if row.get("integrity") and "storage integrity review" not in h.get("pressure", []):
                h.setdefault("pressure", []).append("storage integrity review")
        for item in row["projects"]:
            entry = names.setdefault(item["name"], {"kind": item["kind"], "hosts": [], "local": False,
                                                   "name": item["name"], "id": None,
                                                   "tools": list(item.get("tools") or []),
                                                   "os": item.get("os") or "any",
                                                   "capabilities": list(item.get("capabilities") or [])})
            entry["hosts"].append(alias)
            if alias == config["name"]:
                entry.update(local=True, id=item["id"], kind=item["kind"],
                             tools=list(item.get("tools") or []), os=item.get("os") or "any",
                             capabilities=list(item.get("capabilities") or []))
        if row.get("sync", {}).get("available"):
            controllers.append(alias)
        for item in row.get("sync", {}).get("items", []):
            sync.append({**item, "owner": alias})
        for item in row["volumes"]:
            volumes.append({k: v for k, v in item.items() if k != "device"} | {"host": alias})
    for h in devices.values():
        h["stale"] = bool(h.get("online") and time.time() - h["at"] > 45)
        h.setdefault("label", config.get("machines", {}).get(h["name"], {}).get("label", h["name"]))
        h["jobs"] = sum(t["host"] == h["name"] and t["state"] in broker.ACTIVE for t in view["tasks"])
        h["models"] = [m["id"] for m in models if h["name"] in m["hosts"]]
    db = store.connect()
    try:
        archives = [dict(r) for r in db.execute(
            "SELECT volume,size,verified FROM archive ORDER BY verified DESC LIMIT 25")]
    finally:
        db.close()
    from .editor import active
    signals = active(config, observations, view.pop("pulses", ()))
    for h in devices.values():
        h["editors"] = sorted(set(h.get("editors", [])) | {x["editor"] for x in signals if x["host"] == h["name"]})
    view.update(projects=list(names.values()), volumes=volumes, sync=sync, local=config["name"], editors=signals,
                controllers=controllers, unavailable=failures, models=models, archives=archives,
                inventoryAt=observations[0].get("at") if observations else None,
                tasks=sorted(view["tasks"], key=lambda t: (t["state"] not in OPEN, -t["created"])))
    return view


def snapshot(config=None):
    config = config or load()
    with ThreadPoolExecutor(max_workers=3) as pool:
        hosts = pool.submit(primary, config)
        observations = pool.submit(inventory, config)
        models = pool.submit(catalog, config)
        return overview(config, hosts.result(), observations.result(), models.result())


class Monitor:
    """Independent sampling. A slow file share never prevents a queue refresh."""
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.ready = threading.Event()
        self.value = {"primary": {"hosts": [], "tasks": [], "connected": False, "at": 0, "backend": "Connecting"},
                      "inventory": [], "catalog": []}
        self.threads = []

    def start(self):
        for fetch, interval in ((primary, 5), (inventory, 28), (catalog, 20)):
            thread = threading.Thread(target=self._loop, args=(fetch, interval), daemon=True)
            thread.start()
            self.threads.append(thread)

    def _loop(self, fetch, interval):
        while not self.stopped.is_set():
            try:
                result = fetch(self.config)
                with self.lock:
                    self.value[fetch.__name__] = result
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RuntimeError):
                with self.lock:
                    if fetch == primary:
                        self.value["primary"]["connected"] = False
                    elif fetch == catalog:
                        self.value["catalog"] = []
            if fetch == primary:
                self.ready.set()
            self.stopped.wait(interval)

    def read(self):
        with self.lock:
            return overview(self.config, self.value["primary"], self.value["inventory"], self.value["catalog"])

    def close(self):
        self.stopped.set()
