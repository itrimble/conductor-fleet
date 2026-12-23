"""Small, private per-user configuration. Projects never supply application settings."""
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
from urllib.parse import urlsplit

GIB = 1024 ** 3
ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}\Z")
TICKET = re.compile(r"[0-9a-f]{32}\Z")


def system():
    return {"darwin": "macos"}.get(platform.system().lower(), platform.system().lower())


def home():
    if "CONDUCTOR_HOME" in os.environ:
        return Path(os.environ["CONDUCTOR_HOME"]).expanduser().resolve()
    base = Path.home() / ".local" / "share"
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", base))
    return base / "Conductor"


def check_name(string):
    if not isinstance(string, str) or not ALIAS.fullmatch(string):
        raise ValueError("Use a simple machine alias")
    return string


def private(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Use a private local directory")
    return root


def put_json(path, obj):
    """Replace one Conductor-owned file atomically."""
    private(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def paths(config):
    return [Path(p).expanduser().absolute() for p in config.get("roots", ["~/projects"])]


def load():
    p = home() / "settings.json"
    data = json.loads(p.read_bytes()) if p.is_file() else {}
    if not isinstance(data, dict):
        raise ValueError("Expected a settings object")
    for key in ("peers", "roots", "volumes", "syncRequired"):
        if not isinstance(data.get(key, []), list):
            raise ValueError(f"Expected a list in {key}")
    local = check_name(data.setdefault("name", "local"))
    peers = [check_name(peer) for peer in data.setdefault("peers", [])]
    for key in ("inventoryPeers", "syncControllers"):
        aliases = data.get(key, [])
        if not isinstance(aliases, list) or len(aliases) > 64:
            raise ValueError("Use a short list of enrolled devices")
        for alias in aliases:
            if check_name(alias) == local:
                raise ValueError("Exclude this device from remote inventory")
    names = [local, *peers]
    if len(names) != len(set(names)) or len(names) > 64:
        raise ValueError("Use distinct machine aliases, at most 64")
    for key in ("roots", "syncRequired"):
        if any(not isinstance(v, str) or not Path(v).expanduser().is_absolute()
               for v in data.get(key, [])):
            raise ValueError(f"Use absolute paths in {key}")
    if data.get("backend", "native") not in ("native", "buildctl"):
        raise ValueError("Unknown scheduling backend")
    if data.get("client") not in (None, False, True):
        raise ValueError("Client mode is on or off")
    if data.get("plannerHost"):
        check_name(data["plannerHost"])
    standby = data.get("plannerStandby")
    if standby is not None:
        if not isinstance(standby, list) or len(standby) > 8:
            raise ValueError("Use a short list of standby planners")
        for alias in standby:
            check_name(alias)
    endpoint = data.get("plannerEndpoint")
    if endpoint not in (None, ""):
        addr = urlsplit(endpoint) if isinstance(endpoint, str) else None
        if (addr is None or addr.scheme != "http" or addr.hostname not in ("127.0.0.1", "::1")
                or not addr.port or addr.username or addr.password or addr.query or addr.fragment
                or addr.path not in ("", "/", "/v1", "/v1/")):
            raise ValueError("The planner endpoint has to be on this machine")
    token = data.get("plannerToken")
    if token not in (None, ""):
        if (not isinstance(token, str) or token != token.strip() or len(token) > 512
                or any(c in token for c in "\r\n\x00")):
            raise ValueError("Planner key is unusable")
    return data


def command():
    if getattr(sys, "frozen", False):
        return [sys.executable]
    if sys.argv[0].endswith(".pyz"):
        return [sys.executable, str(Path(sys.argv[0]).resolve())]
    return [sys.executable, "-m", "conductor_fleet"]
