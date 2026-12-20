"""User-controlled editor connections. Only the Conductor entry is editable.

Never send a settings file to the UI, to a prompt, to another machine or into
a log. Parse locally and retain the original text around the one changed key.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import tomllib

from . import retention, settings

KEY = "conductor"
LIMIT = 8 * 1024**2
LABELS = {"codex": "Codex", "claude": "Claude Code", "opencode": "OpenCode",
          "cursor": "Cursor", "vscode": "VS Code"}


@dataclass(frozen=True)
class Client:
    name: str
    file: Path
    section: str

    @property
    def toml(self):
        return self.name == "codex"

    def entry(self):
        launch = settings.command()
        if not Path(launch[0]).is_absolute():
            raise ValueError("Install Conductor before connecting an editor")
        if not getattr(sys, "frozen", False):
            # Keep the project directory out of the module search path.
            launch.insert(1, "-I")
        args = [*launch, "mcp", "--editor", self.name]
        if self.name == "opencode":
            return {"type": "local", "command": args, "enabled": True}
        result = {"command": args[0], "args": args[1:]}
        if self.name in ("vscode", "claude"):
            result["type"] = "stdio"
        return result


def clients():
    root = Path.home()
    code = root / ".config" / "Code"
    if sys.platform == "darwin":
        code = root / "Library/Application Support/Code"
    elif os.name == "nt":
        code = root / "AppData/Roaming/Code"
    return {c.name: c for c in (
        Client("codex", root/".codex/config.toml", "mcp_servers"),
        Client("claude", root/".claude.json", "mcpServers"),
        Client("cursor", root/".cursor/mcp.json", "mcpServers"),
        Client("opencode", root/".config/opencode/opencode.json", "mcp"),
        Client("vscode", code/"User/mcp.json", "servers"))}


def pairs(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError("Duplicate configuration keys")
    return data


def parse(client, text):
    data = tomllib.loads(text) if client.toml else json.loads(text, object_pairs_hook=pairs)
    if not isinstance(data, dict) or not isinstance(data.get(client.section, {}), dict):
        raise ValueError("Unexpected editor settings")
    return data


def read(client):
    path = client.file
    if not path.is_relative_to(Path.home()) or path.resolve() != path:
        raise ValueError("Use a local settings file")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > LIMIT or
            (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o022))):
        raise ValueError("Unexpected settings file ownership or mode")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("Settings changed")
        raw = stream.read(LIMIT+1)
    if len(raw) > LIMIT:
        raise ValueError("Large settings file")
    text = raw.decode("utf-8")
    return text, parse(client, text), info


def spaces(s, start):
    while start < len(s) and s[start] in " \t\r\n":
        start += 1
    return start


def field(text, start, key):
    """Locate a direct JSON field by decoding its siblings, never by text search."""
    decoder = json.JSONDecoder()
    pos = spaces(text, start)
    if text[pos] != "{":
        raise ValueError("Expected a settings object")
    pos = spaces(text, pos+1)
    previous = None
    while text[pos] != "}":
        name, colon = decoder.raw_decode(text, pos)
        value = spaces(text, spaces(text, colon)+1)
        _, end = decoder.raw_decode(text, value)
        after = spaces(text, end)
        if name == key:
            return pos, value, end, previous, after if text[after] == "," else None
        if text[after] != ",":
            break
        previous = after
        pos = spaces(text, after+1)
    return None


def json_change(client, text, remove):
    section = field(text, 0, client.section)
    start = section[1] if section else spaces(text, 0)
    if remove:
        pos, _, end, previous, following = field(text, start, KEY)
        if following is not None:
            return text[:pos] + text[spaces(text, following+1):]
        return text[:previous if previous is not None else pos] + text[end:]
    value = {KEY: client.entry()}
    if not section:
        value = {client.section: value}
    pos = spaces(text, start+1)
    prefix = json.dumps(value, ensure_ascii=False)[1:-1]
    if text[pos] != "}":
        indent = text[text.rfind("\n", 0, pos)+1:pos]
        prefix += ",\n" + indent if not indent.strip() else ","
    return text[:pos] + prefix + text[pos:]


def toml_change(client, text, remove):
    header = "[mcp_servers.conductor]"
    entry = client.entry()
    if not remove:
        return (text + ("\n" if text.endswith("\n") else "\n\n") + header + "\n" +
                "".join(k + " = " + json.dumps(v, ensure_ascii=False) + "\n" for k, v in entry.items()))
    # Remove only a plain section. A reformatted or nested section is left for review.
    match = re.search(r"(?m)^\[mcp_servers\.conductor\]\r?\n(?:[ \t]*(?:command|args)[ \t]*=[^\n]*(?:\n|$)){2}", text)
    if not match:
        raise ValueError("Review the existing Conductor entry")
    return text[:match.start()] + text[match.end():]


def rewrite(client, old, data, remove):
    servers = data.get(client.section, {})
    existing = servers.get(KEY)
    if KEY in servers and existing != client.entry():
        raise ValueError("Existing Conductor entry belongs to another installation")
    if (KEY in servers) != remove:
        return old
    text = (toml_change if client.toml else json_change)(client, old, remove)
    expected = {**data, client.section: dict(servers)}
    if remove:
        del expected[client.section][KEY]
    else:
        expected[client.section][KEY] = client.entry()
    actual = parse(client, text)
    if remove and client.toml and client.section not in actual and not expected[client.section]:
        del expected[client.section]
    if actual != expected or len(text.encode()) > LIMIT:
        raise ValueError("Could not preserve existing settings")
    return text


def status(client):
    result = {"id": client.name, "name": LABELS[client.name], "state": "review"}
    try:
        _, data, _ = read(client)
        servers = data.get(client.section, {})
        if KEY not in servers:
            result["state"] = "available"
        elif servers[KEY] == client.entry():
            result["state"] = "configured"
    except FileNotFoundError:
        result["state"] = "absent"
    except (OSError, ValueError, RecursionError, RuntimeError):
        pass
    return result


def listing():
    return [status(c) for c in clients().values()]


def installed():
    """A source checkout alone can't run from an editor's working directory."""
    if getattr(sys, "frozen", False):
        return
    launch = settings.command()
    if launch[-1].endswith(".pyz") and Path(launch[-1]).is_file():
        return
    verify = ("import importlib.util,sys,pathlib; spec=importlib.util.find_spec('conductor_fleet');"
              "sys.exit(0 if spec and spec.origin and "
              "pathlib.Path(spec.origin).resolve()==pathlib.Path(sys.argv[1]).resolve() else 1)")
    result = subprocess.run([launch[0], "-B", "-I", "-c", verify, str(Path(__file__).with_name("__init__.py"))],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=8)
    if result.returncode:
        raise ValueError("Install Conductor before connecting an editor")


def update(name, remove=False, apply=False):
    if not isinstance(name, str) or name not in LABELS or type(remove) is not bool or type(apply) is not bool:
        raise ValueError("Choose an editor")
    client = clients()[name]
    if not apply:
        return status(client)
    if not remove:
        installed()
    with retention.locked(settings.private(settings.home())/"editor-config.lock", create=True):
        try:
            old, data, meta = read(client)
            new = rewrite(client, old, data, remove)
            if new == old:
                return status(client)
            path = client.file
            # A private sibling and a last-moment identity check keep the
            # original intact on parse errors, conflicts and interrupted writes.
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                scratch = Path(out.name)
                try:
                    out.write(new.encode())
                    out.flush()
                    os.fsync(out.fileno())
                    if os.name != "nt":
                        os.fchmod(out.fileno(), stat.S_IMODE(meta.st_mode) & 0o777)
                    out.close()
                    current, _, check = read(client)
                    if (current != old or not os.path.samestat(check, meta) or
                            check.st_ctime_ns != meta.st_ctime_ns or check.st_mode != meta.st_mode):
                        raise ValueError("Editor settings changed")
                    os.replace(scratch, path)
                finally:
                    scratch.unlink(missing_ok=True)
            result = status(client)
            expected = "available" if remove else "configured"
            if result["state"] != expected:
                raise ValueError("Check your editor settings")
            return result
        except (ValueError, OSError, TypeError, RecursionError) as exc:
            raise ValueError("Review the editor’s settings before changing this connection") from exc
