"""Discover coding plans through their public status commands, without opening credential files."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time

from . import __version__
from .settings import home, private, put_json

KNOWN = {"codex": "Codex", "claude": "Claude Code", "gh": "GitHub Actions",
         "cursor-agent": "Cursor", "grok": "Grok", "opencode": "OpenCode", "qwen": "Qwen Code"}
PLANS = {"max": "Max", "team": "Team", "pro": "Pro", "plus": "Plus", "free": "Free",
         "business": "Business", "enterprise": "Enterprise", "edu": "Edu", "go": "Go",
         "prolite": "Pro Lite", "pro_lite": "Pro Lite", "pro5x": "Pro 5x", "pro20x": "Pro 20x"}
ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, subprocess.SubprocessError)


def plan(value):
    return PLANS.get(str(value).lower())


def executable(key):
    path = shutil.which(key) if key in KNOWN else None
    if not path or not Path(path).is_absolute():
        return None
    candidate = Path(path)
    # Never start a command supplied by the current project or a search path of ".".
    if Path.cwd() != Path.home() and candidate.resolve().is_relative_to(Path.cwd()) and Path.cwd().parent != Path.cwd():
        return None
    return str(candidate)


def limits(data):
    row = (data.get("rateLimitsByLimitId") or {}).get("codex") or data.get("rateLimits") or {}
    output = []
    for name in ("primary", "secondary"):
        window = row.get(name) or {}
        used = window.get("usedPercent")
        if type(used) not in (float, int) or not 0 <= used <= 100:
            continue
        length, reset = window.get("windowDurationMins"), window.get("resetsAt")
        output.append({"used": round(used, 2), "minutes": length if type(length) is int else None,
                       "reset": reset if type(reset) is int else None})
    return output


def codex(exe, cwd):
    """One stdio client. No thread, conversation or forced token refresh."""
    with subprocess.Popen([exe, "app-server", "--listen", "stdio://"], cwd=cwd, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        timer = threading.Timer(12, child.kill)
        timer.daemon = True
        timer.start()
        try:
            def call(method, index, params=None):
                request = {"method": method}
                if index is not None:
                    request["id"] = index
                if params is not None:
                    request["params"] = params
                child.stdin.write((json.dumps(request) + "\n").encode())
                child.stdin.flush()
                if index is None:
                    return
                for _ in range(100):
                    line = child.stdout.readline(1024*1024)
                    if not line:
                        break
                    packet = json.loads(line)
                    if packet.get("id") == index:
                        return packet["result"]
                raise ValueError("Account status unavailable")

            call("initialize", 0, {"clientInfo": {"name": "conductor_fleet", "title": "Conductor",
                                                  "version": __version__}})
            call("initialized", None)
            account = call("account/read", 1, {"refreshToken": False}).get("account") or {}
            chat = account.get("type") in ("chatgpt", "chatgptAuthTokens")
            state = {"signedIn": bool(account), "account": "ChatGPT" if chat else
                     "Other" if account else None, "plan": plan(account.get("planType")), "limits": []}
            if chat:
                try:
                    state["limits"] = limits(call("account/rateLimits/read", 2))
                except ERRORS:
                    pass
            return state
        finally:
            try:
                child.stdin.close()
                child.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                child.kill()
                child.wait(timeout=3)
            finally:
                timer.cancel()


def auth(tool, exe, cwd):
    if tool == "codex":
        return codex(exe, cwd)
    args = {"claude": ["auth", "status", "--json"], "gh": ["auth", "status", "--hostname", "github.com"]}
    if tool not in args:
        return {}
    result = subprocess.run([exe, *args[tool]], stdin=subprocess.DEVNULL, capture_output=True, cwd=cwd,
                            timeout=12, env={**os.environ, "GH_PROMPT_DISABLED": "1",
                                             "GH_NO_UPDATE_NOTIFIER": "1", "DISABLE_AUTOUPDATER": "1"})
    if tool == "gh":
        return {"signedIn": result.returncode == 0}
    raw = json.loads(result.stdout)
    return {"signedIn": result.returncode == 0 and raw.get("loggedIn") is True,
            "plan": plan(raw.get("subscriptionType")), "account": "Claude" if raw.get("authMethod") == "claude.ai"
            else "Other" if raw.get("loggedIn") else None}


def probe(key, verify=False):
    binary = executable(key)
    row = {"id": key, "name": KNOWN[key], "installed": bool(binary), "signedIn": None,
           "plan": None, "limits": [], "at": time.time()}
    if verify and binary and key in ("codex", "claude", "gh"):
        try:
            with tempfile.TemporaryDirectory() as temp:
                row.update(auth(key, binary, temp))
        except ERRORS:
            row["unavailable"] = True
    return row


def scan(config, refresh=False):
    """An installed CLI is never evidence of an entitlement or permission to spend."""
    opted = config.get("discoverPlans") is True
    file = home() / "plans.json"
    if not opted:
        return [probe(k) for k in KNOWN] if refresh else []
    if not refresh:
        if not file.is_file() or file.is_symlink() or file.stat().st_size > 32000:
            return []
        try:
            data = json.loads(file.read_bytes())
            return [row for row in data if row["id"] in KNOWN and 0 <= time.time()-row["at"] < 86400]
        except ERRORS:
            return []
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda tool: probe(tool, True), KNOWN))
    private(home())
    if config.get("discoverPlans") is True:
        put_json(file, rows)
    return rows

def consent(config, enabled):
    from . import retention
    from .settings import load
    if type(enabled) is not bool:
        raise ValueError("Expected a yes or no preference")
    with retention.locked(private(home()) / "settings.lock", create=True):
        current = load()
        if current != config:
            raise ValueError("Settings changed. Reopen the application.")
        if (home() / "settings.json").exists():
            put_json(home() / "backups" / f"settings-{time.time_ns()}.json", current)
        put_json(home() / "settings.json", {**current, "discoverPlans": enabled})
        config["discoverPlans"] = enabled
        if not enabled:
            put_json(home() / "plans.json", [])
    return {"enabled": enabled}
