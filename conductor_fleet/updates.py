"""Signed, in-place updates. Settings, queues and receipts live outside the app."""
import base64
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

from . import __version__, retention
from .trust import https_context
from .settings import home, private, put_json, system

PUBLIC = "3RDkCOpnfJruPySq6nccem4P2zF/3xLwWA2tOzYr73I="
BASE = "https://github.com/itrimble/conductor-fleet/releases/"
MANIFEST = BASE + "latest/download/conductor-update.json"
LIMIT = 512 * 1024**2
VERSION = re.compile(r"(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})\Z")


def version(text):
    match = VERSION.fullmatch(text)
    if not match:
        raise ValueError("Expected a stable release version")
    return tuple(map(int, match.groups()))


def artifact():
    if sys.argv[0].endswith(".pyz") and not getattr(sys, "frozen", False):
        return "conductor.pyz"
    arch = platform.machine().lower()
    arch = {"amd64":"x86_64", "aarch64":"arm64"}.get(arch, arch)
    return {"macos": f"Conductor-macos-{arch}.zip", "windows": f"Conductor-windows-{arch}.exe",
            "linux": f"conductor-linux-{arch}"}[system()]


def destination():
    if artifact() == "conductor.pyz":
        return Path(sys.argv[0]).resolve(strict=True)
    if not getattr(sys, "frozen", False):
        raise ValueError("Use the installed app to apply a signed update")
    executable = Path(sys.executable).resolve(strict=True)
    if sys.platform == "darwin":
        app = executable.parents[2]
        if app.suffix != ".app" or executable != app/"Contents/MacOS/Conductor":
            raise ValueError("Expected an installed application bundle")
        return app
    return executable


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",",":"), allow_nan=False).encode()


def verify(envelope, name):
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.exceptions import InvalidSignature
    except ImportError as exc:
        raise ValueError("Signed updates require the packaged application or the updates extra") from exc
    if not isinstance(envelope, dict) or set(envelope) != {"release", "signature"}:
        raise ValueError("Missing release signature")
    release = envelope["release"]
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(PUBLIC, validate=True))
        key.verify(base64.b64decode(envelope["signature"], validate=True), canonical(release))
    except (TypeError, ValueError, InvalidSignature) as exc:
        raise ValueError("Invalid release signature") from exc
    if release.get("product") != "conductor-fleet" or release.get("schema") != 1:
        raise ValueError("Invalid release identity")
    version(release["version"])
    if name not in release["assets"]:
        raise ValueError("No build available for this platform")
    info = release["assets"][name]
    if (not re.fullmatch(r"[0-9a-f]{64}", info["sha256"]) or type(info["bytes"]) is not int
            or not 0 < info["bytes"] <= LIMIT):
        raise ValueError("Invalid asset metadata")
    return release


def request(url):
    response = urllib.request.urlopen(urllib.request.Request(url, headers={
        "User-Agent": "Conductor/" + __version__}), timeout=30, context=https_context())
    if not response.url.startswith("https://"):
        response.close()
        raise ValueError("Expected a secure download")
    return response


def fetch(manifest=None):
    if manifest is not None:
        return retention.read(Path(manifest), 65536)
    with request(MANIFEST) as source:
        data = source.read(65537)
        if len(data) > 65536:
            raise ValueError("Release information too large")
        return json.loads(data)


def check_for_release(manifest=None):
    name = artifact()
    release = verify(fetch(manifest), name)
    return {"current":__version__, "version":release["version"], "asset":name,
            "installable": bool(getattr(sys,"frozen",False) or sys.argv[0].endswith(".pyz")),
            "available":version(release["version"]) > version(__version__),
            "bytes":release["assets"][name]["bytes"], "verified":True}


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def idle():
    for file, queries in [
        ("queue.sqlite", ["SELECT 1 FROM lease LIMIT 1",
                          "SELECT 1 FROM task WHERE state IN ('reserved','running','uncertain') LIMIT 1"]),
        ("worker.sqlite", ["SELECT 1 FROM execution WHERE result IS NULL LIMIT 1"])]:
        path = home() / file
        if not path.exists():
            continue
        db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=3)
        try:
            if any(db.execute(q).fetchone() for q in queries):
                raise ValueError("Active work or a missing receipt is blocking this update")
        finally:
            db.close()


def backup(folder):
    private(folder)
    for file in ("queue.sqlite","worker.sqlite"):
        path = home() / file
        if not path.exists():
            continue
        a = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=4)
        b = sqlite3.connect(folder/file, timeout=4)
        try:
            a.backup(b)
            if b.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Queue backup failed verification")
        finally:
            a.close()
            b.close()
    settings = home() / "settings.json"
    if settings.is_file():
        put_json(folder/"settings.json", retention.read(settings))


def program(obj):
    if obj.is_dir():
        return obj / "Contents/MacOS/Conductor"
    return obj


def identity(obj):
    if obj.is_symlink():
        raise ValueError("An installed file is a link")
    if obj.is_dir():
        subprocess.run(["/usr/bin/codesign","--verify","--strict","--deep",str(obj)],check=True,
                       capture_output=True,timeout=60)
    return checksum(program(obj))


def smoke(obj, expected):
    argv = [str(program(obj)), "self-test"]
    if obj.suffix == ".pyz":
        argv.insert(0, sys.executable)
    with tempfile.TemporaryDirectory() as temporary:
        env = {**os.environ, "CONDUCTOR_HOME":temporary, "PYINSTALLER_RESET_ENVIRONMENT":"1"}
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
        else:
            env.pop("LD_LIBRARY_PATH", None)
        raw = subprocess.run(argv, check=True, timeout=55, env=env, capture_output=True)
        row = json.loads(raw.stdout)
        if row.get("ok") is not True or row.get("version") != expected or row.get("os") != system():
            raise ValueError("Staged application did not pass its self-test")


def install_files(envelope, folder, source=None):
    name = artifact()
    release = verify(envelope,name)
    info = release["assets"][name]
    package = folder/name
    resource = ((source.parent/name).open("rb") if source else
                request(BASE+"download/v"+release["version"]+"/"+name))
    with resource as stream, package.open("xb") as out:
        while True:
            block = stream.read(1024*1024)
            if not block:
                break
            if out.tell()+len(block) > info["bytes"]:
                raise ValueError("Release exceeds the signed size")
            out.write(block)
        out.flush()
        os.fsync(out.fileno())
    if package.stat().st_size != info["bytes"] or checksum(package) != info["sha256"]:
        raise ValueError("Downloaded app did not match the signed release")
    if name.endswith(".zip"):
        subprocess.run(["/usr/bin/ditto","-x","-k",str(package),str(folder)],capture_output=True,
                       check=True,timeout=180)
        app = folder/"Conductor.app"
        identity(app)
        return app
    package.chmod(0o755)
    return package

def replace(target, staged, previous):
    if previous.exists() or previous.is_symlink():
        raise ValueError("Existing rollback image needs review")
    if target.is_dir():
        from .offload import swap
        swap(target, staged)
        try:
            os.replace(staged, previous)
        except BaseException:
            swap(target, staged)
            raise
    elif os.name == "nt":
        # Moving a running portable EXE aside on the same volume preserves the running process.
        os.replace(target, previous)
        try:
            os.replace(staged,target)
        except BaseException:
            os.replace(previous,target)
            raise
    else:
        os.link(target,previous)
        os.replace(staged,target)


def guard(target, folder):
    if (target.is_symlink() or target.parent != target.parent.resolve() or not target.exists()
            or folder.parent != target.parent or folder.resolve() != folder
            or not re.fullmatch(r"\.conductor-[0-9]{16,22}", folder.name)):
        raise ValueError("Unexpected installation path")


def apply(target, envelope=None, source=None, rollback=False):
    root = private(home() / "updates")
    record = root / "latest.json"
    label = str(time.time_ns())
    folder = target.parent / (".conductor-" + label)
    previous = folder / target.name
    guard(target,folder)
    state = retention.read(record) if record.exists() else {}
    if state and state.get("state") != "installed":
        raise ValueError("An earlier update needs review before continuing")
    old = identity(target)
    if rollback:
        if not state or state["target"] != str(target) or state["installed"] != old:
            raise ValueError("This installation has no matching rollback image")
        staged = Path(state["backup"])
        guard(target, staged.parent)
        if staged.name != target.name or identity(staged) != state["before"]:
            raise ValueError("The backup changed. Rollback stopped.")
        expected = state["previousVersion"]
    else:
        release = verify(envelope,artifact())
        expected = release["version"]
        if version(expected) <= version(__version__):
            raise ValueError("Use rollback to return to an earlier version")
        size = release["assets"][artifact()]["bytes"]
        if shutil.disk_usage(target.parent).free < 5*size + 512*1024**2:
            raise ValueError("Insufficient installation space")
    idle()
    folder.mkdir(mode=0o700)
    if not rollback:
        staged = install_files(envelope,folder,source)
        if staged == previous:
            extra = folder / "candidate"
            extra.mkdir(mode=0o700)
            staged = staged.rename(extra / target.name)
    smoke(staged,expected)
    candidate = identity(staged)
    backup(root / label)
    step = {"target":str(target), "installed":candidate, "version":expected,
            "previousVersion":__version__, "backup":str(previous), "before":old,
            "state":"staged", "snapshot":label, "rollback":rollback}
    idle()
    if old != identity(target) or candidate != identity(staged):
        raise ValueError("Files changed during update")
    if state:
        put_json(root/label/"prior-update.json",state)
    put_json(record,step)
    try:
        replace(target,staged,previous)
        if identity(target) != candidate or identity(previous) != old:
            raise ValueError("Installation verification failed")
        smoke(target,expected)
    except BaseException:
        if previous.exists() and not staged.exists() and identity(previous) == old:
            replace(target,previous,staged)
        if target.exists() and identity(target) == old:
            if state:
                put_json(record,state)
            else:
                os.replace(record, root/label/"failed.json")
        raise
    step["state"] = "installed"
    put_json(record,step)
    return {**step, "restart":True}


def desktop_install(data):
    """Only the reviewed version of the current public release can be installed."""
    if set(data) != {"version"} or not isinstance(data["version"],str):
        raise ValueError("Review the release before installing")
    version(data["version"])
    with retention.locked(private(home())/"update.lock",create=True):
        target = destination()
        envelope = fetch()
        if verify(envelope,artifact())["version"] != data["version"]:
            raise ValueError("Release changed. Check for updates again.")
        result = apply(target, envelope)
        return {"version":result["version"],"restart":result["restart"]}


def upgrade(args, config):
    if not args.apply:
        if args.rollback:
            return retention.read(home()/"updates/latest.json")
        return check_for_release(args.manifest)
    if args.rollback and args.manifest:
        raise ValueError("A rollback uses the existing verified backup")
    with retention.locked(private(home())/"update.lock",create=True):
        target = destination()
        envelope = None if args.rollback else fetch(args.manifest)
        return apply(target, envelope, args.manifest, args.rollback)
