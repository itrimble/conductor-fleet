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

from . import accounts, broker, cloud, coordinator, diagnosis, store, wire
from .settings import GIB, home, private

SYSTEMS = {"macos": "Mac", "linux": "Linux", "windows": "Windows"}
ENDED = ("succeeded", "failed", "cancelled", "lost")
# GitHub marks a job it never started the same way as one that failed. Only its message tells them apart.
NEVER_RAN = (("refused", ("spending limit", "account payments have failed")),
             ("no computer", ("not acquired by runner",)))
RETRY_PAUSE = 30  # Seconds for a slow connection to recover.
RETRY = ("refused", "no computer", "waiting", "skipped")


def label(target):
    """GitHub matches a required check by name alone, so never reuse the packaged workflow's name."""
    return f"{SYSTEMS[target]} test (own computer)"


def repository(root):
    url = cloud.git(root, "remote", "get-url", "origin")
    found = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([^/]+/[^/]+?)(?:\.git)?", url)
    if not found or not cloud.REPO.fullmatch(found[1]):
        raise ValueError("Use a project whose origin is a GitHub repository")
    return found[1], url


def persist(call):
    """Try again when the connection drops. An answer from GitHub, even a refusal, is final."""
    for pause in (1, 3, 6, None):
        try:
            return call()
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            text = getattr(error, "stderr", None) or ""
            text = text.decode("utf-8", "replace") if isinstance(text, bytes) else text
            status = re.search(r"HTTP 4\d\d", text)
            if status:
                raise ValueError(f"GitHub refused this request ({status[0]})") from error
            if pause is None:
                raise RuntimeError("Could not reach GitHub. Try again.") from error
            time.sleep(pause)


def github(resource, fields=None):
    exe = accounts.executable("gh")
    if not exe:
        raise ValueError("Install the GitHub CLI")
    cmd = [exe, "api", "--hostname", "github.com", "-H", "Accept: application/vnd.github+json", resource]
    if fields:
        cmd += ["--method", "POST"]
        for key, value in fields.items():
            cmd += ["-f", f"{key}={value}"]
    raw = persist(lambda: subprocess.run(
        cmd, env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=25, check=True))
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


def source(project, url, sha):
    """Copy from the project when it already has the commit. The hash proves the content is the same."""
    try:
        cloud.git(project, "cat-file", "-e", sha + "^{commit}")
    except subprocess.CalledProcessError:
        return url
    return str(project)


def download(root, url, sha):
    persist(lambda: cloud.git(root, "fetch", "-q", "--depth", "1", "--no-tags", url, sha, timeout=300))


def fetch(root, url, sha):
    root.mkdir()
    cloud.git(root, "init", "-q")
    download(root, url, sha)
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
                return {"id": key, "state": job["state"], "host": job.get("host"),
                        "verified": bool(receipt.get("verified")),
                        "exit": receipt.get("exit"), "elapsed": receipt.get("elapsed") or 0}
            unread += 1
        elif time.monotonic() >= until:
            return {"id": key, "state": "unfinished", "waiting": (job or {}).get("reason")}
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
        fetch(root, source(project, url, sha), sha)
        tell("pending", "Waiting for one of the owner's computers")
        finished = False
        why, attempts = None, 1
        try:
            done = execute(config, root, spec, wait, origin)
            while judge(done, intact(root, sha))[0] == "failure":
                why = diagnosis.explain(config, done["id"], done.get("host"))
                # The model may ask for one more run. Only that run's own receipt can pass.
                if attempts == 2 or not why or why["cause"] != "download":
                    break
                time.sleep(RETRY_PAUSE)
                done, why, attempts = execute(config, root, spec, wait, origin), None, 2
        except Exception:
            finished = True
            tell("error", "The job could not be started or followed")
            raise
        finished = done["state"] != "unfinished"
        state, text = judge(done, intact(root, sha))
        if finished:
            tell(state, text)
        return {"pull": number, "commit": sha, "state": state, "summary": text, "reported": report,
                "job": done["id"], "waiting": done.get("waiting"), "why": why, "attempts": attempts}
    finally:
        # A job that is still going may not have copied its source yet.
        if finished:
            shutil.rmtree(work, ignore_errors=True)


def diagnose(name, sha):
    """Why each GitHub check on this commit has the result it has."""
    rows = []
    for item in github(f"repos/{name}/commits/{sha}/check-runs?per_page=100")["check_runs"]:
        ended, kind = item.get("conclusion"), "failed"
        if item.get("status") != "completed":
            kind = "waiting"
        elif ended in ("success", "neutral"):
            kind = "passed"
        elif ended == "skipped":
            kind = "skipped"
        else:
            notes = github(f"repos/{name}/check-runs/{int(item['id'])}/annotations")
            text = " ".join(str(n.get("message") or "") for n in notes).casefold()
            # An unknown reason stays a failure, so a new message can never hide one.
            kind = next((k for k, marks in NEVER_RAN if any(m in text for m in marks)),
                        "cancelled" if ended == "cancelled" else "failed")
        rows.append({"check": item["name"], "kind": kind})
    return rows


def unblock(config, project, number, report=False, host=None, wait=3600, origin=None):
    """Run the checks GitHub never ran, using commands the owner approved in Conductor's settings."""
    name, _ = repository(project)
    rows = diagnose(name, approved_commit(name, number))
    recipes = (config.get("ownChecks") or {}).get(name) or {}
    results = []
    for row in rows:
        recipe = recipes.get(row["check"])
        if row["kind"] in RETRY and recipe:
            done = run(config, project, number, recipe["argv"], report=report, target=recipe.get("os", "macos"),
                       requires=recipe.get("requires", ()), host=host or recipe.get("host"),
                       memory=recipe.get("memory", 4), disk=recipe.get("disk", 5), wait=wait, origin=origin)
            results.append({"check": row["check"], **done})
    failed = [r["check"] for r in rows if r["kind"] in ("failed", "cancelled")]
    missing = [r["check"] for r in rows if r["kind"] in RETRY and r["check"] not in recipes]
    states = {r["state"] for r in results}
    state = ("failure" if failed or states & {"failure", "error"} else
             "pending" if missing or "pending" in states or not rows else "success")
    return {"pull": number, "state": state, "github": rows, "ran": results, "failed": failed, "noRecipe": missing}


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
    cmd.add_argument("--blocked", action="store_true",
                     help="Run the approved commands for checks GitHub refused, skipped or never started")
    cmd.add_argument("argv", nargs="*", help="Test command, after --. Without one, say why each check is red.")


def command(args, config):
    project = args.project.resolve(strict=True)
    if args.blocked:
        if args.argv:
            raise ValueError("Use --blocked without a command. It runs the ones approved in the settings.")
        return unblock(config, project, args.number, args.report, args.host, args.wait, args.agent)
    if not args.argv:
        name, _ = repository(project)
        rows = diagnose(name, approved_commit(name, args.number))
        good = rows and all(r["kind"] == "passed" for r in rows)
        return {"pull": args.number, "state": "success" if good else "pending", "github": rows}
    return run(config, project, args.number, args.argv, report=args.report,
               target=args.os, requires=args.requires, host=args.host, memory=args.memory, disk=args.disk,
               wait=args.wait, origin=args.agent)
