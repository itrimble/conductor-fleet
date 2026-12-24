"""Capacity planning and reversible, opt-in storage relief.

Only a terminal request and its matching local receipt can identify a legacy
output directory. No directory selected by a dashboard, model or project enters
the eviction path. Metadata and receipts survive removal of an archived copy.
"""
from contextlib import contextmanager, closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from statistics import median
import subprocess
import sys
import tempfile
import time
import zipfile

from . import reclaim, storage, store
from .settings import GIB, home, private, put_json

DAY = 86400
ID = re.compile(r"[0-9a-f]{16}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def forecast(volume, tasks, local, samples=(), slots=1, now=None):
    """Separate actual growth, committed space and an estimate of the next job."""
    now = now or time.time()
    done, waiting, live = [], [], []
    for t in tasks:
        source = int(t.get("sourceBytes") or 0)
        amount = max(0, int(t.get("disk") or 0)) + 2 * source
        status = t["state"]
        if status == "queued" and (not t.get("pin") or t["pin"] == local):
            allowed = {a["host"] for a in t.get("alternatives", [])}
            if not allowed or local in allowed:
                waiting.append(amount)
        elif t.get("host") == local:
            if status == "succeeded" and now - t["updated"] < 7 * DAY:
                done.append(amount)
            elif status in ("running", "reserved", "staging", "collecting", "cancelling", "lost", "uncertain"):
                live.append(amount)
    possible = max(0, slots - len(live))
    recent = sorted(done)[math.ceil(.9 * len(done)) - 1] if len(done) >= 5 else 0
    queued = sum(sorted(waiting, reverse=True)[:possible])
    if not possible:
        recent = 0
    points = [(t, n) for t, n in samples if now - 3600 <= t <= now]
    if not points or now - points[-1][0] >= 60:
        points.append((now, volume["free"]))
    slopes = [(a-b)/(y-x) for (x, a), (y, b) in zip(points, points[1:], strict=False) if y-x >= 30]
    growth = int(min(5 * GIB, max(0, median(slopes)) * 900)) if len(slopes) >= 3 else 0
    need = sum(live) + max(growth, recent, queued)
    target = volume["reserve"] + min(need, 24 * GIB, volume["total"] // 10)
    return {"at": now, "reserve": volume["reserve"], "target": target, "free": volume["free"],
            "gap": max(0, target-volume["free"]), "committed": sum(live), "waiting": queued,
            "growth": growth, "typicalHigh": recent, "count": len(done), "samples": points[-60:]}


@contextmanager
def locked(path, create=False):
    if os.name == "nt":
        import msvcrt
    else:
        import fcntl
    if path.is_symlink() or (not create and not path.is_file()):
        raise ValueError("Missing or unsafe job lock")
    fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | (os.O_CREAT if create else 0), 0o600)
    with os.fdopen(fd, "r+b") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
            raise ValueError("Untrusted lock")
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield handle


def read(path, limit=4_000_000):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("Missing or oversized metadata")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("Invalid metadata")
    return data


def visible_use(root):
    """If an open file or folder cannot be ruled out, leave the copy in place."""
    tool = "/usr/sbin/lsof" if sys.platform == "darwin" else shutil.which("lsof")
    if not tool:
        return True
    result = subprocess.run([tool, "-nP", "-Fp", "+D", str(root)], capture_output=True,
                            stdin=subprocess.DEVNULL, timeout=25)
    return result.returncode != 1 or bool(result.stdout.strip() or result.stderr.strip())


def tree(folder, declarations, cutoff, finish):
    if not folder.is_dir() or folder.is_symlink() or folder.resolve() != folder:
        raise ValueError("Invalid result folder")
    declared = [storage.checked_path(folder, name.rstrip("/")) for name in declarations]
    if not declared or not all(x.exists() for x in declared):
        raise ValueError("Incomplete outputs")
    files = {}
    dirs = []
    seen = set()
    def raised(error):
        raise error
    for parent, subdirs, leaves in os.walk(folder, onerror=raised):
        for name in sorted(subdirs + leaves):
            path = Path(parent) / name
            relative = path.relative_to(folder).as_posix()
            storage.checked_path(folder, relative)
            info = path.lstat()
            if (info.st_dev != folder.stat().st_dev or relative.casefold() in seen or
                    info.st_ctime > cutoff or info.st_mtime > min(cutoff, finish+120)):
                raise ValueError("Output changed or still in use")
            seen.add(relative.casefold())
            if stat.S_ISDIR(info.st_mode) and any(path.is_relative_to(p) or p.is_relative_to(path) for p in declared):
                dirs.append(relative)
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    not any(path.is_relative_to(p) for p in declared) or info.st_mode & 0o7000):
                raise ValueError("Unexpected output")
            files[relative] = [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode & 0o777]
    if not files:
        raise ValueError("Empty output")
    return files, sorted(dirs)


def eligible(config, identity, cutoff, blocked):
    if not ID.fullmatch(identity):
        raise ValueError("Invalid ID")
    results = Path(config["results"]).expanduser()
    if (not results.is_absolute() or results.resolve() != results or results.name != "results-local"
            or results.parent.name != "BuildOrchestration"):
        raise ValueError("Use the local broker results folder")
    folder = storage.checked_path(results, identity + "/source")
    request = storage.checked_path(results.parent, "requests/" + identity)
    status = read(request / "status.json")
    receipt = read(folder.parent / "receipt.json")
    if (status.get("state") != "terminal" or status["result"] != 0 or receipt["exit_code"] != 0
            or receipt["id"] != identity or receipt.get("launched") is not True
            or max(status["updated"], receipt["finished"]) > cutoff or receipt["started"] > receipt["finished"]):
        raise ValueError("Not a completed, successful, aged job")
    # Only compare the immutable execution fields. No request data is archived.
    spec = read(request / "request.json", 24_000_000)["spec"]
    if (spec["id"] != identity or not DIGEST.fullmatch(receipt["source_digest"])
            or spec["source_digest"] != receipt["source_digest"] or spec["argv"] != receipt["argv"]
            or not spec.get("outputs")):
        raise ValueError("Local receipt does not match the request")
    source = Path(spec["project"])
    if source.name.casefold() in blocked or identity in blocked:
        raise ValueError("Active work or sync guard")
    hosts = config.get("machines", {})
    host = next((a for a, h in hosts.items() if receipt["host"] in [a, *h.get("aliases", [])]), None)
    if not host or host in config.get("excludeArchivesFrom", []) or (spec.get("hosts") and host not in spec["hosts"]):
        raise ValueError("Unknown or protected worker")
    meta = tree(folder, spec["outputs"], cutoff, receipt["finished"])
    return folder, request, receipt, spec["outputs"], meta


def build_package(root, receipt, meta, package):
    files, folders = meta
    reports = {item["path"]: item["sha256"] for item in (receipt.get("artifacts") or [])}
    if reports and set(reports) != set(files):
        raise ValueError("Missing artifact evidence")
    inventory = {"version": 1, "id": receipt["id"], "directories": folders, "files": {}}
    with zipfile.ZipFile(package, "x", compression=zipfile.ZIP_STORED) as archive:
        for index, (name, info) in enumerate(sorted(files.items())):
            path = storage.checked_path(root, name)
            content = hashlib.sha256()
            member = f"files/{index}"
            with path.open("rb") as src, archive.open(member, "w", force_zip64=True) as dest:
                while chunk := src.read(1024 * 1024):
                    content.update(chunk)
                    dest.write(chunk)
            digest = content.hexdigest()
            if reports and reports[name] != digest:
                raise ValueError("Artifact hash mismatch")
            inventory["files"][name] = {"size": info[1], "digest": digest, "blob": member,
                                        "mtime": info[2], "mode": info[4]}
        # A fixed date keeps the package identical on a retry, so the archive stores it once.
        entry = zipfile.ZipInfo("manifest.json")
        entry.external_attr = 0o600 << 16
        archive.writestr(entry, store.encode(inventory))
    return inventory


def inspect_package(blob, identity, destination=None, original=None, expected=None):
    with zipfile.ZipFile(blob) as archive:
        record = archive.getinfo("manifest.json")
        if record.file_size > 32_000_000:
            raise ValueError("Oversized archive manifest")
        meta = json.loads(archive.read("manifest.json"))
        if (meta["version"] != 1 or meta["id"] != identity or (expected and meta != expected)
                or len(meta["files"]) != len(archive.infolist())-1):
            raise ValueError("Archive identity mismatch")
        if destination:
            for name in meta["directories"]:
                private(storage.checked_path(destination, name))
        for name, item in meta["files"].items():
            if (not re.fullmatch(r"files/[0-9]+", item["blob"]) or
                    archive.getinfo(item["blob"]).file_size != item["size"]):
                raise ValueError("Archive size mismatch")
            content = hashlib.sha256()
            path = storage.checked_path(destination, name) if destination else None
            with archive.open(item["blob"]) as stream:
                output = path.open("xb") if path else None
                try:
                    while chunk := stream.read(1024*1024):
                        content.update(chunk)
                        if output:
                            output.write(chunk)
                finally:
                    if output:
                        output.close()
            if content.hexdigest() != item["digest"]:
                raise ValueError("Read-back failed")
            if original:
                storage.verify_blob(storage.checked_path(original, name), item["digest"], item["size"])
            if path:
                storage.verify_blob(path, item["digest"], item["size"])
                path.chmod(item["mode"] & 0o777)
                os.utime(path, ns=(item["mtime"], item["mtime"]))
    return meta


def index_path(identity):
    if not ID.fullmatch(identity):
        raise ValueError("Expected a completed job identifier")
    return private(home() / "restore") / (identity + ".json")


def restore_job(config, identity, to):
    record = read(index_path(identity))
    if record["id"] != identity:
        raise ValueError("Not this job")
    _, blob = storage.locate(config, record["volume"], record["digest"])
    storage.verify_blob(blob, record["digest"], record["size"])
    to = to.absolute()
    if to.exists() or to.is_symlink() or not to.parent.is_dir() or to.parent.resolve() != to.parent:
        raise ValueError("Choose a new folder in an existing, local directory")
    total, free, _ = storage.disk_info(to.parent)
    if free - storage.reserve(total) < 2*record["size"]:
        raise ValueError("Choose a drive with enough spare capacity to restore")
    with tempfile.TemporaryDirectory(dir=to.parent) as tmp:
        restored = private(Path(tmp) / "outputs")
        data = inspect_package(blob, identity, destination=restored)
        if to.exists() or to.is_symlink():
            raise ValueError("Restore destination changed")
        restored.rename(to)
    return {"id": identity, "restored": len(data["files"]), "path": str(to)}


def protected(config, view):
    if not view.get("connected") or not -5 <= time.time()-view["at"] <= 90:
        raise ValueError("A current queue reading is required")
    if set(config.get("syncControllers", [])) - set(view["controllers"]) or view["unavailable"]:
        raise ValueError("Could not verify the project copies")
    if config.get("requireLocalSync") and config["name"] not in view["controllers"]:
        raise ValueError("Local sync evidence unavailable")
    if not -5 <= time.time() - (view.get("inventoryAt") or 0) <= 90:
        raise ValueError("Sync evidence is old")
    blocked = {p.casefold() for s in view["sync"] if s["state"] != "current" for p in s["projects"]}
    if blocked.intersection({"project", "projects", ""}):
        raise ValueError("A broad sync session has a conflict")
    for task in view["tasks"]:
        if task["state"] not in store.FINAL:
            blocked.update((task["id"], task["project"].casefold()))
    blocked.update(item["name"].casefold() for item in view.get("editors", []))
    return blocked


def metadata_safe(folder):
    if sys.platform == "darwin":
        result = subprocess.run(["/usr/bin/xattr", "-rs", str(folder)], capture_output=True, timeout=20)
        # System-assigned per-file provenance changes on a new file. Preserve any
        # package with extended data, quarantine flags or custom attributes in place.
        if result.returncode or result.stderr or any(
                line.rsplit(b": ", 1)[-1] != b"com.apple.provenance" for line in result.stdout.splitlines()):
            return False
    elif not hasattr(os, "listxattr"):
        return False
    else:
        if any(os.listxattr(path) for path in (folder, *folder.rglob("*"))):
            return False
    return True


def external(config, needed):
    readings = storage.volumes(config)
    root = next(v for v in readings if v["role"] == "system")
    for item, row in zip(storage.definitions(config), readings, strict=True):
        if (item["role"] == "scratch" and row.get("writable") and not row.get("duplicate")
                and row["device"] != root["device"] and row["available"] >= 2 * needed + 128 * 1024**2):
            destination = Path(item["path"]).expanduser()
            if destination.resolve() == destination and os.path.ismount(destination):
                return private(storage.checked_path(destination, "Conductor-" + config["name"] + "/staging"))
    raise ValueError("Connect a separate working drive to stage the archive")


def archive_job(config, identity, cutoff, initial, refresh, target_free=0):
    policy = config["housekeeping"]
    root, request, receipt, declarations, before = eligible(config, identity, cutoff, protected(config, initial))
    dest = index_path(identity)
    if dest.exists() or dest.is_symlink():
        raise ValueError("Already archived or needs review")
    measurement = reclaim.declared(root, before)
    if measurement["lowReturn"]:
        raise ValueError("Too little would be freed")
    size = measurement["bytes"]
    with locked(request / "service.lock"), tempfile.TemporaryDirectory(dir=external(config, size)) as tmp:
        if visible_use(root) or not metadata_safe(root):
            raise ValueError("Open files or special metadata")
        package = Path(tmp) / "outputs.zip"
        manifest = build_package(root, receipt, before, package)
        saved = storage.archive(config, policy["archive"], package)
        _, blob = storage.locate(config, saved["volume"], saved["digest"])
        storage.verify_blob(blob, saved["digest"], saved["size"])
        inspect_package(blob, identity, original=root, expected=manifest)
        current = refresh()
        final = eligible(config, identity, cutoff, protected(config, current))
        if final != (root, request, receipt, declarations, before) or visible_use(root) or not metadata_safe(root):
            raise ValueError("Evidence changed while archiving")
        if target_free and shutil.disk_usage(root).free >= target_free:
            raise ValueError("Free space target already reached")
        if reclaim.declared(root, before)["lowReturn"]:
            raise ValueError("The result no longer frees enough space")
        # Persist a local restore record before freeing any verified bytes.
        record = {**saved, "id": identity, "outputs": len(before[0]), "bytes": size, "state": "copied",
                  "estimatedFreeBytes": measurement["estimatedFreeBytes"], "approximate": measurement["approximate"],
                  "before": shutil.disk_usage(root).free}
        with closing(store.connect()) as db:
            store.archive_receipt(db, saved)
        put_json(dest, record)
        if read(dest) != record:
            raise ValueError("Missing restore record")
        tmp_root = root.parent / (".archiving-" + identity)
        if tmp_root.exists() or tmp_root.is_symlink():
            raise ValueError("Pending move needs review")
        root.rename(tmp_root)
        try:
            if tree(tmp_root, declarations, cutoff, receipt["finished"]) != before or visible_use(tmp_root):
                raise ValueError("Result changed on handoff")
            storage.verify_blob(blob, saved["digest"], saved["size"])
        except BaseException:
            if not root.exists() and not root.is_symlink():
                tmp_root.rename(root)
            raise
        for name, info in before[0].items():
            child = storage.checked_path(tmp_root, name)
            check = child.lstat()
            if ([check.st_ino, check.st_size, check.st_mtime_ns, check.st_ctime_ns] != info[:4]
                    or check.st_nlink != 1 or not stat.S_ISREG(check.st_mode)):
                raise ValueError("Storage changed. See the restore record.")
            child.unlink()
        for name in reversed(before[1]):
            storage.checked_path(tmp_root, name).rmdir()
        tmp_root.rmdir()
        record["state"] = "archived"
        record["after"] = shutil.disk_usage(root.parent).free
        put_json(dest, record)
    return record


def prepare(config, view, apply=False, refresh=None, limit=4, projection=None):
    policy = config.get("housekeeping", {})
    if config.get("backend") != "buildctl" or not config.get("results"):
        raise ValueError("No local broker result store is configured")
    if apply and (not policy.get("automatic") or not policy.get("archive") or not refresh):
        raise ValueError("Archive policy is not enabled")
    target = next(v for v in view["volumes"] if v["host"] == config["name"] and v["role"] == "system")
    if not target["online"] or not -5 <= time.time()-target["at"] <= 90:
        raise ValueError("A current system disk reading is required")
    projection = projection or forecast(target, view["tasks"], config["name"])
    result = {"preview": not apply, "before": target["free"], "target": projection["target"],
              "eligible": 0, "planned": 0, "moved": [], "skipped": 0}
    if not projection["gap"]:
        return result
    previous = home() / "last-prepare.json"
    if apply and previous.is_file() and read(previous).get("holdUntil", 0) > time.time():
        return {**result, "hold": "Waiting for free space to settle"}
    deny = protected(config, view)
    root = Path(config["results"]).expanduser()
    if not root.is_dir() or root.stat().st_dev != Path.home().stat().st_dev:
        raise ValueError("No matching local result store")
    cutoff = time.time() - max(7, int(policy.get("archiveAfterDays", 7))) * DAY
    entries = []
    for item in root.iterdir():
        if not ID.fullmatch(item.name) or item.is_symlink() or not (item / "source").is_dir():
            continue
        try:
            folder, _, _, _, meta = eligible(config, item.name, cutoff, deny)
            row = reclaim.declared(folder, meta)
            if reclaim.include(result, row):
                entries.append((reclaim.priority(row), item.name))
        except (OSError, ValueError, KeyError, TypeError):
            result["skipped"] += 1
    result.setdefault("estimatedFreeBytes", 0)
    if not apply:
        return result
    with locked(home() / "prepare.lock", create=True):
        free = shutil.disk_usage(root).free
        if free >= result["target"]:
            return result
        for (expected, _), name in sorted(entries, reverse=True):
            free = shutil.disk_usage(root).free
            if len(result["moved"]) >= min(128, limit) or free >= result["target"]:
                break
            try:
                record = archive_job(config, name, cutoff, refresh(), refresh, result["target"])
            except (OSError, KeyError, ValueError, TypeError, RuntimeError, zipfile.BadZipFile,
                    sqlite3.Error, subprocess.SubprocessError):
                result["skipped"] += 1
                continue
            result["moved"].append({"id": name, "bytes": record["bytes"]})
            current = shutil.disk_usage(root).free
            if expected >= reclaim.LARGE and current - free < expected*.1:
                result["holdUntil"] = time.time()+DAY
                break
        result["after"] = shutil.disk_usage(root).free
        put_json(home() / "last-prepare.json", result)
    return result
