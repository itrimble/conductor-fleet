"""Read storage metadata only. An estimate can veto a move, never authorize one."""
from functools import lru_cache
import ctypes
import os
from pathlib import Path
import stat
import struct
import sys

# Darwin sys/attr.h and getattrlist(2). PRIVATESIZE excludes blocks retained
# by another clone or a snapshot. Request the returned bitmap on every call.
RETURNED = 0x80000000
PRIVATE = 0x08
NOFOLLOW_EXTENDED = 0x01 | 0x20
REQUEST = struct.pack("=HHIIIII", 5, 0, RETURNED, 0, 0, 0, PRIVATE)
LARGE = 64 * 1024**2


@lru_cache(maxsize=1)
def _reader():
    if sys.platform != "darwin":
        return None
    try:
        func = ctypes.CDLL(None, use_errno=True).getattrlist
        func.argtypes = (ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong)
        func.restype = ctypes.c_int
        return func
    except (OSError, AttributeError):
        return None


def unpack(buffer):
    if len(buffer) < 32:
        return None
    length, common, volume, directory, file, fork, value = struct.unpack_from("=IIIIIIq", buffer)
    if ((length, common, volume, directory, file, fork) != (32, RETURNED, 0, 0, 0, PRIVATE)
            or value < 0):
        return None
    return value


def private_bytes(path):
    func = _reader()
    if func is None:
        return None
    request = ctypes.create_string_buffer(REQUEST)
    buf = ctypes.create_string_buffer(64)
    if func(os.fsencode(path), request, buf, len(buf), NOFOLLOW_EXTENDED) != 0:
        return None
    return unpack(buf.raw)


def estimate(files):
    logical = allocated = private = fallback = unknown = count = linked = 0
    for path, info in files:
        if not stat.S_ISREG(info.st_mode):
            continue
        count += 1
        logical += info.st_size
        blocks = getattr(info, "st_blocks", None)
        allocation = 512 * blocks if blocks is not None else info.st_size
        allocated += allocation
        if info.st_nlink != 1:
            linked += 1
            continue
        n = private_bytes(path)
        if n is None:
            unknown += 1
            fallback += allocation
        else:
            private += n
    # A logical zero tells us nothing about free space. On file systems
    # without a private size keep the original eligibility checks and mark
    # allocated sizes as approximate. Never count hard links as a gain.
    gain = private + fallback
    poor = count > 0 and (gain == 0 or (logical >= LARGE and gain * 10 < logical))
    return {"files": count, "bytes": logical, "allocatedBytes": allocated,
            "knownPrivateBytes": private, "estimatedFreeBytes": gain,
            "approximate": bool(unknown), "unknownFiles": unknown, "linkedFiles": linked,
            "lowReturn": poor}


def walk(root):
    root = root.expanduser().absolute()
    if root.resolve(strict=True) != root or not root.is_dir() or root == root.parent:
        raise ValueError("Select one physical folder")
    device = root.stat().st_dev

    def visit(folder):
        with os.scandir(folder) as entries:
            for entry in entries:
                # Windows DirEntry.stat() can report st_dev, st_ino and
                # st_nlink as zero. Ask the filesystem about the actual path.
                info = os.stat(entry.path, follow_symlinks=False)
                reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                if reparse or info.st_dev != device or stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    yield from visit(entry.path)
                elif stat.S_ISREG(info.st_mode):
                    yield Path(entry.path), info
    yield from visit(root)


def folder(root):
    return estimate(walk(root))


def declared(root, metadata):
    def records():
        for name, expected in metadata[0].items():
            path = root / name
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns] != expected[:4]):
                raise ValueError("Output changed during measurement")
            yield path, info
    return estimate(records())


def priority(measurement):
    return measurement["estimatedFreeBytes"], -measurement["bytes"]


def include(result, row):
    """Summarize a preview without disclosing any file paths."""
    if row["lowReturn"]:
        result["lowReturn"] = result.get("lowReturn", 0) + 1
        return False
    result["eligible"] += 1
    result["planned"] += row["bytes"]
    result["estimatedFreeBytes"] = result.get("estimatedFreeBytes", 0) + row["estimatedFreeBytes"]
    result["approximate"] = result.get("approximate", False) or row["approximate"]
    return True
