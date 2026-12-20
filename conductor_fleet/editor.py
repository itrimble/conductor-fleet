"""A small, read-only MCP server and editor heartbeats. No daemon required."""
import json
import re
from pathlib import Path
import threading
import sys
import time

from . import __version__, observation, placement, projects
from .settings import check_name, home, paths, private, put_json

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TOOLS = {
    "fleet_status": ("Show available machines, capacity, sync status and queued work.", {}),
    "fleet_projects": ("Find projects and the machines that have a matching folder name.", {}),
    "fleet_explain": ("Explain a job's placement and receipt without returning its command or log.",
                      {"task": {"type": "string", "pattern": "^[a-f0-9]{16}$"}}),
    "fleet_preview": ("Preview eligible machines. Does not reserve or start work.",
                      {"os": {"type": "string", "enum": ["linux", "macos", "windows", "any"]},
                       "memoryMiB": {"type": "integer", "minimum": 1, "maximum": 1000000},
                       "diskMiB": {"type": "integer", "minimum": 1, "maximum": 10000000},
                       "tools": {"type": "array", "items": {"type": "string"}}}),
}


def heartbeat(config, label, path):
    """An editor explicitly joins a project. Old or closed windows age out."""
    p = projects.project(path, check_name(label))
    entry = {"id": p["id"], "editor": label, "at": time.time(), "name": p["name"]}
    put_json(private(home() / "editors") / f"{label}-{p['id']}.json", entry)
    return entry


def editors():
    now = time.time()
    result = []
    for path in (home() / "editors").glob("*.json"):
        try:
            data = json.loads(path.read_bytes())
            if 0 <= now - data["at"] < 90:
                result.append({k: data[k] for k in ("id", "name", "editor", "at")})
        except (ValueError, KeyError, TypeError, OSError):
            pass
    return result


def validate(args, fields):
    if not isinstance(args, dict) or args.keys() != fields.keys():
        raise ValueError("All listed arguments are required. No extra keys.")
    for name, field in fields.items():
        value = args[name]
        if field["type"] == "integer":
            if type(value) is not int or not field["minimum"] <= value <= field["maximum"]:
                raise ValueError("Invalid size")
        elif field["type"] == "string":
            if not isinstance(value, str) or ("enum" in field and value not in field["enum"]):
                raise ValueError("Invalid value")
            if "pattern" in field and not re.fullmatch(field["pattern"], value):
                raise ValueError("Invalid task")
        elif field["type"] == "array":
            if not isinstance(value, list) or len(value) > 32:
                raise ValueError("Invalid list")
            for tool in value:
                check_name(tool)


def invoke(name, args, view):
    if name not in TOOLS:
        raise ValueError("Unknown tool")
    validate(args, TOOLS[name][1])
    if name == "fleet_projects":
        return {"folders": view["projects"], "unavailable": view["unavailable"]}
    if name == "fleet_status":
        return {"connected": view["connected"], "at": view["at"], "hosts": view["hosts"],
                "sync": view["sync"], "tasks": [t for t in view["tasks"] if t["state"] in observation.OPEN]}
    if name == "fleet_preview":
        if not view["connected"]:
            raise ValueError("Scheduler disconnected")
        spec = {"os": args["os"], "disk": args["diskMiB"] * 1024**2,
                "memory": args["memoryMiB"] * 1024**2, "requires": args["tools"]}
        return placement.decide(view["hosts"], spec)
    item = next((t for t in view["tasks"] if t["id"] == args["task"]), None)
    if not item:
        raise ValueError("Task unavailable")
    return item


def reply(message, snapshot):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    if "id" not in message:
        return None
    packet = {"jsonrpc": "2.0", "id": message.get("id")}
    method, params = message.get("method"), message.get("params") or {}
    if not isinstance(params, dict):
        return {**packet, "error": {"code": -32602, "message": "Expected object parameters"}}
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "conductor", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": key, "description": desc,
                             "inputSchema": {"type": "object", "properties": args,
                                             "required": list(args), "additionalProperties": False},
                             "annotations": {"readOnlyHint": True, "destructiveHint": False}}
                            for key, (desc, args) in TOOLS.items()]}
    elif method == "tools/call":
        try:
            name, args = params["name"], params.get("arguments", {})
            validate(args, TOOLS[name][1])
            payload = invoke(name, args, snapshot())
            body, failed = json.dumps(payload, allow_nan=False), False
        except (KeyError, ValueError, TypeError):
            body, failed = "Invalid request or no matching fleet data", True
        except Exception:
            body, failed = "Fleet unavailable", True
        result = {"content": [{"type": "text", "text": body}], "isError": failed}
    else:
        return {**packet, "error": {"code": -32601, "message": "Method not found"}}
    return {**packet, "result": result}


def observed(config, snapshot):
    """Only project names with a recent active reading can match an inventory."""
    from .broker import editor_name
    now, result = time.time(), []
    for alias, machine in snapshot["machines"].items():
        if machine.get("offline") or not fresh(machine.get("at"), now, 50):
            continue
        for item in (machine.get("agentSessions") or [])[:256]:
            if not isinstance(item, dict) or not fresh(item.get("updated"), now):
                continue
            if item.get("state") not in ("thinking", "working", "active", "building", "running"):
                continue
            name = item.get("project")
            if not isinstance(name, str) or not name or name.startswith(".") or any(k in name for k in "/\\\x00"):
                continue
            if alias == config["name"] and item.get("cwd"):
                cwd = Path(item["cwd"])
                if not any(cwd.is_relative_to(root / name) and ".." not in cwd.parts for root in paths(config)):
                    continue
            result.append({"name": name, "at": item["updated"], "editor": editor_name(item.get("harness")),
                           "host": alias})
    return result


def fresh(stamp, now, age=90):
    return type(stamp) in (int, float) and -5 <= now - stamp < age


def active(config, rows, readings):
    from .broker import editor_name
    local, now = config["name"], time.time()
    active = {}
    for row in rows:
        if not row.get("online") or not fresh(row.get("at"), now):
            continue
        alias = row["name"]
        by_id = {p["id"]: p["name"] for p in row["projects"]}
        by_name = {name: key for key, name in by_id.items()}
        for item in readings:
            if item.get("host") != alias or item["name"] not in by_name or not fresh(item["at"], now):
                continue
            key = by_name[item["name"]]
            active[alias, key, item["editor"]] = {
                **item, "id": key if alias == local else None, "local": alias == local, "source": "observed"}
        entries = editors() if alias == local else row.get("connections", [])
        for entry in entries[:256]:
            if not isinstance(entry, dict) or not fresh(entry.get("at"), now):
                continue
            key = entry.get("id")
            if not isinstance(key, str) or key not in by_id:
                continue
            tool = editor_name(entry.get("editor"))
            active[alias, key, tool] = {"id": key if alias == local else None, "name": by_id[key],
                                      "editor": tool, "at": entry["at"], "host": alias,
                                      "local": alias == local, "source": "connected"}
    return sorted(active.values(), key=lambda x: (not x["local"], x["source"] != "connected", -x["at"]))


def join(config, label, path):
    """Bind only a registered project. A nested terminal may be below the root."""
    check_name(label)
    real = path.resolve(strict=True)
    for root in paths(config):
        root = root.resolve()
        if real.is_relative_to(root) and real != root:
            path = root / real.relative_to(root).parts[0]
            if not path.name.startswith(".") and path.is_dir() and not path.is_symlink():
                return heartbeat(config, label, path)
    raise ValueError("Open an enrolled project to connect this editor")


def serve(config, label=None, path=None):
    if label:
        project = path or Path.cwd()
        join(config, label, project)
        stop = threading.Event()

        def beat():
            while not stop.wait(30):
                try:
                    join(config, label, project)
                except (ValueError, OSError):
                    break
        threading.Thread(target=beat, daemon=True).start()
        try:
            return _serve(config)
        finally:
            stop.set()
    return _serve(config)


def _serve(config):
    cache, last = None, 0
    def read():
        nonlocal cache, last
        if cache is None or time.monotonic() - last > 15:
            cache = observation.snapshot(config)
            last = time.monotonic()
        return cache
    for line in sys.stdin:
        try:
            if len(line) > 65536:
                raise ValueError("Message too large")
            answer = reply(json.loads(line), read)
        except (ValueError, RecursionError):
            answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if answer is not None:
            print(json.dumps(answer), flush=True)
