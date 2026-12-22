"""What a machine can do, from tools and toolchains that are actually there.

A shared project folder is not a skill. The NAS holds the same trees and
cannot compile them. A skill is added only when a binary is on PATH or a
named toolchain directory is present on that machine.
"""
from pathlib import Path


def normalize_os(name):
    key = (name or "").casefold()
    return {"darwin": "macos", "mac": "macos", "win32": "windows", "windows_nt": "windows"}.get(key, key)


def card(os_name, tools, environments=(), gpu=None, route=None, hardware=None):
    """Return a capability card. Unknown tools add nothing."""
    system = normalize_os(os_name)
    present = {str(tool).casefold() for tool in tools or ()}
    runtimes = []
    for item in environments or ():
        if isinstance(item, str) and item.strip():
            runtimes.append({"name": item.strip(), "state": "present"})
        elif isinstance(item, dict) and str(item.get("name", "")).strip():
            runtimes.append({"name": str(item["name"]).strip(),
                             "state": str(item.get("state") or "present")})
    names = {row["name"].casefold() for row in runtimes}
    skills = []

    def add(skill):
        if skill not in skills:
            skills.append(skill)

    if system == "macos" and present & {"xcodebuild", "swift"}:
        add("mac-apps")
    if present & {"godot", "godot4"}:
        add("games")
    if "blender" in present:
        add("3d")
    if "ffmpeg" in present:
        add("video")
    if "cmake" in present and present & {"clang", "gcc"}:
        add("native-cpp")
    if system == "windows":
        add("windows-build")
    if "dotnet" in present:
        add("dotnet")
    if present & {"docker", "podman", "distrobox"}:
        add("containers")
    # The emulator is not the recompiler. Only the ps3recomp toolchain counts.
    if "ps3recomp" in present or "ps3recomp" in names:
        add("ps3-recomp")
    if "unrealeditor" in present or "unreal" in names:
        add("unreal")
    if "ffmpeg" in present and (names & {"comfyui", "comfy"} or (gpu or {}).get("media")):
        add("local-video")
    return {"os": system, "skills": skills, "environments": runtimes,
            "route": route, "hardware": hardware or {}}


def observe(roots, home=None):
    """Name toolchains a machine holds, without walking every project.

    Recomp checkouts are recognized by name. Other projects are not opened.
    """
    found = []
    seen = set()

    def add(name, state="present"):
        key = name.casefold()
        if key in seen:
            return
        seen.add(key)
        found.append({"name": name, "state": state})

    base = Path(home) if home is not None else Path.home()
    engine = base / "UnrealEngine" / "Engine"
    try:
        if engine.is_dir() and not engine.is_symlink():
            add("unreal")
    except OSError:
        pass
    for root in roots or ():
        try:
            children = list(Path(root).iterdir())
        except OSError:
            continue
        for child in children:
            if "recomp" not in child.name.casefold():
                continue
            try:
                toolchain = child / "ps3recomp"
                if toolchain.is_dir() and not toolchain.is_symlink():
                    add("ps3recomp")
            except OSError:
                continue
    return found
