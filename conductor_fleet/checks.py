"""Test a pull request on a computer the owner manages and report the result to GitHub.

The owner submits the work, so GitHub never sends any to the computer. Only
branches of the same repository are accepted, because testing a fork means
running code from someone the owner has not chosen to trust.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from . import accounts, broker, cloud, coordinator, store, wire
from .settings import GIB, home, private

SYSTEMS = {"macos": "Mac", "linux": "Linux", "windows": "Windows"}
ENDED = ("succeeded", "failed", "cancelled", "lost")


def label(target):
    """GitHub matches a required check by name alone, so never reuse the packaged workflow's name."""
    return f"{SYSTEMS[target]} test (own computer)"


def repository(root):
    url = cloud.git(root, "remote", "get-url", "origin")
    found = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([^/]+/[^/]+?)(?:\.git)?", url)
    if not found or not cloud.REPO.fullmatch(found[1]):
        raise ValueError("Use a project whose origin is a GitHub repository")
    return found[1], url


def github(resource, fields=None):
    exe = accounts.executable("gh")
    if not exe:
        raise ValueError("Install the GitHub CLI")
    cmd = [exe, "api", "--hostname", "github.com", "-H", "Accept: application/vnd.github+json", resource]
    if fields:
        cmd += ["--method", "POST"]
        for key, value in fields.items():
            cmd += ["-f", f"{key}={value}"]
    raw = subprocess.run(cmd, env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=25, check=True)
    return json.loads(raw.stdout)


def approved_commit(name, number):
    pull = github(f"repos/{name}/pulls/{number}")
    head = pull.get("head") or {}
    ours = [((side or {}).get("repo") or {}).get("full_name") for side in (head, pull.get("base"))]
    if ours != [name, name]:
        raise ValueError("This pull request comes from a fork. Its code will not run on your computers.")
    if pull.get("state") != "open":
        raise ValueError("Choose an open pull request")
    if not cloud.SHA.fullmatch(head.get("sha") or ""):
        raise ValueError("GitHub did not name a commit")
    return head["sha"]


def intact(root, sha):
    return (cloud.git(root, "rev-parse", "HEAD") == sha
            and not cloud.git(root, "status", "--porcelain", "--untracked-files=no"))


def fetch(root, url, sha):
    root.mkdir()
    cloud.git(root, "init", "-q")
    cloud.git(root, "fetch", "-q", "--depth", "1", "--no-tags", url, sha, timeout=300)
    cloud.git(root, "checkout", "-q", "--detach", sha, timeout=120)
    if not intact(root, sha):
        raise ValueError("The downloaded source does not match the pull request")


def execute(config, root, spec, wait, origin=None):
    """Run one job. "unfinished" means it was still going when the wait ran out."""
    if config.get("backend") != "buildctl":
        with closing(store.connect()) as db:
            key = coordinator.submit(db, config, root, spec)
            coordinator.drain(config, only=[key])
            state, receipt = store.task(db, key)["state"], store.get_receipt(db, key) or {}
        if state not in ENDED:
            return {"id": key, "state": "unfinished"}
        # The queue records success only after it has checked the worker's receipt.
        return {"id": key, "state": state, "verified": bool(receipt), "exit": receipt.get("exit"),
                "elapsed": receipt.get("elapsed") or 0}
    until = time.monotonic() + wait
    key = broker.invoke(config, root, spec, origin, wait=wait)["id"]
    unread = 0
    while True:
        try:
            job = next((j for j in broker.status(config, 10)["jobs"] if j.get("id") == key), None)
        except (OSError, ValueError, RuntimeError):
            job = None
        if job and job.get("state") in ENDED:
            receipt = broker.receipt_summary(config, job)
            # Results can arrive a moment after the job is marked finished.
            if receipt or job["state"] in ("cancelled", "lost") or unread >= 5:
                receipt = receipt or {}
                return {"id": key, "state": job["state"], "verified": bool(receipt.get("verified")),
                        "exit": receipt.get("exit"), "elapsed": receipt.get("elapsed") or 0}
            unread += 1
        elif time.monotonic() > until:
            return {"id": key, "state": "unfinished"}
        time.sleep(5)


def judge(done, unchanged):
    """The state GitHub should show and a sentence that names nothing private."""
    if done["state"] == "unfinished":
        return "pending", "Still running when Conductor stopped waiting"
    took = f"{int(done['elapsed']) // 60}m {int(done['elapsed']) % 60}s"
    if done["state"] not in ("succeeded", "failed"):
        return "error", "The job did not finish"
    if not done["verified"]:
        return "error", "The job ended but its receipt could not be verified"
    if not unchanged:
        return "error", "The source changed while the job ran"
    if done["state"] == "succeeded" and done["exit"] == 0:
        return "success", f"Passed on the owner's computer in {took}"
    return "failure", f"Failed on the owner's computer after {took}"


def run(config, project, number, argv, report=False, target="macos", requires=(), host=None,
        memory=4, disk=5, wait=3600, origin=None):
    if number < 1 or wait < 1:
        raise ValueError("Use a pull request number and a positive wait")
    spec = dict(step="Pull request check", os=target, memory=int(memory * GIB), disk=int(disk * GIB),
                timeout=min(wait, 86400), requires=list(requires), outputs=[], pin=host, after=[],
                writer=False, argv=list(argv))
    wire.validate_spec(spec)
    name, url = repository(project)
    sha = approved_commit(name, number)

    def tell(state, text):
        if report:
            github(f"repos/{name}/statuses/{sha}",
                   {"state": state, "context": label(target), "description": text})

    work = Path(tempfile.mkdtemp(prefix="check-", dir=private(home())))
    finished = True
    try:
        root = work / name.split("/")[1]
        fetch(root, url, sha)
        tell("pending", "Waiting for one of the owner's computers")
        finished = False
        try:
            done = execute(config, root, spec, wait, origin)
        except Exception:
            finished = True
            tell("error", "The job could not be started or followed")
            raise
        finished = done["state"] != "unfinished"
        state, text = judge(done, intact(root, sha))
        if finished:
            tell(state, text)
        return {"pull": number, "commit": sha, "state": state, "summary": text, "reported": report,
                "job": done["id"]}
    finally:
        # A job that is still going may not have copied its source yet.
        if finished:
            shutil.rmtree(work, ignore_errors=True)


def add(commands):
    cmd = commands.add_parser("check", help="Test a pull request from your own repository on your own computers")
    cmd.add_argument("number", type=int, help="Pull request number")
    cmd.add_argument("--project", default=Path.cwd(), type=Path)
    cmd.add_argument("--os", default="macos", choices=list(SYSTEMS))
    cmd.add_argument("--requires", action="append", default=[])
    cmd.add_argument("--host")
    cmd.add_argument("--memory", type=float, default=4, help="GiB of RAM")
    cmd.add_argument("--disk", type=float, default=5, help="GiB of working space")
    cmd.add_argument("--wait", type=int, default=3600, help="Seconds to wait for the job")
    cmd.add_argument("--agent")
    cmd.add_argument("--report", action="store_true",
                     help="Show the result on the pull request. Without it nothing is sent to GitHub.")
    cmd.add_argument("argv", nargs="+", help="Test command, after --")


def command(args, config):
    return run(config, args.project.resolve(strict=True), args.number, args.argv, report=args.report,
               target=args.os, requires=args.requires, host=args.host, memory=args.memory, disk=args.disk,
               wait=args.wait, origin=args.agent)
