"""Choose a memory request from what the same command used before."""
import json
import os
from pathlib import Path
import re

from .settings import GIB

LEAST, FIRST, FIRST_HEAVY = 2 * GIB, 4 * GIB, 8 * GIB
RECENT = 5
# Whole-app compilers and video tools. Their first run gets more room.
HEAVY = {"xcodebuild", "swift", "cargo", "cmake", "ninja", "gradle", "ffmpeg", "blender", "unreal", "remotion"}


def command(argv):
    """The program and its first two plain arguments. Flags and numbers vary between runs of one job."""
    words = [word for word in argv[1:] if not word.startswith("-") and not re.fullmatch(r"[\d.]+", word)]
    return (os.path.basename(argv[0]), *words[:2])


def heavy(spec):
    names = {part for item in spec.get("requires") or () for part in item.split(":")}
    return bool(HEAVY & (names | {os.path.basename(word) for word in spec["argv"][:3]}))


def peak(receipt):
    """(bytes, whole). Only a finished run whose compilers were counted shows what a job really needs.

    Older receipts measured one process group, and a wrapper script hides the compilers it starts.
    A failed run may have stopped early. Both can raise a request and neither can lower it.
    """
    memory = receipt.get("memory") or {}
    readings = [value for key, value in memory.items() if key.startswith("peakSampled")
                and isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0]
    whole = bool(memory.get("peakSampledTreeBytes")) and receipt.get("exit_code") == 0
    return int(max(readings, default=0)), whole


def past(results, project, argv, limit=RECENT):
    """Recent measured runs of this command in this project, newest first."""
    results, wanted, found = Path(results).expanduser(), command(argv), []
    try:
        folders = sorted(results.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)
    except OSError:
        return []
    for folder in folders:
        try:
            saved = json.loads((results.parent / "requests" / folder.name / "request.json").read_bytes())["spec"]
            if saved.get("project_path") != str(project) or command(saved["argv"]) != wanted:
                continue
            receipt = json.loads((folder / "receipt.json").read_bytes())
            size, whole = peak(receipt)
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue
        if size:
            found.append((size, whole))
            if len(found) == limit:
                break
    return found


def choose(runs, spec, asked=None):
    """(bytes, reason). Measured runs outrank a guess. A guess outranks the first-run default."""
    first = FIRST_HEAVY if heavy(spec) else FIRST
    guess = max(asked, LEAST) if asked else first
    if not runs:
        return guess, "No measured run of this command yet."
    most = max(size for size, _ in runs)
    size = max(2 * most, LEAST)
    reason = f"Twice the {most / GIB:.1f} GiB peak of {len(runs)} recent run{'s' * (len(runs) > 1)}."
    if size < guess and not any(whole for _, whole in runs):
        return guess, "Earlier readings may be too low, so they did not lower the request."
    return size, reason
