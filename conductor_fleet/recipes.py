"""Local approvals for named development commands. Projects cannot register themselves."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from . import broker, coordinator, projects, retention, store, wire
from .settings import home, paths, private, put_json


def digest(item):
    return hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()[:24]


def binding(config, root):
    root = Path(root)
    if root.resolve(strict=True) != root or root.parent not in [p.resolve() for p in paths(config)]:
        raise ValueError("Choose one enrolled project")
    if not root.is_dir() or root.name.startswith("."):
        raise ValueError("Expected an enrolled project folder")
    metadata = root.stat()
    return {"root":str(root), "device":metadata.st_dev, "directory":metadata.st_ino,
            "backend":config.get("backend","native"), "adapter":config.get("buildctl"),
            "name":config["name"], "peers":config.get("peers",[])}


def summary(item):
    spec = item["spec"]
    return {"id":digest(item), "title":spec["step"], "program":Path(spec["argv"][0]).name[:80],
            "project":projects.identity(item["binding"]["root"]), "os":spec["os"],
            "memory":spec["memory"], "disk":spec["disk"], "outputs":len(spec["outputs"]),
            "requires":spec["requires"]}


def save(config, path, title, spec):
    if not isinstance(title,str) or not title.strip():
        raise ValueError("Name this saved task")
    spec = {**spec, "step":title.strip()}
    wire.validate_spec(spec)
    if spec.get("after") or spec.get("writer") or spec.get("pin"):
        raise ValueError("Save one portable task with automatic placement")
    if any(re.search(r"(?:--?(?:api[-_]?key|password|secret|token)|(?:TOKEN|SECRET|PASSWORD)=|"
                     r"^gh[pousr]_|^sk-[a-zA-Z0-9]{16,})", arg, re.I) for arg in spec["argv"]):
        raise ValueError("Keep credentials out of saved commands")
    item = {"schema":1, "binding":binding(config,path), "spec":spec}
    put_json(private(home()/"tasks")/(digest(item)+".json"),item)
    return {"saved":True, "task":summary(item)}


def load_task(config, key):
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{24}", key):
        raise ValueError("Unknown saved task")
    path = home()/"tasks"/(key+".json")
    if not path.is_file() or path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Unknown saved task")
    info = path.stat()
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise ValueError("Untrusted saved task")
    item = retention.read(path)
    if item["schema"] != 1 or digest(item) != key:
        raise ValueError("The saved task has changed")
    wire.validate_spec(item["spec"])
    if binding(config, item["binding"]["root"]) != item["binding"]:
        raise ValueError("Project or fleet changed. Approve this task again.")
    return item


def listing(config):
    result = []
    for path in (home()/"tasks").glob("*.json"):
        try:
            result.append(summary(load_task(config,path.stem)))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return sorted(result,key=lambda v:(v["project"],v["title"]))


def enqueue(config, data):
    """Only a task ID and project ID can select an existing command."""
    if (not isinstance(data,dict) or set(data) != {"project","id","request"}
            or not isinstance(data.get("request"),str) or not re.fullmatch("[a-f0-9]{16}",data["request"])):
        raise ValueError("Invalid saved task request")
    item = load_task(config,data["id"])
    if summary(item)["project"] != data["project"]:
        raise ValueError("Different project")
    spec, root = item["spec"], Path(item["binding"]["root"])
    requ = data["request"]
    ledger = private(home()/"submissions")/(requ+".json")
    with retention.locked(ledger.with_suffix(".lock"),create=True):
        if ledger.exists():
            last = retention.read(ledger)
            if last.get("task") != data["id"]:
                raise ValueError("Request ID already taken")
            return last["result"]
        if config.get("backend") == "buildctl":
            # Persist before calling an external supervisor. An ambiguous handoff
            # must be reconciled with its receipt, never automatically retried.
            put_json(ledger, {"at":time.time(), "task":data["id"],
                              "result":{"id":requ,"state":"check receipt"}})
            result = broker.invoke(config, root, spec, "conductor", requ)
        else:
            with closing(store.connect()) as db:
                key = coordinator.submit(db, config, root, spec)
                result = {"id":key, "state":store.task(db,key)["state"]}
        put_json(ledger, {"at":time.time(), "task":data["id"], "result":result})
        return result
