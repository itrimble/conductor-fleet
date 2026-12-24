"""Optional provider fallback for an explicitly approved project and task.

The external service already has its checkout. No local files, environment
variables, remote URLs, AI output or command lines are passed as task input.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from . import accounts, observation, placement, retention, store
from .settings import check_name, home, load, private, put_json

PROVIDERS = ("gh", "codex")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,80}\Z")
SHA = re.compile(r"[a-f0-9]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
ERRORS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)


def fingerprint(spec):
    return hashlib.sha256(store.encode(spec).encode()).hexdigest()


def validate(policy):
    if (policy.get("provider") not in PROVIDERS or policy.get("enabled") is not True
            or not REPO.fullmatch(policy.get("repository", ""))
            or not SHA.fullmatch(policy.get("commit", ""))
            or not ID.fullmatch(policy.get("ref", "")) or ".." in policy["ref"]
            or not re.fullmatch(r"[a-f0-9]{64}", policy.get("taskDigest", ""))
            or type(policy.get("dailyLimit")) is not int or not 1 <= policy["dailyLimit"] <= 20
            or not Path(policy.get("project", "")).expanduser().is_absolute()):
        raise ValueError("Review the project, provider, ref, task and daily limit")
    if policy["provider"] == "gh":
        if (not ID.fullmatch(policy.get("workflow", "")) or ".." in policy["workflow"]
                or not policy["workflow"].endswith((".yml", ".yaml"))):
            raise ValueError("Approve one workflow file")
    elif (not ID.fullmatch(policy.get("environment", "")) or
          not isinstance(policy.get("instruction"), str) or not 1 <= len(policy["instruction"]) <= 1500
          or "\x00" in policy["instruction"]):
        raise ValueError("Approve one saved environment and fixed instruction")
    return policy


def git(root, *args, timeout=14):
    # Never run a project-defined status helper.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false",
                           "-c", "core.hooksPath=" + os.devnull, *args],
                          capture_output=True, check=True, env=env, stdin=subprocess.DEVNULL,
                          timeout=timeout, text=True).stdout.strip()


def checkout(root, policy):
    if (root != Path(policy["project"]).expanduser() or root != root.resolve(strict=True)
            or git(root, "rev-parse", "--show-toplevel") != str(root)
            or git(root, "rev-parse", "HEAD") != policy["commit"]
            or git(root, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")):
        raise ValueError("Cloud work requires a clean approved checkout at the approved commit")
    repo = policy["repository"]
    if git(root, "remote", "get-url", "origin") not in {
            prefix + repo + suffix for prefix in ("https://github.com/", "git@github.com:")
            for suffix in ("", ".git")}:
        raise ValueError("The local and remote project identities differ")


def github(resource, ref=None):
    exe = accounts.executable("gh")
    if not exe:
        raise ValueError("Install the GitHub CLI")
    cmd = [exe, "api", "--hostname", "github.com", "-H", "Accept: application/vnd.github+json",
           "-H", "X-GitHub-Api-Version: 2026-03-10", resource]
    if ref:
        cmd.extend(["--method", "POST", "-f", "ref=" + ref])
    with tempfile.TemporaryDirectory() as work:
        raw = subprocess.run(cmd, cwd=work, env={**os.environ, "GH_HOST":"github.com", "GH_PROMPT_DISABLED":"1",
                             "GH_NO_UPDATE_NOTIFIER":"1"}, stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=25, check=True)
    return json.loads(raw.stdout)


def verify_remote(policy):
    repo = "repos/" + policy["repository"]
    target = github(repo)
    if target.get("visibility") != "public" or target.get("full_name") != policy["repository"]:
        raise ValueError("This integration accepts public repositories only")
    ref = github(repo + "/commits/" + policy["ref"])
    if ref.get("sha") != policy["commit"]:
        raise ValueError("The approved ref has moved")
    if policy["provider"] == "gh":
        workflow = github(repo + "/actions/workflows/" + policy["workflow"])
        if (workflow.get("state") != "active" or
                workflow.get("path") != ".github/workflows/" + policy["workflow"]):
            raise ValueError("Expected an active approved workflow")


def available(policy):
    access = accounts.probe(policy["provider"], True)
    if access.get("signedIn") is not True:
        raise ValueError("Provider sign-in unavailable")
    if policy["provider"] == "codex":
        if (access.get("account") != "ChatGPT" or not access.get("limits")
                or any(row["used"] >= 90 for row in access["limits"])):
            raise ValueError("Missing account limits or too little coding quota")
        if accounts.probe("gh", True).get("signedIn") is not True:
            raise ValueError("GitHub access is required to verify the public ref")
    verify_remote(policy)


def dispatch(policy):
    if policy["provider"] == "gh":
        dest = "repos/" + policy["repository"] + "/actions/workflows/" + policy["workflow"] + "/dispatches"
        raw = github(dest, ref=policy["ref"])
        run = raw["workflow_run_id"]
        if type(run) is not int or run <= 0:
            raise ValueError("No confirmed run identifier")
        return {"state": "submitted", "run": run}
    binary = accounts.executable("codex")
    if not binary:
        raise ValueError("The approved client is missing")
    # No local repository, no untrusted prompt and no API-key fallback.
    env = {k: os.environ[k] for k in ("HOME","CODEX_HOME","USERPROFILE","LOCALAPPDATA","APPDATA",
                                     "PATH","SystemRoot","SYSTEMROOT","TMP","TEMP","TMPDIR","LANG") if k in os.environ}
    with tempfile.TemporaryDirectory() as work:
        result = subprocess.run([binary, "exec", "--cloud", "--env", policy["environment"], "--json",
                                 "--ignore-user-config", "--skip-git-repo-check", "-"], cwd=work, env=env,
                                input=policy["instruction"].encode(), capture_output=True, timeout=1800)
        for raw in result.stdout.splitlines():
            event = json.loads(raw)
            if (event.get("type") == "thread.started" and ID.fullmatch(event.get("thread_id", ""))):
                return {"state": "submitted", "thread": event["thread_id"]}
    raise ValueError("No confirmed cloud thread. Review the provider before retrying.")


def capacity(config, root, spec, view):
    if (not view.get("connected") or not view.get("hosts") or time.time()-view.get("at", 0) > 60
            or time.time() - (view.get("inventoryAt") or 0) > 90 or view.get("unavailable")):
        raise ValueError("Cloud decisions need a live fleet reading")
    if observation.guard_all(config, root):
        raise ValueError("Resolve project sync before considering a provider")
    if any(j["state"] not in store.FINAL and j["project"].casefold() == root.name.casefold()
           for j in view["tasks"]):
        raise ValueError("This project already has work in the fleet")
    if any(h.get("online") and (h.get("stale") or time.time()-h.get("at",0) > 45) for h in view["hosts"]):
        raise ValueError("Refresh the machine readings first")
    # Offline or unavailable telemetry alone never sends work outside the fleet.
    if not any(h.get("online") for h in view["hosts"]):
        raise ValueError("No machine is reporting")
    decision = placement.decide(view["hosts"], spec)
    if decision["selected"] is not None:
        return False
    capable = [h for h in view["hosts"] if spec["os"] in ("any", h.get("os")) and not h.get("paused")]
    if capable and not any(h.get("online") for h in capable):
        raise ValueError("The required machines are offline")
    return True

def records():
    items = []
    for file in (home() / "cloud").glob("*.json"):
        try:
            row = retention.read(file)
            items.append({k: row[k] for k in ("id","provider","profile","at","state","run","commit") if k in row})
        except ERRORS:
            continue
    return sorted(items, key=lambda item: item.get("at", 0), reverse=True)


def candidate(config, root, spec, profile, preview=False):
    """Called once before queueing. An ambiguous cloud result never falls back to a second launch."""
    digest = fingerprint(spec)
    if preview:
        result = {"taskDigest": digest, "project": str(root), "dispatch": False}
        if not profile:
            return result
    if not config.get("discoverPlans"):
        raise ValueError("Enable account discovery before using a provider")
    check_name(profile)
    if any(spec.get(k) for k in ("pin", "after", "writer")):
        raise ValueError("Pinned, dependent or exclusive work must stay in the fleet")
    policy = validate(config.get("cloudProfiles", {}).get(profile) or {})
    if digest != policy["taskDigest"]:
        raise ValueError("The approved task is different")
    checkout(root, policy)
    identity = fingerprint([str(root), policy["commit"], digest])[:24]
    record = home() / "cloud" / (identity + ".json")
    if record.exists():
        prior = retention.read(record)
        if prior.get("id") != identity:
            raise ValueError("Review the existing cloud receipt")
        return prior
    blocked = capacity(config, root, spec, observation.snapshot(config))
    if preview:
        return {**result, "wouldUse": policy["provider"] if blocked else "fleet", "commit": policy["commit"]}
    if not blocked:
        return None
    available(policy)
    # Acquire only a private admission lock. Never hold a scheduler transaction or a network lease.
    with retention.locked(private(home() / "cloud") / "admission.lock", create=True):
        if record.exists():
            return retention.read(record)
        recent = [r for r in records() if r["profile"] == profile and time.time() - r["at"] < 86400]
        if len(recent) >= policy["dailyLimit"]:
            raise ValueError("Cloud profile is at its rolling 24-hour limit")
        if load() != config:
            raise ValueError("Settings changed while verifying")
        checkout(root, policy)
        if not capacity(config, root, spec, observation.snapshot(config)):
            return None
        data = {"id": identity, "profile": profile, "provider": policy["provider"], "commit": policy["commit"],
                "state": "uncertain", "at": time.time()}
        put_json(record, data)
        if retention.read(record) != data:
            raise ValueError("No reliable dispatch record")
    try:
        details = dispatch(policy)
    except ERRORS:
        return data
    data.update(details)
    put_json(record, data)
    return data


def reconcile(config, key):
    if not re.fullmatch(r"[0-9a-f]{24}", key):
        raise ValueError("Choose a cloud receipt")
    path = home() / "cloud" / (key + ".json")
    data = retention.read(path)
    if data.get("id") != key or data.get("provider") != "gh" or not data.get("run"):
        raise ValueError("Review this handoff in the provider before submitting anything else")
    policy = validate(config.get("cloudProfiles", {}).get(data["profile"]) or {})
    raw = github(f"repos/{policy['repository']}/actions/runs/{int(data['run'])}")
    if (raw.get("id") != data["run"] or raw.get("head_sha") != data["commit"] or
            raw.get("path") != ".github/workflows/" + policy["workflow"] or raw.get("event") != "workflow_dispatch"):
        raise ValueError("Remote run identity does not match the local handoff")
    status = raw.get("status")
    if status == "completed":
        data["state"] = "succeeded" if raw.get("conclusion") == "success" else "unsuccessful"
    elif status in ("queued","waiting","in_progress","pending"):
        data["state"] = status
    else:
        data["state"] = "uncertain"
    data["checked"] = time.time()
    put_json(path, data)
    return data
