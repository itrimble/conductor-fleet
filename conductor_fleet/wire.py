"""Bounded, checksummed transfer over existing SSH stdio, no daemon or listening socket."""
import hashlib
import json
import os
from pathlib import Path
import re

from . import storage

MAX_META = 16 * 1024 ** 2
MAX_BYTES = 512 * 1024 ** 2
MAX_FILES = 50_000
BLOCK = 1024 * 1024


def get(stream):
    raw = stream.readline(MAX_META + 1)
    if len(raw) > MAX_META or not raw.endswith(b"\n"):
        raise ValueError("Incomplete worker message")
    message = json.loads(raw)
    if not isinstance(message, dict):
        raise ValueError("Expected a worker message")
    return message


def put(stream, data):
    raw = json.dumps(data, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    if len(raw) > MAX_META:
        raise ValueError("Worker message too large")
    stream.write(raw)
    stream.flush()


def check(rows, root, budget=MAX_BYTES):
    if not isinstance(rows, list) or len(rows) > MAX_FILES:
        raise ValueError("Invalid transfer list")
    total = 0
    names = set()
    for item in rows:
        name = item["name"]
        storage.checked_path(root, name)
        if (name.casefold() in names or not re.fullmatch("[a-f0-9]{64}", item["digest"])
                or type(item["size"]) is not int or item["size"] < 0
                or type(item.get("execute", False)) is not bool):
            raise ValueError("Invalid file record")
        names.add(name.casefold())
        total += item["size"]
        if total > min(MAX_BYTES, budget):
            raise ValueError("Transfer exceeds budget")
    return total


def send(stream, root, rows):
    check(rows, root)
    for item in rows:
        path = storage.checked_path(root, item["name"])
        with path.open("rb") as f:
            remaining = item["size"]
            while remaining > 0:
                data = f.read(min(BLOCK, remaining))
                if not data:
                    raise ValueError("Incomplete local file")
                stream.write(data)
                remaining -= len(data)
    stream.flush()


def receive(stream, root, rows, budget=MAX_BYTES):
    check(rows, root, budget)
    for item in rows:
        dest = storage.checked_path(root, item["name"])
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = hashlib.sha256()
        remaining = item["size"]
        with dest.open("xb") as out:
            while remaining:
                chunk = stream.read(min(BLOCK, remaining))
                if not chunk:
                    raise ValueError("Incomplete transfer")
                digest.update(chunk)
                remaining -= len(chunk)
                out.write(chunk)
        if digest.hexdigest() != item["digest"]:
            raise ValueError("Transfer verification failed")
        if item.get("execute"):
            dest.chmod(0o700)
        storage.verify_blob(dest, item["digest"], item["size"])


def outputs(work, names):
    rows = []
    seen = set()
    for name in names:
        path = storage.checked_path(work, name)
        if not path.is_file() or path.stat().st_nlink > 1:
            raise ValueError("Each declared output must be a new regular file")
        if name in seen:
            raise ValueError("Duplicate result")
        seen.add(name)
        rows.append({"name": name, "size": path.stat().st_size, "digest": storage.hash_file(path)})
    check(rows, work)
    return rows


def clean_environment(scratch, task):
    keys = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "USER", "USERPROFILE", "SYSTEMROOT",
            "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "LOCALAPPDATA", "APPDATA", "NUMBER_OF_PROCESSORS")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    for key in ("TMPDIR", "TEMP", "TMP"):
        env[key] = str(scratch)
    env.update(CONDUCTOR_TASK=task, GIT_TERMINAL_PROMPT="0", PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1")
    return env


def validate_spec(spec):
    if not isinstance(spec, dict):
        raise ValueError("Expected a task")
    if not re.fullmatch(r"[a-zA-Z0-9_. -]{1,80}", spec.get("step", "")):
        raise ValueError("Name the task using letters, numbers, spaces, dots or dashes")
    cmd = spec.get("argv")
    if (not isinstance(cmd, list) or not cmd or len(cmd) > 256 or not cmd[0]
            or any(not isinstance(s, str) or len(s) > 16384 or "\0" in s for s in cmd)):
        raise ValueError("Supply a command and arguments after --")
    if spec.get("os") not in ("any", "linux", "macos", "windows"):
        raise ValueError("Choose a supported OS")
    for key in ("memory", "disk", "timeout"):
        if type(spec.get(key)) is not int or not 0 < spec[key] <= (86400 if key == "timeout" else 2**50):
            raise ValueError(f"Invalid {key} budget")
    for name in ("requires", "outputs"):
        if not isinstance(spec.get(name), list) or len(spec[name]) > 256:
            raise ValueError(f"Invalid {name} list")
    for requirement in spec["requires"]:
        if not re.fullmatch(r"[A-Za-z0-9][-A-Za-z0-9_.+]{0,62}", requirement):
            raise ValueError("Use an executable name as a tool requirement")
    for path in spec["outputs"]:
        storage.checked_path(Path.cwd(), path)
    if len(set(spec["outputs"])) != len(spec["outputs"]):
        raise ValueError("Duplicate output names")
