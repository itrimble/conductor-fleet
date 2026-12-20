"""Verified external storage for explicitly nominated, idle build trees on macOS."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

from . import reclaim, retention, storage
from .settings import GIB, home, private, put_json


def swap(a, b):
    """Swap a prepared link and a directory in one operation. No gap at the old path."""
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(os.fsencode(a), os.fsencode(b), 2):  # RENAME_SWAP
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def xattrs(path, quarantine=None, entry=None):
    """Compare user metadata without logging attribute names or values."""
    libc = ctypes.CDLL(None, use_errno=True)
    listing, access = libc.listxattr, libc.getxattr
    listing.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    access.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p,
                       ctypes.c_size_t, ctypes.c_uint, ctypes.c_int]
    listing.restype = access.restype = ctypes.c_ssize_t
    name = os.fsencode(path)
    # XATTR_NOFOLLOW. Never follow a link out of the copy.
    capacity = listing(name, None, 0, 1)
    if capacity < 0 or capacity > 1024*1024:
        raise ValueError("Cannot inventory metadata")
    if not capacity:
        return []
    buf = ctypes.create_string_buffer(capacity)
    if listing(name, buf, capacity, 1) != capacity:
        raise ValueError("Attributes changed while reading")
    result = []
    for key in sorted(buf.raw.split(b"\0")):
        if key in (b"", b"com.apple.provenance", b"com.apple.decmpfs"):
            continue
        n = access(name, key, None, 0, 0, 1)
        if n < 0 or n > 32*1024*1024:
            raise ValueError("Unsupported metadata size")
        data = ctypes.create_string_buffer(n)
        if access(name, key, data, n, 0, 1) != n:
            raise ValueError("Attribute changed while reading")
        value = data.raw
        if (quarantine is not None and key == b"com.apple.quarantine" and
                re.fullmatch(rb"0[02]86;[0-9a-fA-F]{8};;", value)):
            # macOS may re-stamp browser downloads when they cross volumes.
            # Keep the full original and new values, and never alter either flag.
            quarantine[entry] = value.decode("ascii")
            value = b"verified-by-pair"
        result.append(hashlib.sha256(key + b"\0" + value).hexdigest())
    return result


def quarantines(original, copy):
    if original.keys() != copy.keys():
        raise ValueError("Quarantine metadata missing")
    delta = {}
    for name, value in original.items():
        updated = copy[name]
        if updated == value:
            continue
        source = re.fullmatch(r"(0086|0286);([0-9a-fA-F]{8});;", value)
        dest = re.fullmatch(r"0286;([0-9a-fA-F]{8});;", updated)
        if not source or not dest or not int(source[2], 16) <= int(dest[1], 16) <= time.time() + 60:
            raise ValueError("Unrecognized quarantine change")
        delta[name] = {"source": value, "copy": updated}
    return delta


def binding(p):
    info = p.lstat()
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_nlink, info.st_uid)


def names(folder):
    def fail(error):
        raise error
    yield folder
    for parent, dirs, leaves in os.walk(folder, onerror=fail, followlinks=False):
        dirs.sort()
        for name in sorted(dirs + leaves):
            yield Path(parent) / name


def inspect(folder, stamps_only=False, cutoff=None, quarantine=None):
    if not folder.is_dir() or folder.is_symlink() or folder.resolve() != folder:
        raise ValueError("Expected a physical directory")
    device = folder.stat().st_dev
    marks, content, size = {}, {}, 0
    for entry in names(folder):
        name = entry.relative_to(folder).as_posix()
        info = binding(entry)
        mode = info[2]
        if info[0] != device or info[7] != os.getuid() or (mode & (stat.S_ISUID | stat.S_ISGID)):
            raise ValueError("Protected ownership or nested volume")
        if cutoff and info[4] > cutoff * 1e9:
            raise ValueError("Build still in use or too recent")
        marks[name] = info
        if stat.S_ISLNK(mode):
            link = os.readlink(entry)
            if not os.path.isabs(link) and not Path(os.path.normpath(entry.parent / link)).is_relative_to(folder):
                raise ValueError("Relative link leaves the selected build")
            value = "link:" + link
        elif stat.S_ISREG(mode) and info[6] == 1:
            size += info[3]
            value = "" if stamps_only else storage.hash_file(entry)
        elif stat.S_ISDIR(mode):
            value = "dir"
        else:
            raise ValueError("Special or multi-linked file")
        if not stamps_only:
            content[name] = (value, mode & 0o777, xattrs(entry, quarantine, name))
            if info != binding(entry):
                raise ValueError("File changed while hashing")
    digest = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return marks, digest, size


def clone_tree(source, dest):
    if dest.exists() or dest.is_symlink() or dest.parent.resolve() != dest.parent:
        raise ValueError("Destination already exists or moved")
    private(dest.parent)
    subprocess.run(["/usr/bin/ditto", "--rsrc", "--extattr", "--acl", "--qtn", str(source), str(dest)],
                   capture_output=True, stdin=subprocess.DEVNULL, timeout=3600, check=True)


def build_location(config, item):
    if sys.platform != "darwin":
        raise ValueError("External folder relocation requires macOS")
    source = Path(item["path"]).expanduser()
    if (not source.is_absolute() or not source.is_relative_to(Path.home()) or
            len(source.relative_to(Path.home()).parts) < 3 or source.parent.resolve() != source.parent
            or source.name in ("", ".", "..") or source.name.startswith(".")
            or source.is_relative_to(home()) or (source / ".git").exists()):
        raise ValueError("Choose an individual build folder under your home directory")
    for other in config.get("housekeeping", {}).get("folders", []):
        folder = Path(other["path"]).expanduser()
        if folder != source and (folder.is_relative_to(source) or source.is_relative_to(folder)):
            raise ValueError("Managed builds cannot overlap")
    volume = next(v for v in storage.definitions(config)
                  if v["role"] == "scratch" and v["name"] == item["volume"])
    row = storage.measure(volume)
    mount = Path(volume["path"]).expanduser()
    if (not row["writable"] or mount.resolve() != mount or not os.path.ismount(mount)
            or str(Path.home().stat().st_dev) == row["device"]):
        raise ValueError("Working drive missing")
    key = hashlib.sha256(os.fsencode(source)).hexdigest()[:24]
    dest = storage.checked_path(mount, "Conductor-" + config["name"] + "/offloaded/" + key) / source.name
    if dest.is_symlink():
        raise ValueError("Destination is a link")
    return source, dest, key, row


def ledger(key):
    if not re.fullmatch("[0-9a-f]{24}", key):
        raise ValueError("Invalid move identifier")
    return private(home() / "moves") / (key + ".json")

def relocate(config, item, guard, force=False):
    """Only a user-registered copy is eligible. Never relocate the project itself."""
    settings = config.get("housekeeping") or {}
    if not settings.get("relocate") or item not in settings.get("folders", []):
        raise ValueError("Folder not authorized")
    source, dest, key, row = build_location(config, item)
    receipt = ledger(key)
    with retention.locked(private(home() / "moves") / (key + ".lock"), create=True):
        if source.is_symlink() and receipt.is_file():
            saved = retention.read(receipt)
            if (source.resolve(strict=True) != dest or saved.get("state") != "linked"
                    or saved.get("source") != str(source) or saved.get("destination") != str(dest)):
                raise ValueError("Previous move needs review")
            return saved
        if source.is_symlink() or not source.is_dir() or receipt.exists():
            raise ValueError("Unrecognized source or interrupted move")
        if not force and shutil.disk_usage(source).free >= storage.reserve(shutil.disk_usage(source).total):
            raise ValueError("Reserve already satisfied")
        cutoff = time.time() - max(7, int(settings.get("moveAfterDays", 7))) * retention.DAY
        guard(source)
        if retention.visible_use(source):
            raise ValueError("Open file or directory")
        flags, copied_flags = {}, {}
        stamps, digest, size = inspect(source, cutoff=cutoff, quarantine=flags)
        measurement = reclaim.folder(source)
        if measurement["lowReturn"] or measurement["bytes"] != size:
            raise ValueError("Folder changed or would free too little space")
        if not size or row["available"] < size + GIB:
            raise ValueError("No spare space for a verified copy")
        if not dest.exists():
            clone_tree(source, dest)
        other, fingerprint, used = inspect(dest, quarantine=copied_flags)
        restamped = quarantines(flags, copied_flags)
        if fingerprint != digest or size != used:
            raise ValueError("Copy mismatch. Original left in place.")
        # Check the destination mount, the directory entries and the process table again.
        current = build_location(config, item)
        if current[3]["device"] != row["device"] or current[:3] != (source, dest, key):
            raise ValueError("Volume changed")
        guard(source)
        if retention.visible_use(source) or retention.visible_use(dest):
            raise ValueError("Build in use")
        if inspect(source, True)[0] != stamps or inspect(dest, True)[0] != other:
            raise ValueError("Files changed while copying")
        if reclaim.folder(source)["lowReturn"]:
            raise ValueError("The build no longer frees enough space")
        staging = source.parent / (".conductor-" + key)
        if staging.exists() or staging.is_symlink():
            raise ValueError("A previous operation needs review")
        record = {"state": "verified", "key": key, "source": str(source), "destination": str(dest),
                  "verifiedAt": time.time(), "digest": digest, "bytes": size, "entries": len(stamps),
                  "quarantine": restamped, "metadataRule": 1,
                  "estimatedFreeBytes": measurement["estimatedFreeBytes"], "approximate": measurement["approximate"],
                  "before": shutil.disk_usage(source).free}
        put_json(receipt, record)
        if retention.read(receipt) != record:
            raise ValueError("Restore record incomplete")
        staging.symlink_to(dest, target_is_directory=True)
        swap(source, staging)
        try:
            if not source.is_symlink() or source.resolve(strict=True) != dest or not dest.is_dir():
                raise ValueError("Original path failed resolution")
            if retention.visible_use(staging):
                raise ValueError("In use after the swap")
            after = inspect(staging, True)[0]
            # The rename advances ctime on the directory, never on its children.
            if (after.pop(".")[:3] != stamps["."][:3] or
                    after != {k: v for k, v in stamps.items() if k != "."}
                    or inspect(dest, True)[0] != other):
                raise ValueError("Directory changed during handoff")
        except BaseException:
            swap(source, staging)
            if staging.is_symlink() and os.readlink(staging) == str(dest):
                staging.unlink()
            put_json(receipt, {**record, "state": "reverted"})
            raise
        # Only the now-private, verified old tree is eligible. Unknown additions stop removal.
        for name in sorted(stamps, key=lambda n: len(Path(n).parts), reverse=True):
            old = staging if name == "." else staging / name
            if not source.is_symlink() or not os.path.ismount(dest.parents[3]):
                raise ValueError("Storage changed during cleanup")
            if stat.S_ISDIR(stamps[name][2]):
                if binding(old)[:3] != stamps[name][:3]:
                    raise ValueError("Directory identity changed")
                old.rmdir()
            else:
                if binding(old) != stamps[name] or binding(dest / name) != other[name]:
                    raise ValueError("File identity changed")
                old.unlink()
        record.update(state="linked", after=shutil.disk_usage(source.parent).free)
        put_json(receipt, record)
        return record


def return_copy(key):
    """Leave the verified backup in place while restoring a local build."""
    receipt = ledger(key)
    with retention.locked(receipt.with_suffix(".lock"), create=True):
        saved = retention.read(receipt)
        source, dest = Path(saved["source"]), Path(saved["destination"])
        if (not source.is_symlink() or source.resolve(strict=True) != dest or saved["state"] != "linked"
                or hashlib.sha256(os.fsencode(source)).hexdigest()[:24] != key or retention.visible_use(dest)):
            raise ValueError("Storage changed or in use")
        original_flags, restored_flags = {}, {}
        old, digest, size = inspect(dest, quarantine=original_flags)
        actual = shutil.disk_usage(source.parent)
        if actual.free - size < storage.reserve(actual.total):
            raise ValueError("Not enough local storage to restore")
        temp = source.parent / (".restore-" + key)
        clone_tree(dest, temp)
        if (inspect(temp, quarantine=restored_flags)[1] != digest or inspect(dest, True)[0] != old or
                not source.is_symlink() or source.resolve(strict=True) != dest or retention.visible_use(dest)):
            raise ValueError("Restore verification failed. Original link retained.")
        saved["restoreQuarantine"] = quarantines(original_flags, restored_flags)
        swap(source, temp)
        if temp.is_symlink() and os.readlink(temp) == str(dest):
            temp.unlink()
        saved.update(state="restored", restoredAt=time.time(), restoredDigest=digest)
        put_json(receipt, saved)
        return saved
