"""Read the route SSH will use and the sync sessions it might intersect."""
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import time

from .settings import check_name, paths

SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
               "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10",
               "-o", "ServerAliveCountMax=3", "-T"]
SKIP = {".git", ".venv", "node_modules", "__pycache__", ".build", ".DS_Store",
        ".pytest_cache", ".mypy_cache", "DerivedData", ".ruff_cache"}


def read(argv, timeout=5):
    try:
        return subprocess.run(argv, timeout=timeout, capture_output=True, check=True,
                              text=True, errors="replace", stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def read_object(argv):
    try:
        return json.loads(read(argv))
    except ValueError:
        return None


def multiplex(name, config):
    """Reuse only an explicitly enrolled Build Fleet broker on Unix."""
    if (os.name != "posix" or config.get("backend") != "buildctl"
            or config.get("brokerPeer") != name):
        return []
    folder = Path.home() / ".ssh" / "cond-broker"
    parent = folder.parent.lstat()
    child = folder.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or not stat.S_ISDIR(child.st_mode)
            or child.st_uid != os.geteuid() or parent.st_uid != os.geteuid()
            or parent.st_mode & 0o022 or stat.S_IMODE(child.st_mode) != 0o700):
        raise ValueError("Use a private, user-owned SSH control directory")
    return ["-4", "-o", "ControlPath=~/.ssh/cond-broker/%C", "-o", "ControlMaster=auto",
            "-o", "ControlPersist=180s"]


def ssh(name, config=None):
    return ["ssh", *SSH_OPTIONS, *multiplex(name, config or {}), check_name(name)]


def tailnet():
    binary = shutil.which("tailscale")
    if not binary and sys.platform == "darwin":
        binary = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    result = read_object([binary or "tailscale", "status", "--json"])
    return result if isinstance(result, dict) else {}


def medium(ip):
    """The local interface, never a Wi-Fi network name or a remote adapter guess."""
    if sys.platform == "darwin":
        raw = read(["/sbin/route", "-n", "get", ip], 2)
        device = re.search(r"interface:\s+(\S+)", raw)
        if device:
            for group in read(["/usr/sbin/networksetup", "-listallhardwareports"], 3).split("\n\n"):
                if "Device: " + device[1] in group.splitlines():
                    if "Wi-Fi" in group:
                        return "wi-fi"
                    if "Ethernet" in group or "LAN" in group:
                        return "ethernet"
    elif sys.platform.startswith("linux"):
        raw = read_object(["ip", "-j", "route", "get", ip])
        if raw:
            device = raw[0].get("dev", "")
            if device.startswith("wl") or (Path("/sys/class/net") / device / "wireless").exists():
                return "wi-fi"
            if device.startswith(("en", "eth")):
                return "ethernet"
    elif os.name == "nt":
        script = ("$a=Find-NetRoute -RemoteIPAddress '" + str(ipaddress.ip_address(ip)) +
                  "' | Select-Object -First 1; (Get-NetAdapter -InterfaceIndex $a.InterfaceIndex).NdisPhysicalMedium")
        result = read(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], 4).strip()
        if result in ("9", "1", "Native802_11", "WirelessLan"):
            return "wi-fi"
        if result in ("14", "802_3"):
            return "ethernet"
    return "unknown"


def classify(ip, tails):
    addr = ipaddress.ip_address(ip)
    peers = (tails.get("Peer") or {}).values()
    peer = next((p for p in peers if ip in (p.get("TailscaleIPs") or [])), None)
    if peer:
        if peer.get("Online") is False or tails.get("BackendState") != "Running":
            return "unreachable"
        if peer.get("CurAddr"):
            return "tailscale-direct"
        if peer.get("PeerRelay") or (peer.get("Relay") and peer.get("Active")):
            return "tailscale-relay"
        return "tailscale"
    if addr in ipaddress.ip_network("100.64.0.0/10") or addr in ipaddress.ip_network("fd7a:115c:a1e0::/48"):
        return "tailscale"
    return "lan" if addr.is_private or addr.is_link_local else "wan"


def route(alias, tails):
    """Resolve only explicitly enrolled SSH aliases. Do not probe additional services."""
    data = read(["ssh", "-G", *SSH_OPTIONS, check_name(alias)])
    conf = dict(line.split(" ", 1) for line in data.splitlines() if " " in line)
    if any(conf.get(k, "none") != "none" for k in ("proxyjump", "proxycommand")):
        return {"kind": "ssh-proxy", "medium": "unknown"}
    try:
        host = conf["hostname"]
        port = int(conf.get("port", "22"))
        start = time.monotonic()
        with socket.create_connection((host, port), timeout=2.5) as conn:
            ip = conn.getpeername()[0]
        ms = round(1000 * (time.monotonic() - start), 1)
    except (KeyError, OSError, ValueError, OverflowError):
        return {"kind": "unreachable", "medium": "unknown"}
    kind = classify(ip, tails)
    outer = ip
    if kind == "tailscale-direct":
        p = next(p for p in tails["Peer"].values() if ip in (p.get("TailscaleIPs") or []))
        try:
            outer = str(ipaddress.ip_address(p["CurAddr"].rsplit(":", 1)[0].strip("[]")))
        except ValueError:
            outer = ip
    return {"kind": kind, "ms": ms, "medium": medium(outer)}


def normalize(session):
    alpha, beta = session.get("alpha", {}), session.get("beta", {})
    issues = []
    skipped = 0
    for ep in (alpha, beta):
        for key in ("scanProblems", "transitionProblems"):
            for issue in ep.get(key) or []:
                path = str(issue.get("path", ""))
                if key == "scanProblems" and set(Path(path).parts) & SKIP:
                    skipped += 1
                else:
                    issues.append(path)
    conflicts = [str(c.get("root") or c.get("path") or ".") for c in session.get("conflicts") or []]
    linked = all(e.get("connected") for e in (alpha, beta))
    state = session.get("status") or "unknown"
    if conflicts or session.get("excludedConflicts"):
        state = "conflict"
    elif issues or session.get("lastError") or any(
        e.get("excludedScanProblems") or e.get("excludedTransitionProblems") for e in (alpha, beta)
    ):
        state = "needs review"
    elif session.get("paused"):
        state = "paused"
    elif not linked:
        state = "disconnected"
    elif state == "watching" and session.get("successfulCycles", 0) > 0:
        state = "current"
    roots = [(e.get("path", ""), tag) for tag, e in (("alpha", alpha), ("beta", beta))
             if e.get("protocol") == "local" and e.get("path")]
    return {"name": session.get("name") or session.get("identifier", "")[:16], "state": state,
            "mode": session.get("mode", "default"), "peer": beta.get("host") or alpha.get("host"),
            "roots": roots, "cycles": session.get("successfulCycles", 0),
            "conflicts": len(conflicts) + int(session.get("excludedConflicts") or 0),
            "paths": (conflicts + issues)[:32], "ignoredCaches": skipped}


def sessions():
    if not shutil.which("mutagen"):
        return {"available": False, "reason": "Mutagen unavailable", "items": []}
    data = read_object(["mutagen", "sync", "list", "--template", "{{json .}}"])
    if not isinstance(data, list):
        return {"available": False, "reason": "Cannot read Mutagen", "items": []}
    return {"available": True, "items": [normalize(s) for s in data]}


def matching(root, report):
    root = root.absolute()
    for item in report["items"]:
        for raw, endpoint in item["roots"]:
            folder = Path(raw).expanduser().absolute()
            if root.is_relative_to(folder) or folder.is_relative_to(root):
                yield item, endpoint


def guard(root, report, config):
    matches = list(matching(root, report))
    required = any(root.is_relative_to(Path(p).expanduser()) for p in config.get("syncRequired", []))
    if not matches and (required or report.get("reason") == "Cannot read Mutagen"):
        return report.get("reason") or "Missing required sync session"
    for item, endpoint in matches:
        if item["state"] != "current":
            return f"Sync {item['name']} • {item['state']}"
        if endpoint == "beta" and item["mode"].startswith("one-way"):
            return "Read-only replica. Submit from the source machine."
    return ""


def create_session(config, project, peer, destination, apply=False):
    """Explicit, per-project opt-in. No process changes existing sessions."""
    project = project.resolve(strict=True)
    if not project.is_dir() or project.parent not in [p.resolve() for p in paths(config)]:
        raise ValueError("Choose a single project beneath a project root")
    if project == Path.home().resolve() or project.name.startswith("."):
        raise ValueError("Hidden directories and home directories are excluded")
    if check_name(peer) not in config.get("peers", []):
        raise ValueError("Enroll the peer first")
    target = Path(destination)
    if not re.fullmatch(r"(/[A-Za-z0-9_ .-]+){3,}", destination) or ".." in target.parts:
        raise ValueError("Choose an absolute remote project directory")
    if target.name != project.name or any(p.startswith(".") for p in target.parts):
        raise ValueError("Remote directory must match the project name")
    report = sessions()
    if not report["available"] or list(matching(project, report)):
        raise ValueError("Check for existing or overlapping sessions before connecting")
    ignored = sorted(SKIP | {"*.key", "*.pem", "*.p8", "*.p12", ".env*", ".ssh",
                             ".aws", ".secrets", ".npmrc", "credentials.json", ".netrc"})
    args = ["mutagen", "sync", "create", "--mode", "two-way-safe", "--ignore-vcs",
            "--no-global-configuration", "--symlink-mode", "portable"]
    for pattern in ignored:
        args.extend(["--ignore", pattern])
    args.extend([str(project), f"{peer}:{destination}"])
    if apply:
        subprocess.run(args, check=True, stdin=subprocess.DEVNULL, timeout=60)
    return {"project": project.name, "peer": peer, "destination": destination,
            "mode": "two-way-safe", "ignore": ignored, "requested": apply}
