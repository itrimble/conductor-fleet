"""Measured local scratch and explicit, append-only archive storage."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from .settings import GIB, check_name, command, home, private


def reserve(total):
    return min(80 * GIB, max(5 * GIB, int(total * .08)))


def disk_info(folder):
    usage = shutil.disk_usage(folder)
    return usage.total, usage.free, str(folder.stat().st_dev)


def measure(config):
    name = check_name(config["name"])
    role = config["role"]
    if role not in ("system", "scratch", "archive"):
        raise ValueError("Expected system, scratch or archive")
    path = Path(config["path"]).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError("Missing volume")
    mounted = os.path.ismount(path)
    if role != "system" and not mounted:
        raise ValueError("Mount required")
    total, free, dev = disk_info(path)
    if total < 1 or not 0 <= free <= total:
        raise ValueError("Invalid volume readings")
    floor = max(reserve(total), int(config.get("reserveGiB", 0)) * GIB)
    if role == "archive":
        floor = max(floor, int(.05 * total))
    return {"name": name, "role": role, "online": True, "at": time.time(),
            "device": dev, "total": total, "free": free, "reserve": floor,
            "available": max(0, free - floor), "writable": os.access(path, os.W_OK)}


def definitions(config):
    items = [{"name": "System", "path": str(Path.home()), "role": "system"}]
    for item in config.get("volumes", []):
        check_name(item["name"])
        if any(x["name"] == item["name"] for x in items) or item["role"] not in ("scratch", "archive"):
            raise ValueError("Use distinct volume names and valid roles")
        items.append(item)
    return items


def observe(item):
    # A stale SMB or NFS mount must not hang the scheduler.
    try:
        if item["role"] == "system":
            return measure(item)
        result = subprocess.run([*command(), "_volume"], input=json.dumps(item),
                                capture_output=True, text=True, timeout=7, check=True)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"name": item["name"], "role": item["role"], "online": False, "available": 0,
                "at": time.time(), "reason": "Mount unavailable"}


def volumes(config):
    private(home())
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(observe, definitions(config)))
    seen = set()
    for row in rows:
        if row.get("online"):
            key = row["device"]
            if key in seen:
                row.update(available=0, duplicate=True)
            seen.add(key)
    return rows


def working_volumes(rows):
    """Independent scratch is usable only with space for OS overhead."""
    system = next(r for r in rows if r["role"] == "system")
    if not system["online"] or system["free"] < min(10 * GIB, system["reserve"]):
        return []
    return [r for r in rows if r["role"] in ("scratch", "system") and r["online"]
            and r["writable"] and r["available"] > 0 and not r.get("duplicate")]


def choose(rows, size):
    options = (r for r in working_volumes(rows) if r["available"] >= size)
    return max(options, key=lambda r: (r["role"] == "scratch", r["available"]), default=None)


def workspace(config, size):
    row = choose(volumes(config), size)
    if not row:
        raise ValueError("No working volume has room for this request")
    item = next(v for v in definitions(config) if v["name"] == row["name"])
    if item["role"] == "system":
        base = home() if home().stat().st_dev == Path.home().stat().st_dev else Path.home() / ".conductor"
        return private(base / "work")
    mount = Path(item["path"]).expanduser()
    check = measure(item)
    if check["device"] != row["device"] or check["available"] < size:
        raise ValueError("Working volume changed")
    return private(mount / ("Conductor-" + config.get("name", "local")))


def hash_file(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def allowed(name):
    lower = name.casefold()
    return (not lower.startswith((".env", "id_rsa", "id_ed25519"))
            and lower not in {".ssh", ".git", ".npmrc", ".netrc", ".aws", "credentials.json",
                              "secrets", ".secrets", ".pypirc", "authorized_keys"}
            and not lower.endswith((".pem", ".p8", ".key", ".p12", ".pfx", ".kdbx", ".jks")))


def checked_path(root, name):
    """Portable relative regular-file paths only, including on Windows."""
    if not isinstance(name, str) or not name or any(c in name for c in ("\0", "\\", ":")):
        raise ValueError("Invalid relative file")
    path = root
    for part in name.split("/"):
        if (not part or part in (".", "..") or part.rstrip(". ") != part or not allowed(part)
                or re.fullmatch(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", part, re.I)):
            raise ValueError("Unsafe or sensitive file name")
        path = path / part
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("File links are excluded")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Path escapes its directory")
    return path


def verify_blob(path, expected, size):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size or hash_file(path) != expected:
        raise ValueError("Artifact verification failed")
    return path


def locate(config, name, digest):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid content digest")
    item = next((v for v in definitions(config) if v["name"] == name and v["role"] == "archive"), None)
    if not item:
        raise ValueError("Choose a configured archive volume")
    volume = measure(item)
    root = Path(item["path"]).expanduser()
    path = checked_path(root, f"Conductor/objects/sha256/{digest[:2]}/{digest}")
    return volume, path


def exclusive_copy(source, dest, digest, size):
    """One writer creates an object. Existing data is always verified in place."""
    if dest.exists():
        verify_blob(dest, digest, size)
        return False
    private(dest.parent)
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".partial", delete=False) as out:
        temp = Path(out.name)
        try:
            with source.open("rb") as stream:
                shutil.copyfileobj(stream, out, length=1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            verify_blob(temp, digest, size)
            try:
                os.link(temp, dest)
            except FileExistsError:
                verify_blob(dest, digest, size)
                return False
            except OSError:
                # Some SMB exports do not support hard links. Exclusive create
                # guarantees no overwrite. Leave partial objects for inspection.
                try:
                    with dest.open("xb") as handle, temp.open("rb") as stream:
                        shutil.copyfileobj(stream, handle, length=1024 * 1024)
                        handle.flush()
                        os.fsync(handle.fileno())
                except FileExistsError:
                    verify_blob(dest, digest, size)
                    return False
            verify_blob(dest, digest, size)
            return True
        finally:
            temp.unlink(missing_ok=True)


def archive(config, name, path, expected=None):
    """The caller must explicitly designate a single output, never a tree."""
    if not path.is_file() or path.is_symlink() or not all(allowed(s) for s in path.parts):
        raise ValueError("Choose a regular artifact")
    size = path.stat().st_size
    digest = hash_file(path)
    if expected and digest != expected:
        raise ValueError("Output changed after completion")
    volume, dest = locate(config, name, digest)
    if not dest.exists() and (not volume["writable"] or volume["available"] < 2 * size + 1048576):
        raise ValueError("Archive reserve would be exceeded")
    written = exclusive_copy(path, dest, digest, size)
    return {"digest": digest, "size": size, "volume": name, "verified": time.time(), "copied": written}


def restore(config, receipt, dest):
    digest, size = receipt["digest"], receipt["size"]
    _, source = locate(config, receipt["volume"], digest)
    verify_blob(source, digest, size)
    if dest.exists() or dest.is_symlink() or not dest.parent.is_dir():
        raise ValueError("Restore to a new file in an existing folder")
    total, free, _ = disk_info(dest.parent)
    if free - reserve(total) < 2 * size:
        raise ValueError("Restore would exceed the working drive reserve")
    if not exclusive_copy(source, dest, digest, size):
        raise ValueError("Restore target already exists")
    return {"restored": True, "size": size, "digest": digest}
