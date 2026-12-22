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


def check_connection(binary, env, root):
    """A fresh home tests the packaged CLI without opening any real profiles."""
    account = root/"Test account"
    project = account/"projects"/"A new project"
    project.mkdir(parents=True)
    settings = account/".codex"/"config.toml"
    settings.parent.mkdir()
    settings.write_bytes(b'# local profile\n')
    item = project/"sample"
    item.write_bytes(b"hello")
    child = {**env, "HOME":str(account), "USERPROFILE":str(account), "CONDUCTOR_HOME":str(root/"state")}

    def read(*args):
        return json.loads(run(binary, *args, env=child, stdout=subprocess.PIPE, timeout=45).stdout)

    assert read("estimate", project)["bytes"] == 5
    assert {c["id"] for c in read("editors") if c["state"] != "absent"} == {"codex"}
    assert read("connect-editor","codex")["client"]["state"] == "available"
    read("connect-editor","codex","--apply")
    import tomllib
    server = tomllib.loads(settings.read_text())["mcp_servers"]["conductor"]
    assert Path(server["command"]).samefile(binary) and server["args"] == ["mcp","--editor","codex"]
    messages = [
        {"id":1,"method":"initialize","params":{"capabilities":{"roots":{}}}},
        {"method":"notifications/initialized"},
        {"id":"workspace-1","result":{"roots":[{"uri":project.as_uri()}]}},
        {"id":2,"method":"tools/list"}]
    script = "".join(json.dumps({"jsonrpc":"2.0",**message})+"\n" for message in messages)
    output = run(binary,*server["args"],input=script.encode(),env=child,stdout=subprocess.PIPE,timeout=30)
    packets = [json.loads(line) for line in output.stdout.splitlines()]
    assert [p["id"] for p in packets] == [1,"workspace-1",2]
    assert any(t["name"] == "fleet_workspace" for t in packets[-1]["result"]["tools"])
    beats = list((root/"state"/"editors").glob("*.json"))
    assert len(beats) == 1 and json.loads(beats[0].read_bytes())["name"] == project.name
    assert read("connect-editor","codex","--remove","--apply")["client"]["state"] == "available"
    assert settings.read_bytes().strip() == b"# local profile"
    print("Editor connection, workspace heartbeat and storage estimate passed",flush=True)


def package(folder):
    from icons import icons
    icons(folder/"icons")
    notices(folder)
    run(sys.executable,"-B","-m","unittest","discover","-s","tests")
    run(sys.executable,"-m","PyInstaller","--noconfirm","--clean","--log-level","WARN",
        "--distpath",folder/"bundles","--workpath",folder/"work","tools/Conductor.spec")
    root = folder/"bundles"
    result = folder/"dist" if os.environ.get("CONDUCTOR_BUILD_DIR") else ROOT/"dist"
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
        check_connection(binary,env,Path(temp).resolve())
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
    # The MacBook's internal disk is nearly full. CONDUCTOR_BUILD_DIR keeps the
    # virtualenv, PyInstaller work, and the zip on another volume.
    folder = Path(os.environ.get("CONDUCTOR_BUILD_DIR", ROOT / "build")).expanduser().resolve()
    folder.mkdir(exist_ok=True, parents=True)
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
