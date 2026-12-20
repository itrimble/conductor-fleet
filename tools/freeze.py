"""Build in a fresh Python environment on each target OS."""
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(*args, **options):
    return subprocess.run([str(a) for a in args], check=True, cwd=ROOT, **options)


def notices(folder):
    report = []
    for name in ("cryptography", "cffi", "pycparser", "pyinstaller", "pyobjc-core",
                 "pyobjc-framework-Cocoa", "pyobjc-framework-WebKit", "pyobjc-framework-Quartz",
                 "pyobjc-framework-Security", "pyobjc-framework-CoreServices", "pyobjc-framework-CoreText"):
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        report.append(f"{name} {dist.version}")
        for f in dist.files or []:
            if f.name.upper().startswith(("LICENSE","COPYING","NOTICE","LICENSE-EXCEPTION")):
                report.append(dist.locate_file(f).read_text(encoding="utf-8", errors="replace"))
    for name in ("LICENSE.txt", "LICENSE", "LICENSE.rst"):
        for parent in (Path(sys.base_prefix),Path(os.__file__).parent):
            if (parent/name).is_file():
                report.append((parent/name).read_text(encoding="utf-8", errors="replace"))
                break
    (folder/"THIRD-PARTY.txt").write_text("\n\n".join(report),encoding="utf-8")


def package(folder):
    from icons import icons
    icons(folder/"icons")
    notices(folder)
    run(sys.executable,"-B","-m","unittest","discover","-s","tests")
    run(sys.executable,"-m","PyInstaller","--noconfirm","--clean","--log-level","WARN",
        "--distpath",folder/"bundles","--workpath",folder/"work","tools/Conductor.spec")
    root = folder/"bundles"
    result = ROOT/"dist"
    result.mkdir(exist_ok=True)
    mac, win = sys.platform == "darwin", os.name == "nt"
    arch = platform.machine().lower()
    arch = {"amd64":"x86_64","aarch64":"arm64"}.get(arch,arch)
    binary = root/("Conductor.app/Contents/MacOS/Conductor" if mac else "Conductor.exe" if win else "conductor")
    with tempfile.TemporaryDirectory() as temp:
        env = {**os.environ,"CONDUCTOR_HOME":temp,"PYINSTALLER_RESET_ENVIRONMENT":"1"}
        version = json.loads(run(binary,"self-test",env=env,stdout=subprocess.PIPE).stdout)
        assert version["ok"]
        run(binary,"--version", env=env)
        data = json.loads(run(binary,"storage",env=env,stdout=subprocess.PIPE).stdout)
        assert data and data[0]["role"] == "system" and data[0]["online"]
        if sys.platform.startswith("linux"):
            # Exercise real host tools from the frozen program, both with a
            # custom search path and with the default Linux system path.
            command = Path(temp)/"broker"
            command.write_text(
                "#!/bin/bash\n"
                "set -eu\n"
                'test "$1" = status\n'
                'test "${LD_LIBRARY_PATH:-}" = "$EXPECTED_HOST_PATH"\n'
                'git --version >/dev/null\n'
                'printf \'{"machines":{},"jobs":[]}\'\n'
            )
            command.chmod(0o700)
            (Path(temp)/"settings.json").write_text(json.dumps({
                "name": "workstation", "backend": "buildctl", "buildctl": str(command),
                "roots": [], "inventoryPeers": [],
            }))
            for host_path in ("", temp):
                child = {**env, "EXPECTED_HOST_PATH": host_path}
                for key in ("LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG"):
                    child.pop(key, None)
                if host_path:
                    child["LD_LIBRARY_PATH"] = host_path
                view = json.loads(run(binary, "status", env=child, stdout=subprocess.PIPE, timeout=65).stdout)
                assert view["connected"] and view["backend"] == "Build Fleet"
    if mac:
        app = root/"Conductor.app"
        run("/usr/bin/codesign","--verify","--strict","--deep",app)
        run("/usr/bin/ditto","-c","-k","--keepParent",app,result/f"Conductor-macos-{arch}.zip")
    elif win:
        shutil.copy2(binary,result/f"Conductor-windows-{arch}.exe")
    else:
        shutil.copy2(binary,result/f"conductor-linux-{arch}")
    print(json.dumps(version), flush=True)


def main():
    os.environ.update(PYTHONDONTWRITEBYTECODE="1",PIP_DISABLE_PIP_VERSION_CHECK="1",UV_NO_PROGRESS="1")
    folder = ROOT/"build"
    folder.mkdir(exist_ok=True)
    if len(sys.argv) == 2 and sys.argv[1] == "--prepared":
        package(folder)
        return
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        venv = Path(tmp)/"env"
        python = venv/("Scripts/python.exe" if os.name=="nt" else "bin/python")
        base = sys.executable
        if sys.platform=="darwin" and Path("/opt/homebrew/bin/python3.12").exists():
            base = "/opt/homebrew/bin/python3.12"
        if shutil.which("uv"):
            run("uv","venv","--python",base,venv)
            run("uv","pip","install","--only-binary",":all:","--python",python,"-r","tools/requirements.txt")
        else:
            run(base,"-m","venv",venv)
            run(python,"-m","pip","install","--only-binary",":all:","-r","tools/requirements.txt")
        run(python,"-B","tools/freeze.py","--prepared")


if __name__ == "__main__":
    main()
