"""One entry point for desktop, terminal, editor, and SSH use."""
import argparse
from contextlib import closing
import json
import math
import re
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from . import __version__, broker, checks, connections, coordinator, editor, observation
from . import planning, probes, projects, storage, store, wire, worker
from .settings import GIB, home, load, paths, private, put_json, system


def _public(value):
    """Drop the planner key before anything is printed."""
    if isinstance(value, dict):
        shown = {}
        for key, item in value.items():
            shown[key] = "set" if key == "plannerToken" and item else _public(item)
        return shown
    if isinstance(value, list):
        return [_public(item) for item in value]
    return value


def show(value):
    print(json.dumps(_public(value), indent=2, ensure_ascii=True, allow_nan=False))


def parser():
    root = argparse.ArgumentParser(prog="conductor", description="Schedule work across your machines.")
    root.add_argument("--version", action="version", version=f"Conductor {__version__}")
    commands = root.add_subparsers(dest="action")
    for name, desc in [
        ("status", "Read the live fleet and queue"), ("inventory", "Read the local inventory"),
        ("projects", "Discover local projects"), ("storage", "Inspect working and archive volumes"),
        ("network", "Show routes and sync state"), ("models", "Inspect the local model router"),
        ("mcp", "Read-only editor tools over stdio"), ("peer", "Handle one trusted SSH request"),
        ("self-test", "Check application resources without changing your queue")]:
        operation = commands.add_parser(name, help=desc)
        if name == "mcp":
            operation.add_argument("--editor", help="Report this editor while connected")
            operation.add_argument("--project", type=Path, help="Project to associate with the editor")
    ui = commands.add_parser("open", help="Open the live desktop")
    ui.add_argument("--project", type=Path)
    ui.add_argument("--smoke-window", action="store_true", help=argparse.SUPPRESS)
    ui.add_argument("--no-window", action="store_true", help="Print a private loopback URL")
    ui.add_argument("--privacy", action="store_true", help="Mask device and project identifiers")
    ui.add_argument("--once", action="store_true", help=argparse.SUPPRESS)
    init = commands.add_parser("setup", help="Connect an existing installation or start a new fleet")
    init.add_argument("--name")
    init.add_argument("--broker", type=Path)
    init.add_argument("--peer", action="append")
    init.add_argument("--broker-peer", help="Reuse an enrolled broker's private SSH connection on Unix")
    init.add_argument("--accept-jobs", action="store_true")
    init.add_argument("--scratch", type=Path)
    init.add_argument("--archive", type=Path)
    init.add_argument("--root", type=Path, action="append")
    init.add_argument("--router")
    init.add_argument("--advise", action=argparse.BooleanOptionalAction, default=None,
                      help="Ask a resident local model for a scheduling preference")
    init.add_argument("--apply", action="store_true", help="Save the previewed settings")
    cmd = commands.add_parser("run", help="Submit one command for a trusted project")
    cmd.add_argument("--project", default=Path.cwd(), type=Path)
    cmd.add_argument("--step", default="Check")
    cmd.add_argument("--save-as", help="Approve a local task for the desktop and exit without running it")
    commands.add_parser("saved", help="List approved desktop tasks without their arguments")
    cmd.add_argument("--agent")
    cmd.add_argument("--id")
    cmd.add_argument("--os", default="any", choices=["any", "linux", "macos", "windows"])
    cmd.add_argument("--requires", action="append", default=[])
    cmd.add_argument("--min-macos", help="Oldest macOS the outputs must open on. The job fails if they need a newer one.")
    cmd.add_argument("--host")
    cmd.add_argument("--include", action="append", default=[])
    cmd.add_argument("--memory", type=float, default=None,
                     help="Expected GiB of RAM. With the existing broker, measured past runs outrank it.")
    cmd.add_argument("--memory-exact", action="store_true", help="Use --memory as given")
    cmd.add_argument("--disk", type=float, default=5, help="GiB of working space")
    cmd.add_argument("--timeout", type=int, default=None, help="Native worker time limit in seconds")
    cmd.add_argument("--output", action="append", default=[])
    cmd.add_argument("--after", action="append", default=[])
    cmd.add_argument("--exclusive", action="store_true", help="Serialize access to the checkout")
    cmd.add_argument("--overflow", help="Allow a matching preapproved cloud profile if all local workers are blocked")
    cmd.add_argument("--preview", action="store_true", help="Read a task digest or preview cloud placement")
    cloud = commands.add_parser("cloud", help="Inspect provider receipts")
    cloud.add_argument("--refresh", metavar="RECEIPT", help="Verify one GitHub Actions run")
    cmd.add_argument("--queue", action="store_true", help="Queue only. The app or drain will pick it up.")
    cmd.add_argument("argv", nargs=argparse.REMAINDER)
    checks.add(commands)
    drain = commands.add_parser("drain", help="Work through the saved queue")
    drain.add_argument("--once", action="store_true")
    plan = commands.add_parser("plan", help="Preview a plan. Never starts a task.")
    plan.add_argument("brief")
    plan.add_argument("--project", type=Path, default=Path.cwd())
    plan.add_argument("--ask", action="store_true", help="Ask a running loopback model to decompose the task")
    plan.add_argument("--score", action="store_true", help="Use the optional CPU classifier")
    plan.add_argument("--file", action="append", default=[])
    plan.add_argument("--check")
    plan.add_argument("--author", choices=["LOCAL", "CLAUDE", "CODEX"])
    for key in ("explain", "receipt", "reconcile", "cancel"):
        commands.add_parser(key).add_argument("id")
    sync = commands.add_parser("sync", help="Preview or create a project-scoped two-way-safe session")
    sync.add_argument("project", type=Path)
    sync.add_argument("peer")
    sync.add_argument("destination")
    sync.add_argument("--apply", action="store_true")
    commands.add_parser("editors", help="List local editor connection settings")
    connect = commands.add_parser("connect-editor", help="Preview or change a local editor connection")
    connect.add_argument("name", choices=("codex", "claude", "cursor", "opencode", "vscode"))
    connect.add_argument("--remove", action="store_true", help="Remove only this installation’s connection")
    connect.add_argument("--apply", action="store_true", help="Save the change to existing editor settings")
    pulse = commands.add_parser("editor", help="Report a participating editor without its prompts")
    pulse.add_argument("name")
    pulse.add_argument("project", type=Path)
    save = commands.add_parser("archive", help="Archive a designated file and verify the stored bytes")
    save.add_argument("path", type=Path)
    save.add_argument("--volume", default="Archive")
    save.add_argument("--sha256")
    restore = commands.add_parser("restore", help="Restore a verified archive object to a new path")
    restore.add_argument("digest")
    restore.add_argument("destination", type=Path)
    measure = commands.add_parser("estimate", help="Check a folder’s disk use and likely free space without moving it")
    measure.add_argument("path", type=Path)
    prepare = commands.add_parser("prepare", help="Forecast storage needs and review eligible copies")
    prepare.add_argument("--apply", action="store_true")
    commands.add_parser("moves", help="List verified local moves and restore keys")
    original = commands.add_parser("restore-folder", help="Bring a linked build back to its original drive")
    original.add_argument("key")
    recover = commands.add_parser("restore-job", help="Restore an archived result to a new folder")
    recover.add_argument("id")
    recover.add_argument("destination", type=Path)
    manage = commands.add_parser("manage-folder", help="Register a specific disposable build folder on macOS")
    manage.add_argument("path", type=Path)
    manage.add_argument("--volume", required=True)
    manage.add_argument("--apply", action="store_true")
    commands.add_parser("install-model", help="Fetch the pinned optional CPU decision weights")
    account = commands.add_parser("accounts", help="Check installed coding tools and optional account limits")
    account.add_argument("--discover", action=argparse.BooleanOptionalAction, default=None,
                         help="Remember consent to check sign-in, plan and quota through installed CLIs")
    account.add_argument("--refresh", action="store_true", help="Ask installed tools for a fresh reading")
    upgrade = commands.add_parser("upgrade", help="Check, install or roll back a release")
    upgrade.add_argument("--apply", action="store_true")
    upgrade.add_argument("--rollback", action="store_true")
    upgrade.add_argument("--manifest", type=Path)
    return root


def setup(args, config):
    from .settings import check_name
    updated = {**config}
    if args.name:
        updated["name"] = check_name(args.name)
    if args.root:
        updated["roots"] = [str(path.resolve(strict=True)) for path in args.root]
    if args.broker:
        path = args.broker.resolve(strict=True)
        if not path.is_file():
            raise ValueError("Choose the installed broker")
        updated.update(backend="buildctl", buildctl=str(path))
    if args.broker_peer:
        alias = check_name(args.broker_peer)
        if (updated.get("backend") != "buildctl" or os.name != "posix" or alias == updated["name"]
                or alias not in updated.get("inventoryPeers", [])):
            raise ValueError("Choose a remote inventory peer for the existing broker on Unix")
        updated["brokerPeer"] = alias
        connections.multiplex(alias, updated)
    if args.peer:
        updated["peers"] = sorted(set(updated.get("peers", [])) | {check_name(p) for p in args.peer})
    if updated["name"] in updated["peers"]:
        raise ValueError("Do not include this computer as a remote peer")
    if args.accept_jobs:
        updated["acceptJobs"] = True
    if args.router:
        planning.local_call(args.router, "/health")
        updated["router"] = args.router
    if args.advise is not None:
        if args.advise and not updated.get("router"):
            raise ValueError("Configure a loopback router first")
        updated["advise"] = args.advise
    for role, path in (("scratch", args.scratch), ("archive", args.archive)):
        if path:
            item = {"name": role.title(), "role": role, "path": str(path.resolve(strict=True))}
            storage.measure(item)
            updated["volumes"] = [v for v in updated.get("volumes", []) if v["name"] != item["name"]] + [item]
    if args.apply:
        dest = private(home()) / "settings.json"
        if dest.exists():
            put_json(home() / "backups" / f"settings-{time.time_ns()}.json", json.loads(dest.read_bytes()))
        put_json(dest, updated)
    show({"saved": args.apply, "settings": updated})


def run(args, config):
    if args.memory_exact and args.memory is None:
        raise ValueError("State --memory with --memory-exact")
    sized = config.get("backend") == "buildctl" and not args.memory_exact
    asked, args.memory = args.memory, 2 if args.memory is None else args.memory
    if not math.isfinite(args.memory) or not math.isfinite(args.disk):
        raise ValueError("Use finite budgets")
    path = args.project.resolve(strict=True)
    if path in [p.resolve() for p in paths(config)] or path in (Path.home(), path.parent):
        raise ValueError("Choose a single project")
    spec = dict(step=args.step, os=args.os, memory=int(args.memory * GIB), disk=int(args.disk * GIB),
                timeout=args.timeout if args.timeout is not None else 1800, requires=args.requires,
                outputs=args.output, pin=args.host, after=args.after, writer=args.exclusive,
                argv=args.argv[1:] if args.argv[:1] == ["--"] else args.argv)
    wire.validate_spec(spec)
    if args.min_macos:
        if (config.get("backend") != "buildctl" or args.save_as or args.overflow or args.preview
                or not re.fullmatch(r"\d{1,3}(\.\d{1,3}){0,2}", args.min_macos)
                or args.os not in ("any", "macos") or not args.output):
            raise ValueError("Use --min-macos 26 with the existing broker, a macOS build and at least one --output")
        spec.update(os="macos", min_macos=args.min_macos)
    if sized:
        from . import sizing
        runs = sizing.past(config["results"], path, spec["argv"]) if config.get("results") else []
        spec["memory"], why = sizing.choose(runs, spec, int(asked * GIB) if asked is not None else None)
        print(f"Memory {spec['memory'] / GIB:.1f} GiB. {why}", file=sys.stderr)
    if args.save_as is not None:
        from . import recipes
        if args.overflow or args.preview or args.id or args.include or args.queue:
            raise ValueError("Save one local command using tracked source")
        if config.get("backend") == "buildctl" and args.timeout is not None:
            raise ValueError("The existing broker controls its time limit")
        show(recipes.save(config, path, args.save_as, spec))
        return 0
    if args.preview or args.overflow:
        from . import cloud
        if args.overflow and (args.queue or args.include or args.id or args.after or args.exclusive or args.host):
            raise ValueError("Use one standalone task with a cloud profile")
        handoff = cloud.candidate(config, path, spec, args.overflow, args.preview)
        if handoff is not None:
            show(handoff)
            return 1 if handoff.get("state") in ("uncertain", "unsuccessful") else 0
    if config.get("backend") == "buildctl":
        if args.include or args.after or args.exclusive or args.timeout is not None:
            raise ValueError("This broker controls staging, timeouts and isolation. Native options are unavailable.")
        show(broker.invoke(config, path, spec, args.agent, args.id, wait=1800))
        return 0
    with closing(store.connect()) as db:
        identity = coordinator.submit(db, config, path, spec, args.include, args.id)
        print("Task " + identity, file=sys.stderr, flush=True)
        if not args.queue:
            coordinator.drain(config, only=[identity])
        r = store.task(db, identity)
        show({k: r[k] for k in ("id", "state", "host", "reason")})
        return 0 if args.queue or r["state"] == "succeeded" else 1


def manage(args, config):
    if config.get("backend") == "buildctl":
        if args.action in ("cancel", "reconcile"):
            raise ValueError("Use the broker's receipt-aware controls for this request")
        view = observation.primary(config)
        row = editor.invoke("fleet_explain", {"task": args.id}, view)
        show(row if args.action == "explain" else row["receipt"])
        return
    with closing(store.connect()) as db:
        row = store.task(db, args.id)
        if args.action == "cancel":
            store.cancel(db, args.id)
        elif args.action == "reconcile":
            if row["state"] not in ("uncertain", "running"):
                raise ValueError("Only an outstanding launch can be reconciled")
            coordinator.exchange(db, config, row, reconcile=True)
        if args.action == "receipt":
            receipt = store.get_receipt(db, args.id)
            if receipt:
                receipt["results"] = str(Path(row["spec"]["snapshot"]).parent.parent / "results" / args.id)
            show(receipt)
        else:
            show(next((t for t in observation.details(db) if t["id"] == args.id), {"state": row["state"]}))


def process(args, config):
    action = args.action
    if action == "check":
        outcome = checks.command(args, config)
        show(outcome)
        return 0 if outcome["state"] == "success" else 1
    if action == "saved":
        from . import recipes
        show(recipes.listing(config))
        return 0
    if action in ("editors", "connect-editor"):
        from . import registration
        if action == "editors":
            show(registration.listing())
        else:
            show({"applied": args.apply, "action": "disconnect" if args.remove else "connect",
                  "client": registration.update(args.name, args.remove, args.apply)})
        return 0
    if action == "estimate":
        from . import reclaim
        show(reclaim.folder(args.path))
        return 0
    if action == "setup":
        return setup(args, config)
    if action in ("prepare", "restore-job", "restore-folder", "manage-folder", "moves"):
        from . import offload, reclaim, retention, spaceview
        if action == "restore-job":
            show(retention.restore_job(config, args.id, args.destination))
        if action == "restore-folder":
            show(offload.return_copy(args.key))
        if action == "moves":
            show(spaceview.records())
        if action == "manage-folder":
            item = {"path": str(args.path.expanduser().absolute()), "volume": args.volume}
            source, _, key, _ = offload.build_location(config, item)
            if not source.is_dir() or source.resolve() != source:
                raise ValueError("Choose a physical build directory")
            spaceview.folder_guard(config, observation.snapshot(config), source)
            estimate = reclaim.folder(source)
            if args.apply:
                with retention.locked(private(home()) / "settings.lock", create=True):
                    updated = load()
                    folders = updated.setdefault("housekeeping", {}).setdefault("folders", [])
                    if not any(f["path"] == item["path"] for f in folders):
                        folders.append(item)
                    put_json(home()/"backups"/f"settings-{time.time_ns()}.json", config)
                    put_json(home()/"settings.json", updated)
            show({"saved": args.apply, "id": key, "estimate": estimate, **item})
        if action == "prepare":
            show(spaceview.sweep(config, lambda: observation.snapshot(config), apply=args.apply))
        return 0
    if action == "open":
        from .desktop import open_window
        return open_window(config, args)
    if action == "mcp":
        return editor.serve(config, args.editor, args.project)
    if action == "peer":
        return worker.serve_one(config)
    if action == "editor":
        show(editor.join(config, args.name, args.project))
    elif action == "status":
        show(observation.snapshot(config))
    elif action == "projects":
        show(projects.discover(config))
    elif action == "storage":
        show(storage.volumes(config))
    elif action == "inventory":
        show(probes.inventory(config))
    elif action == "models":
        show(observation.catalog(config))
    elif action == "install-model":
        from . import decision
        base = Path(config.get("weights", home() / "decisions" / decision.REVISION)).expanduser()
        private(base)
        total, free, _ = storage.disk_info(base)
        if free < storage.reserve(total) + GIB:
            raise ValueError("Insufficient drive space for the model")
        decision.install(base)
        show({"installed": decision.REPOSITORY, "revision": decision.REVISION})
    elif action == "network":
        tails = connections.tailnet()
        show({"tailnet": tails.get("BackendState", "unavailable"), "sync": connections.sessions(),
              "routes": {h: connections.route(h, tails) for h in config.get("inventoryPeers", config["peers"])}})
    elif action == "sync":
        show(connections.create_session(config, args.project, args.peer, args.destination, args.apply))
    elif action == "run":
        return run(args, config)
    elif action == "plan":
        with closing(store.connect()) as db:
            show(planning.plan(config, args.project.resolve(), args.brief, observation.primary(config)["hosts"],
                               store.history(db), args.ask, args.score, check=args.check,
                               files=args.file, author=args.author))
    elif action == "drain":
        if config.get("backend") == "buildctl":
            raise ValueError("The existing broker already supervises this queue")
        coordinator.drain(config, once=args.once)
    elif action in ("cancel", "explain", "receipt", "reconcile"):
        manage(args, config)
    elif action in ("archive", "restore"):
        with closing(store.connect()) as db:
            if action == "archive":
                record = storage.archive(config, args.volume, args.path.absolute(), args.sha256)
                store.archive_receipt(db, record)
                show(record)
            else:
                show(storage.restore(config, store.archive_lookup(db, args.digest), args.destination.absolute()))
    elif action == "cloud":
        from . import cloud
        show(cloud.reconcile(config, args.refresh) if args.refresh else cloud.records())
    elif action == "accounts":
        from . import accounts
        if args.discover is not None:
            accounts.consent(config, args.discover)
        enabled = config.get("discoverPlans") is True
        show({"enabled": enabled, "providers": accounts.scan(config, refresh=args.refresh or not enabled)})
    elif action == "upgrade":
        from . import updates
        show(updates.upgrade(args, config))
    elif action == "self-test":
        from importlib.resources import files
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp, closing(store.connect(Path(tmp))) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Queue integrity check failed")
            for name in ("index.html", "style.css", "app.js", "map.js", "views.js", "tasks.js", "mark.svg",
                          "menubar.png"):
                if not files("conductor_fleet").joinpath("web", name).read_bytes():
                    raise ValueError("Incomplete packaged interface")
        show({"ok": True, "os": system(), "version": __version__})


def restore_host_libraries(environ, platform, frozen):
    """The Linux bootloader prepends private libraries needed to start Python.

    A child shell or SSH executable may need a newer version of the same
    library. Restore the caller's search path before starting any threads.
    Keep in-process modules and the app's private state in place.
    """
    if not frozen or not platform.startswith("linux"):
        return
    original = environ.pop("LD_LIBRARY_PATH_ORIG", "")
    if original:
        environ["LD_LIBRARY_PATH"] = original
    else:
        environ.pop("LD_LIBRARY_PATH", None)


def main(argv=None):
    restore_host_libraries(os.environ, sys.platform, getattr(sys, "frozen", False))
    if os.name != "nt":
        os.umask(0o077)
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        # Finder starts with a minimal PATH. Keep command lookup independent of the open project.
        paths = [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
                 "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        os.environ["PATH"] = os.pathsep.join(dict.fromkeys(
            p for p in [*paths, *os.get_exec_path()] if os.path.isabs(p)))
    argv = sys.argv[1:] if argv is None else argv
    argv = [a for a in argv if not a.startswith("-psn_")]
    try:
        if argv == ["_choose"]:
            config = load()
            message = json.loads(sys.stdin.buffer.read(16384))
            if not isinstance(message, dict):
                raise ValueError("The model needs a short list of eligible machines")
            picked = planning.choose_host(config, message.get("eligible"), message.get("summary") or {})
            identity = message.get("id")
            if isinstance(identity, str) and identity:
                from . import decisions
                decisions.remember_choice(identity, picked)
            show(picked)
            return 0
        if argv == ["_diagnose"]:
            from . import diagnosis
            show(diagnosis.judge(load(), json.loads(sys.stdin.buffer.read(262144))))
            return 0
        if argv == ["_preference"]:
            config = load()
            if not config.get("advise"):
                raise ValueError("Local advice is disabled")
            show(planning.advise(config, json.loads(sys.stdin.buffer.read(1024))))
            return 0
        if argv == ["_volume"]:
            show(storage.measure(json.load(sys.stdin)))
            return 0
        if argv == ["_local"]:
            worker.serve_one(load(), local=True)
            return 0
        args = parser().parse_args(argv or ["open"])
        return process(args, load()) or 0
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        message = "A dependent command failed" if isinstance(exc, subprocess.SubprocessError) else str(exc)
        print(f"Conductor • {message}", file=sys.stderr)
        return 2
