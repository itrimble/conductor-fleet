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
    "fleet_workspace": ("Show open projects, editors, blocking work, sync issues and the local disk shortfall.", {}),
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


def workspace_status(view, identities):
    """Describe the open projects without returning paths, prompts, or command lines."""
    from . import spaceview
    entries = []
    local = view["local"]
    missing = set(view.get("unavailable", ()))
    for project in view["projects"]:
        if not project.get("local") or project["id"] not in identities:
            continue
        name = project["name"]
        work = [t for t in view["tasks"] if t.get("project") == name and t["state"] in observation.OPEN]
        editors_here = [e for e in view.get("editors", ()) if e.get("name") == name]
        sessions = [s for s in view["sync"] if name in s.get("projects", ()) and s["state"] != "current"]
        entries.append({
            "project": name,
            "hosts": project["hosts"],
            "editors": [{k: e.get(k) for k in ("editor", "host", "source")} for e in editors_here],
            "syncIssues": [{k: s.get(k) for k in ("owner", "peer", "state", "conflicts")} for s in sessions],
            "work": [{k: t.get(k) for k in ("id", "state", "host", "editor", "reason")} for t in work]})
    forecast = spaceview.decisions({"name": local}, view)
    return {"connected": view["connected"], "at": view["at"], "projects": entries,
            "unavailable": sorted(missing), "localDiskShortfallBytes": forecast.get("gap")}


def invoke(name, args, view, identities=()):
    if name not in TOOLS:
        raise ValueError("Unknown tool")
    validate(args, TOOLS[name][1])
    if name == "fleet_workspace":
        return workspace_status(view, identities)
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


def reply(message, snapshot, identities=()):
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
            payload = invoke(name, args, snapshot(), identities)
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
            row = {"name": name, "at": item["updated"], "editor": editor_name(item.get("harness")),
                   "host": alias}
            if item.get("state") in ("thinking", "working"):
                row["activity"] = item["state"]
            result.append(row)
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
            prior = active.get((alias, key, tool), {})
            current = {"id": key if alias == local else None, "name": by_id[key],
                       "editor": tool, "at": entry["at"], "host": alias,
                       "local": alias == local, "source": "connected"}
            if prior.get("activity") in ("thinking", "working"):
                current["activity"] = prior["activity"]
            active[alias, key, tool] = current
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


class Workspace:
    """Use the launch folder or the client's current MCP workspace roots."""
    def __init__(self, config, label, path):
        self.config = config
        self.label = check_name(label)
        self.explicit = path is not None
        self.offered = False
        self.ticket = None
        self.counter = 0
        if path is not None:
            self.identities = {join(config, label, path)["id"]}
            self.current = (path,)
        else:
            self.set_roots([Path.cwd()])

    def set_roots(self, roots):
        accepted = {}
        for path in roots[:16]:
            if path is None or path in accepted.values():
                continue
            try:
                item = join(self.config, self.label, path)
                accepted[item["id"]] = path
            except (OSError, ValueError, RuntimeError):
                continue
        self.identities = set(accepted)
        self.current = tuple(accepted.values())

    def uri(self, value):
        from urllib.parse import urlsplit
        from urllib.request import url2pathname
        if not isinstance(value, str) or len(value) > 4096:
            return None
        try:
            parts = urlsplit(value)
            if (parts.scheme != "file" or parts.netloc not in ("", "localhost")
                    or parts.fragment or parts.query):
                return None
            raw = url2pathname(parts.path)
            if raw.startswith(("//", "\\\\")) or "\x00" in raw:
                return None
            path = Path(raw)
        except (ValueError, OSError):
            return None
        if (path.is_absolute() and ".." not in path.parts
                and any(path.is_relative_to(root) and path != root for root in paths(self.config))):
            return path
        return None

    def accept(self, message):
        if not isinstance(message, dict) or self.explicit or message.get("jsonrpc") != "2.0":
            return False
        method = message.get("method")
        if not method and self.ticket and message.get("id") == self.ticket:
            self.ticket = None
            result = message.get("result")
            if isinstance(result, dict) and isinstance(result.get("roots"), list):
                self.set_roots([self.uri(item.get("uri")) for item in result["roots"][:16] if isinstance(item, dict)])
            return True
        if method == "initialize":
            params = message.get("params")
            capabilities = params.get("capabilities") if isinstance(params, dict) else None
            self.offered = isinstance(capabilities, dict) and isinstance(capabilities.get("roots"), dict)
        if self.offered and method in ("notifications/initialized", "notifications/roots/list_changed"):
            self.counter += 1
            self.ticket = f"workspace-{self.counter}"
            print(json.dumps({"jsonrpc":"2.0", "id":self.ticket, "method":"roots/list"}), flush=True)
        return False

    def beat(self, stop):
        while not stop.wait(30):
            for project in self.current:
                try:
                    join(self.config, self.label, project)
                except (ValueError, OSError, RuntimeError):
                    continue


def serve(config, label=None, path=None):
    workspace = Workspace(config, label, path) if label else None
    stop = threading.Event()
    if workspace:
        threading.Thread(target=workspace.beat, args=(stop,), daemon=True).start()
    try:
        return _serve(config, workspace)
    finally:
        stop.set()


def _serve(config, workspace=None):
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
            message = json.loads(line)
            if workspace and workspace.accept(message):
                cache = None
                continue
            if isinstance(message, dict) and "method" not in message and ("result" in message or "error" in message):
                continue
            answer = reply(message, read, workspace.identities if workspace else ())
        except (ValueError, RecursionError):
            answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if answer is not None:
            print(json.dumps(answer), flush=True)
