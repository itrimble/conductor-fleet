"""Archive only native outputs that still match the original worker hashes."""
from contextlib import closing
from pathlib import Path
import shutil
import tempfile
import time

from . import reclaim, retention, storage, store
from .settings import home, put_json


def candidate(config, db, identity, cutoff, blocked, roots):
    row = store.task(db, identity)
    receipt = store.get_receipt(db, identity)
    if (row["state"] != "succeeded" or row["updated"] > cutoff or not receipt or
            receipt["task"] != identity or not receipt["verified"] or receipt["exit"] != 0
            or receipt["check"] != "passed" or not receipt["outputs"] or row["name"].casefold() in blocked
            or identity in blocked or row["ticket"] != receipt["ticket"] or row["source"] != receipt["source"]
            or retention.index_path(identity).exists()):
        raise ValueError("Not eligible for archiving")
    base = Path(row["spec"]["snapshot"]).parent.parent
    if base not in roots or not retention.ID.fullmatch(identity):
        raise ValueError("Unknown copy")
    folder = storage.checked_path(base, "results/" + identity)
    files = {f["name"]: f for f in receipt["outputs"]}
    if set(files) != set(row["spec"]["outputs"]):
        raise ValueError("Output identity mismatch")
    meta = retention.tree(folder, list(files), cutoff, row["updated"])
    return folder, {"id": identity, "artifacts": [
        {"path": key, "sha256": entry["digest"]} for key, entry in files.items()]}, meta


def old_outputs(config, refresh, apply=False, target_free=0):
    from .spaceview import workspace_roots
    roots = workspace_roots(config)
    policy = config.get("housekeeping", {})
    cutoff = time.time() - max(7, int(policy.get("archiveAfterDays", 7))) * retention.DAY
    result = {"moved": [], "eligible": 0, "planned": 0, "skipped": 0}
    if apply and not policy.get("automatic"):
        raise ValueError("Storage policy disabled")
    with closing(store.connect()) as db, retention.locked(home()/"prepare.lock", create=True):
        choices = []
        for (identity,) in db.execute("SELECT id FROM task WHERE updated<=? AND state='succeeded' ORDER BY updated", (cutoff,)):
            try:
                blocked = retention.protected(config, refresh())
                folder, receipt, meta = candidate(config, db, identity, cutoff, blocked, roots)
                usage = shutil.disk_usage(folder)
                floor = storage.reserve(usage.total)
                if folder.stat().st_dev == home().stat().st_dev:
                    floor = max(floor, target_free)
                if usage.free >= floor:
                    continue
                measured = reclaim.declared(folder, meta)
                if reclaim.include(result, measured) and apply:
                    choices.append((reclaim.priority(measured), identity, floor))
            except (OSError, KeyError, ValueError):
                result["skipped"] += 1
        for _, identity, floor in sorted(choices, reverse=True):
            blocked = retention.protected(config, refresh())
            folder, receipt, meta = candidate(config, db, identity, cutoff, blocked, roots)
            usage = shutil.disk_usage(folder)
            measured = reclaim.declared(folder, meta)
            size = measured["bytes"]
            if (usage.free >= floor or measured["lowReturn"] or retention.visible_use(folder)
                    or not retention.metadata_safe(folder)):
                continue
            try:
                stage = retention.external(config, size)
            except ValueError:
                if usage.free < 2*size + 5*1024**3:
                    continue
                stage = folder.parent
            with tempfile.TemporaryDirectory(dir=stage) as tmp:
                package = Path(tmp)/"outputs.zip"
                manifest = retention.build_package(folder, receipt, meta, package)
                saved = storage.archive(config, policy["archive"], package)
                _, blob = storage.locate(config, saved["volume"], saved["digest"])
                storage.verify_blob(blob, saved["digest"], saved["size"])
                retention.inspect_package(blob, identity, original=folder, expected=manifest)
                blocked = retention.protected(config, refresh())
                if (candidate(config, db, identity, cutoff, blocked, roots) != (folder, receipt, meta)
                        or retention.visible_use(folder) or not retention.metadata_safe(folder)
                        or reclaim.declared(folder, meta)["lowReturn"] or shutil.disk_usage(folder).free >= floor):
                    raise ValueError("Output changed during storage preparation")
                store.archive_receipt(db, saved)
                record = {**saved, "id": identity, "outputs": len(meta[0]), "bytes": size, "state": "copied",
                          "before": usage.free, "estimatedFreeBytes": measured["estimatedFreeBytes"]}
                target = retention.index_path(identity)
                put_json(target, record)
                if retention.read(target) != record:
                    raise ValueError("Restore metadata unavailable")
                for name, info in meta[0].items():
                    expected = manifest["files"][name]
                    file = storage.checked_path(folder, name)
                    if file.stat().st_ino != info[0] or file.stat().st_nlink != 1:
                        raise ValueError("Output changed")
                    storage.verify_blob(file, expected["digest"], info[1])
                    file.unlink()
                for name in reversed(meta[1]):
                    storage.checked_path(folder, name).rmdir()
                folder.rmdir()
                put_json(target, {**record, "state": "archived", "after": shutil.disk_usage(folder.parent).free})
                result["moved"].append(identity)
            if len(result["moved"]) >= 4:
                break
    return result
