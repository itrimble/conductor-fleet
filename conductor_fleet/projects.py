"""Shallow discovery, coordinated with source snapshots and editor claims."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time

from .connections import SKIP
from .settings import home, paths, put_json
from .storage import allowed, checked_path, hash_file

MARKERS = {
    "Package.swift": "Swift", "pyproject.toml": "Python", "package.json": "Node",
    "build.gradle": "Gradle", "build.gradle.kts": "Gradle", "go.mod": "Go",
    "Cargo.toml": "Rust", "project.godot": "Godot", "CMakeLists.txt": "CMake",
    "requirements.txt": "Python", "index.html": "Web", "Makefile": "Make", ".git": "Git"
}
# Tools a placement may require. A shared folder is not itself a tool.
NEEDS = {"Xcode": ("xcodebuild",), "Swift": ("swift",), "Python": ("python3",), "Node": ("node",),
         "Go": ("go",), "Rust": ("cargo",), "Godot": ("godot",), "CMake": ("cmake",),
         "Make": ("make",), "Dotnet": ("dotnet",), "Blender": ("blender",)}
# Skills that are not a single PATH name. Ordinary compilers stay in NEEDS.
CAPABILITIES = {"Unreal": ("unreal",)}


def editor():
    origin = os.environ.get("TERM_PROGRAM", "").casefold()
    for env, name in [("CURSOR_TRACE_ID", "Cursor"), ("CLAUDECODE", "Claude Code"),
                      ("CODEX_THREAD_ID", "Codex"), ("OPENCODE", "OpenCode"),
                      ("VSCODE_PID", "VS Code"), ("ZED_TERM", "Zed")]:
        if env in os.environ:
            return name
    return {"vscode": "VS Code", "zed": "Zed", "apple_terminal": "Terminal",
            "iterm.app": "iTerm"}.get(origin, "CLI")


def identity(path):
    return hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()[:16]


def assignment(names, folder_name=""):
    """Tools and machine type from file names only. File contents stay unread."""
    kinds = []
    if any(n.endswith((".xcodeproj", ".xcworkspace")) for n in names):
        kinds.append("Xcode")
    for marker, kind in MARKERS.items():
        if marker in names and kind not in kinds:
            kinds.append(kind)
    if any(n.endswith(".uproject") for n in names):
        kinds.append("Unreal")
    if any(n.endswith((".csproj", ".sln")) for n in names):
        kinds.append("Dotnet")
    if any(n.endswith(".blend") for n in names):
        kinds.append("Blender")
    tools, caps = [], []
    for kind in kinds:
        for tool in NEEDS.get(kind, ()):
            if tool not in tools:
                tools.append(tool)
        for cap in CAPABILITIES.get(kind, ()):
            if cap not in caps:
                caps.append(cap)
    label = folder_name.casefold()
    if "recomp" in label or "ps3recomp" in {n.casefold() for n in names}:
        if "ps3-recomp" not in caps:
            caps.append("ps3-recomp")
    return {"kind": kinds[0] if kinds else "Folder", "tools": tools,
            "os": "macos" if "Xcode" in kinds else "any", "capabilities": caps}


def marker_names(root):
    """Top of the project, then one level down when that top has no toolchain.

    Dependency folders are not projects. File contents are not read.
    """
    names = set()
    try:
        with os.scandir(root) as entries:
            top = [entry for entry in entries if not entry.is_symlink()]
    except OSError:
        return names
    for entry in top:
        names.add(entry.name)
    if assignment(names, root.name)["kind"] not in ("Folder", "Git"):
        return names
    held = SKIP | {"dist", "build", "target", "vendor", "Pods", "coverage", "out"}
    children = [entry for entry in top if entry.is_dir(follow_symlinks=False)
                and not entry.name.startswith(".") and entry.name not in held]
    suffixes = (".xcodeproj", ".xcworkspace", ".uproject", ".csproj", ".sln", ".blend")
    for child in children[:24]:
        try:
            with os.scandir(child.path) as inner:
                seen = 0
                for entry in inner:
                    seen += 1
                    if seen > 40:
                        break
                    if entry.is_symlink():
                        continue
                    if entry.name in MARKERS or entry.name.endswith(suffixes):
                        names.add(entry.name)
        except OSError:
            continue
    return names


def project(path, origin="", name=None):
    root = Path(path).resolve(strict=True)
    if not root.is_dir() or root == root.parent or root == Path.home().resolve():
        raise ValueError("Choose a single project")
    label = name or root.name
    profile = assignment(marker_names(root), f"{label} {root.name}")
    return {"id": identity(str(root)), "root": str(root), "name": label, **profile,
            "editor": origin, "seen": time.time()}


def opened(entry, roots):
    """A real project directory, or one link that points at a single project."""
    try:
        if not entry.is_symlink():
            return Path(entry.path) if entry.is_dir(follow_symlinks=False) else None
        target = Path(entry.path).resolve(strict=True)
    except OSError:
        return None
    if not target.is_dir() or target == target.parent:
        return None
    try:
        if target == Path.home().resolve():
            return None
    except OSError:
        return None
    for root in roots:
        try:
            resolved = Path(root).resolve()
        except OSError:
            continue
        if target == resolved or target in resolved.parents:
            return None
    return target


def discover(config):
    found = {}
    roots = list(paths(config))
    for root in roots:
        try:
            with os.scandir(root) as entries:
                listed = list(entries)
        except OSError:
            continue
        for entry in listed:
            if entry.name.startswith(".") or entry.name in SKIP:
                continue
            target = opened(entry, roots)
            if target is None:
                continue
            try:
                item = project(target, name=entry.name)
                found[item["id"]] = item
            except (OSError, ValueError):
                continue
    return sorted(found.values(), key=lambda p: (p["name"].casefold(), p["id"]))


def remember(items):
    """Save the assignment labels. The file lists names and tools, never paths."""
    rows, by_kind, by_need = [], {}, {}
    for item in items:
        tools = [t for t in item.get("tools") or [] if isinstance(t, str)]
        caps = [t for t in item.get("capabilities") or [] if isinstance(t, str)]
        row = {"id": item.get("id"), "name": item.get("name"), "kind": item.get("kind") or "Folder",
               "os": item.get("os") or "any", "tools": tools, "capabilities": caps}
        rows.append(row)
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
        for need in (*tools, *caps):
            by_need[need] = by_need.get(need, 0) + 1
    record = {"at": time.time(), "count": len(rows), "byKind": dict(sorted(by_kind.items())),
              "byNeed": dict(sorted(by_need.items())), "projects": rows}
    put_json(home() / "project-audit.json", record)
    return record


def input_files(root, extras):
    if (root / ".git").exists():
        def git(*args):
            return subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false",
                                   "ls-files", "-z", *args], check=True, capture_output=True,
                                  timeout=30).stdout
        if git("--unmerged"):
            raise ValueError("Resolve Git conflicts before submitting")
        names = {os.fsdecode(raw) for raw in git("--cached").split(b"\0") if raw}
    else:
        names = set()
    names.update(extras)
    results = []
    seen = set()
    for name in sorted(names):
        relative = Path(name)
        if SKIP.intersection(relative.parts) or not all(allowed(c) for c in relative.parts):
            if name in extras:
                raise ValueError("Sensitive files and caches cannot be submitted")
            continue
        path = checked_path(root, name)
        if not path.exists() and name not in extras:
            continue
        if not path.is_file():
            raise ValueError("Inputs must be regular files")
        if name.casefold() in seen:
            raise ValueError("Case collision in sources")
        seen.add(name.casefold())
        results.append((name, path))
    if not results:
        raise ValueError("Track source in Git or supply files with --include")
    return results


def manifest(root, extras, maximum=512 * 1024 ** 2):
    """Hash current bytes, including tracked local edits, without changing Git."""
    files = []
    total = 0
    for name, path in input_files(root, extras):
        st = path.stat()
        total += st.st_size
        if total > maximum or len(files) >= 50000:
            raise ValueError("Source exceeds snapshot budget. Submit a smaller project.")
        files.append({"name": name, "size": st.st_size, "digest": hash_file(path),
                      "execute": bool(st.st_mode & 0o111)})
    return {"files": files, "size": total, "digest": fingerprint(files)}


def fingerprint(files):
    data = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def capture(root, extras, work):
    """Content-addressed inputs. Multiple submissions share a verified snapshot."""
    before = manifest(root, extras)
    base = work / "inputs"
    base.mkdir(mode=0o700, exist_ok=True)
    final = base / before["digest"]
    if not final.exists():
        with tempfile.TemporaryDirectory(dir=base, prefix="capture-") as tmp:
            temp = Path(tmp) / secrets.token_hex(4)
            temp.mkdir()
            for row in before["files"]:
                src = checked_path(root, row["name"])
                dst = checked_path(temp, row["name"])
                dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with src.open("rb") as inp, dst.open("xb") as out:
                    remaining = row["size"]
                    while remaining:
                        block = inp.read(min(remaining, 1024 * 1024))
                        if not block:
                            raise ValueError("Source changed during capture")
                        out.write(block)
                        remaining -= len(block)
                if hash_file(dst) != row["digest"]:
                    raise ValueError("Inputs changed during capture")
            if manifest(root, extras) != before:
                raise ValueError("Project changed during capture")
            try:
                temp.rename(final)
            except OSError:
                if not final.is_dir():
                    raise
    for row in before["files"]:
        if hash_file(checked_path(final, row["name"])) != row["digest"]:
            raise ValueError("Stored snapshot does not match")
    return before, final
