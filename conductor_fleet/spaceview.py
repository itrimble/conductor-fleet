"""Keep the storage budget visible. A missing reading never authorizes work."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from . import connections, offload, projects, reclaim, retention, storage, store
from .settings import home, load, paths, private, put_json

ERRORS = (OSError, TypeError, ValueError, RuntimeError, KeyError, sqlite3.Error, subprocess.SubprocessError)


def decisions(config, value, samples=()):
    system = next((r for r in value["volumes"]
                   if r["role"] == "system" and r["host"] == config["name"] and r.get("online")), None)
    if not system:
        return {}
    host = next((h for h in value["hosts"] if h["name"] == config["name"]), {})
    slots = host.get("slots", 1) + host.get("usedSlots", 0)
    return retention.forecast(system, value["tasks"], config["name"], samples, slots)


def records():
    result = []
    for group in ("moves", "restore"):
        for path in (home()/group).glob("*.json"):
            try:
                item = retention.read(path)
                result.append({"kind": "external" if group == "moves" else "archive",
                               "id": path.stem, "bytes": item["bytes"], "state": item["state"],
                               "estimated": item.get("estimatedFreeBytes"),
                               "freeDelta": (item["after"] - item["before"]
                                             if "after" in item and "before" in item else None),
                               "at": item.get("verifiedAt") or item.get("verified")})
            except ERRORS:
                continue
    return sorted(result, key=lambda r: r["at"] or 0, reverse=True)


def summary(config, value, previous, detail):
    policy = config.get("housekeeping", {})
    estimate = decisions(config, value, previous.get("samples", []))
    estimate.pop("samples", None)
    return {"forecast": estimate, "automatic": bool(policy.get("automatic")),
            "canRelocate": sys.platform == "darwin" and bool(policy.get("folders")),
            "managed": len(policy.get("folders", [])), "relocate": bool(policy.get("relocate")),
            "archive": bool(policy.get("archive")), "archives": any(
                item["role"] == "archive" for item in config.get("volumes", [])),
            "age": max(7, policy.get("archiveAfterDays", 7)), "clean": bool(policy.get("cleanScratch")),
            **detail}


def policy(config, edits):
    """Only booleans can cross the UI boundary. Files and volumes are enrolled separately."""
    if not edits or any(k not in ("automatic", "archive", "relocate", "cleanScratch") or type(v) is not bool
                        for k, v in edits.items()):
        raise ValueError("Invalid storage preference")
    with retention.locked(private(home()) / "settings.lock", create=True):
        old = load()
        if old != config:
            raise ValueError("Settings changed. Reopen the application.")
        profile = dict(old.get("housekeeping", {}))
        if edits.get("relocate") and (not profile.get("folders") or sys.platform != "darwin"):
            raise ValueError("Register individual build folders first")
        volumes = [v["name"] for v in config.get("volumes", []) if v["role"] == "archive"]
        if edits.get("archive") and not volumes:
            raise ValueError("No archive volume selected")
        for k, enabled in edits.items():
            if k == "archive":
                if enabled:
                    profile[k] = profile.get(k) or volumes[0]
                else:
                    profile.pop(k, None)
            else:
                profile[k] = enabled
        if (home()/"settings.json").exists():
            put_json(home()/"backups"/f"settings-{time.time_ns()}.json", old)
        put_json(home()/"settings.json", {**old, "housekeeping": profile})
        config["housekeeping"] = profile
    return {"saved": True}


def workspace_roots(config):
    roots = [home() / "work"]
    if home().stat().st_dev != Path.home().stat().st_dev:
        roots.append(Path.home() / ".conductor/work")
    for item in config.get("volumes", []):
        if item["role"] == "scratch" and storage.observe(item).get("online"):
            roots.append(Path(item["path"]).expanduser() / ("Conductor-" + config["name"]))
    return [base for base in roots if base.is_dir() and base.resolve() == base]


def prune_inputs(config, view, apply=False, limit=6, target=0, refresh=None):
    """Bounded sweep of old, disposable, content-addressed native inputs."""
    blocked = retention.protected(config, view)
    roots = workspace_roots(config)
    cutoff = time.time() - 7 * retention.DAY
    result = []
    with closing(store.connect()) as db:
        groups = {}
        for (identity,) in db.execute("SELECT id FROM task"):
            row = store.task(db, identity)
            path = Path(row["spec"]["snapshot"])
            groups.setdefault(path, []).append(row)
        for path, group in groups.items():
            if (not path.is_dir() or path.is_symlink() or not retention.DIGEST.fullmatch(path.name)
                    or path.parent.name != "inputs" or path.parent.parent not in roots or path.resolve() != path
                    or path.stat().st_mtime > cutoff or len(result) >= limit):
                continue
            if any(r["state"] not in store.FINAL or r["updated"] >= cutoff or r["source"] != path.name
                   or r["name"].casefold() in blocked or r["id"] in blocked for r in group):
                continue
            files = group[0]["spec"]["files"]
            if not files or projects.fingerprint(files) != path.name:
                continue
            actual = [p for p in path.rglob("*") if p.is_symlink() or not p.is_dir()]
            if len(actual) != len(files) or any(p.is_symlink() or not p.is_file() for p in actual):
                continue
            for item in files:
                storage.verify_blob(storage.checked_path(path, item["name"]), item["digest"], item["size"])
            size = sum(item["size"] for item in files)
            measured = reclaim.folder(path)
            if measured["lowReturn"]:
                continue
            if apply:
                if not config.get("housekeeping", {}).get("cleanScratch") or retention.visible_use(path):
                    continue
                usage = shutil.disk_usage(path)
                floor = storage.reserve(usage.total)
                if path.stat().st_dev == home().stat().st_dev:
                    floor = max(floor, target)
                if usage.free >= floor:
                    continue
                with retention.locked(home()/"inputs.lock", create=True):
                    if db.execute("SELECT 1 FROM task WHERE source=? AND updated>=?", (path.name, cutoff)).fetchone():
                        continue
                    for file in files:
                        storage.verify_blob(storage.checked_path(path, file["name"]), file["digest"], file["size"])
                    current = retention.protected(config, refresh()) if refresh else None
                    if (current is None or any(r["name"].casefold() in current or r["id"] in current for r in group)
                            or shutil.disk_usage(path).free >= floor or retention.visible_use(path)):
                        continue
                    for file in files:
                        storage.checked_path(path, file["name"]).unlink()
                    for folder in sorted(path.rglob("*"), key=lambda p: -len(p.parts)):
                        if folder.is_dir() and not folder.is_symlink():
                            folder.rmdir()
                    path.rmdir()
            result.append({"bytes": size, "removed": apply, "estimatedFreeBytes": measured["estimatedFreeBytes"]})
    return result


def folder_guard(config, view, folder):
    blocked = retention.protected(config, view)
    if any(p.name.casefold() in blocked for p in (folder, *folder.parents)):
        raise ValueError("A related project is active or needs sync attention")
    if any(folder == p or p.is_relative_to(folder) for p in paths(config)):
        raise ValueError("Project roots cannot be moved")
    sync = connections.sessions()
    if sync.get("reason") == "Cannot read Mutagen" or list(connections.matching(folder, sync)):
        raise ValueError("External links cannot intersect sync sessions")
    for p in folder.parents:
        if (p/".git").exists():
            for cmd in (["check-ignore", "--quiet", "--", str(folder)], ["ls-files", "-z", "--", str(folder)]):
                data = subprocess.run(["git", "-C", str(p), "-c", "core.fsmonitor=false", *cmd],
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
                if data.returncode != 0 or data.stdout:
                    raise ValueError("Protected by version control")
            break


def sweep(config, refresh, apply=False, previous=None):
    from . import vault

    def confirm():
        current = refresh()
        if apply and load().get("housekeeping", {}) != settings:
            raise ValueError("Storage preferences changed")
        return current

    view = refresh()
    plan = decisions(config, view, (previous or {}).get("samples", []))
    settings = config.get("housekeeping", {})
    result = {"forecast": plan, "preview": not apply, "inputs": [], "folders": [], "outputs": {}}
    if not plan or not plan["gap"]:
        return result
    retention.protected(config, view)
    if apply and not settings.get("automatic"):
        raise ValueError("Enable automatic storage relief before applying")
    if settings.get("cleanScratch") and config.get("backend", "native") == "native":
        result["inputs"] = prune_inputs(config, view, apply=apply, target=plan["target"], refresh=confirm)
    if settings.get("archive"):
        if config.get("backend") == "buildctl":
            result["outputs"] = retention.prepare(config, view, apply, confirm, projection=plan)
        else:
            result["outputs"] = vault.old_outputs(config, confirm, apply=apply, target_free=plan["target"])
    if settings.get("relocate") and sys.platform == "darwin":
        candidates = []
        for entry in settings.get("folders", []):
            src = Path(entry["path"]).expanduser()
            if src.is_symlink() or not src.is_dir():
                continue
            try:
                folder_guard(config, view, src)
                estimate = reclaim.folder(src)
            except ERRORS:
                result["protected"] = result.get("protected", 0) + 1
                continue
            if estimate["lowReturn"]:
                result["lowReturn"] = result.get("lowReturn", 0) + 1
                continue
            candidates.append((entry, estimate))
        for entry, estimate in sorted(candidates, key=lambda item: reclaim.priority(item[1]), reverse=True):
            src = Path(entry["path"]).expanduser()
            if not apply:
                result["folders"].append({"path": str(src), **estimate})
                continue
            if shutil.disk_usage(src).free >= plan["target"]:
                break

            def guard(path):
                if load().get("housekeeping") != settings or shutil.disk_usage(path).free >= plan["target"]:
                    raise ValueError("Storage policy or demand changed")
                folder_guard(config, refresh(), path)
            try:
                record = offload.relocate(config, entry, guard, force=True)
            except ERRORS:
                result["protected"] = result.get("protected", 0) + 1
                continue
            result["folders"].append({"key": record["key"], "bytes": record["bytes"],
                                      "estimatedFreeBytes": estimate["estimatedFreeBytes"]})
            break
    return result


class Watch:
    """Runs only while the desktop is open. No scheduler, daemon or startup registration."""
    def __init__(self, config, monitor, read_only=False):
        self.config = config
        self.monitor = monitor
        self.read_only = read_only
        self.previous = {}
        self.low_return = 0
        self.detail = {"moves": [], "status": "Checking"}
        self.wake = threading.Event()

    def view(self, data):
        return summary(self.config, data, self.previous, {**self.detail, "lowReturn": self.low_return})

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=False)
        self.thread.start()

    def close(self):
        self.wake.set()
        self.thread.join()

    def _run(self):
        last = 0
        while not self.monitor.stopped.is_set():
            try:
                current = self.monitor.read()
                if not current.get("inventoryAt") or not current.get("connected"):
                    self.monitor.stopped.wait(3)
                    continue
                plan = decisions(self.config, current, self.previous.get("samples", []))
                self.previous = plan
                options = self.config.get("housekeeping", {})
                label = "Preview" if self.read_only or not options.get("automatic") else "Monitoring"
                self.detail = {"moves": records(), "status": label}
                if (plan.get("gap") and time.time()-last > 900 and label == "Monitoring"):
                    last = time.time()
                    self.detail = {**self.detail, "status": "Preparing space"}

                    def fresh(options=options):
                        if self.monitor.stopped.is_set() or load().get("housekeeping") != options:
                            raise ValueError("Options changed")
                        return self.monitor.read()
                    outcome = sweep(self.config, fresh, apply=True, previous=plan)
                    self.detail = {"moves": records(), "status": label}
                    self.low_return = outcome.get("lowReturn", 0) + outcome["outputs"].get("lowReturn", 0)
                    if outcome["outputs"].get("holdUntil") or outcome["outputs"].get("hold"):
                        self.detail["status"] = "Waiting for space to settle"
            except ERRORS:
                self.detail = {**self.detail, "status": "Review storage and sync"}
            if self.wake.wait(60):
                self.wake.clear()
                last = 0
