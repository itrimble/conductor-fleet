"""Local desktop API. No remote control, filesystem browser or shell endpoint."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import webbrowser

from . import __version__, coordinator, mask, observation, planning, projects, store
from . import spaceview

MIMES = {"index.html": "text/html; charset=utf-8", "style.css": "text/css; charset=utf-8",
         "app.js": "application/javascript", "map.js": "application/javascript", "mark.svg": "image/svg+xml",
         "views.js": "application/javascript", "tasks.js": "application/javascript"}


class Desktop:
    def __init__(self, config, privacy, project=None):
        self.config = config
        self.client = config.get("client") is True
        self.monitor = observation.Monitor(config)
        self.lens = mask.Mask(config) if privacy else None
        self.space = spaceview.Watch(config, self.monitor, privacy or self.client)
        self.project = projects.identity(str(project.resolve())) if project else None
        self.token = secrets.token_urlsafe(32)
        self.limit = threading.BoundedSemaphore(1)
        self.last = time.monotonic()
        self.restarting = False

    def view(self):
        result = self.monitor.read()
        for h in result["hosts"]:
            record = self.config.get("machines", {}).get(h["name"], {})
            h["kind"] = record.get("kind", "computer")
            detail = record.get("detail")
            if isinstance(detail, str) and detail.strip() and len(detail) <= 80:
                h["detail"] = detail.strip()
        focus = self.project
        result["space"] = self.space.view(result)
        if not self.lens:
            from . import accounts, cloud, recipes
            result["saved"] = recipes.listing(self.config)
            result["access"] = {"enabled": self.config.get("discoverPlans") is True,
                                "providers": accounts.scan(self.config), "runs": cloud.records()[:10],
                                "profiles": [name for name, row in self.config.get("cloudProfiles", {}).items()
                                             if row.get("enabled") is True]}
        if self.lens:
            focused = next((p for p in result["projects"] if p["id"] == self.project), None)
            result = self.lens.present(result)
            focus = self.lens._project(focused["name"]) if focused else None
        result.update(version=__version__, currentProject=focus,
                      router=bool(self.config.get("router")), advise=bool(self.config.get("advise")),
                      privacy=bool(self.lens), client=self.client)
        from . import decisions
        try:
            journal = () if self.lens else decisions.recent()
        except (OSError, ValueError):
            journal = ()
        result["decisions"] = decisions.feed(result, journal, hide_notes=bool(self.lens))
        return result

    def plan(self, data):
        if not self.limit.acquire(blocking=False):
            raise ValueError("One plan is already open")
        try:
            key = data.get("project")
            item = next((p for p in projects.discover(self.config)
                         if (self.lens._project(p["name"]) if self.lens else p["id"]) == key), None)
            if not item:
                raise ValueError("Choose a local project")
            view = self.monitor.read()
            hosts = view["hosts"] if view["connected"] else []
            with closing(store.connect()) as db:
                asked = True if self.config.get("advise") else data.get("ask") is True
                result = planning.plan(self.config, Path(item["root"]), data.get("brief"), hosts,
                                       store.history(db), ask=asked)
                try:
                    from . import decisions
                    decisions.remember(db, decisions.from_plan(result))
                except (OSError, ValueError, TypeError):
                    pass
            return self.lens.plan(result) if self.lens else result
        finally:
            self.limit.release()


class Request(BaseHTTPRequestHandler):
    server_version = "Conductor"
    sys_version = ""

    def log_message(self, *args):
        pass

    def respond(self, code, value, mime="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value, allow_nan=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                         "img-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "connect-src 'self'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def route(self):
        expected = "127.0.0.1:" + str(self.server.server_port)
        if self.headers.get("Host") != expected or self.headers.get("Origin", "http://" + expected) != "http://" + expected:
            return None
        prefix = "/" + self.server.app.token + "/"
        if not self.path.startswith(prefix):
            return None
        self.server.app.last = time.monotonic()
        return self.path[len(prefix):] or "index.html"

    def do_GET(self):
        name = self.route()
        if name in MIMES:
            data = files("conductor_fleet").joinpath("web", name).read_bytes()
            self.respond(200, data, MIMES[name])
        elif name == "state":
            self.respond(200, self.server.app.view())
            self.server.app.read_state = True
        else:
            self.respond(404, {})

    def do_POST(self):
        method = self.route()
        if (method not in ("plan", "check-update", "storage-policy", "accounts", "editor-links", "submit", "apply-update")
                or not self.headers.get("Origin")
                or self.headers.get("Content-Type") != "application/json"
                or self.headers.get("X-Conductor") != "desktop"):
            return self.respond(403, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                return self.respond(413, {})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                return self.respond(400, {})
            if method == "plan":
                if self.server.app.client:
                    return self.respond(403, {})
                self.respond(200, self.server.app.plan(data))
            elif method == "apply-update":
                from . import updates
                app = self.server.app
                if app.client or app.lens or app.restarting or not app.limit.acquire(blocking=False):
                    return self.respond(403, {})
                try:
                    if app.space.detail.get("status") == "Preparing space":
                        raise ValueError("Storage is busy")
                    outcome = updates.desktop_install(data)
                    app.restarting = True
                    app.monitor.stopped.set()
                    self.respond(200, outcome)
                finally:
                    app.limit.release()
            elif method == "submit":
                from . import recipes
                app = self.server.app
                if app.client or app.lens or app.restarting or not app.limit.acquire(blocking=False):
                    return self.respond(403, {})
                try:
                    view = app.monitor.read()
                    if not view["connected"] or not 0 <= time.time()-view["at"] < 90:
                        return self.respond(409, {"error": "Scheduler unavailable"})
                    self.respond(200, recipes.enqueue(app.config, data))
                finally:
                    app.limit.release()
            elif method == "editor-links":
                from . import registration
                app = self.server.app
                if (app.client and data) or app.lens or app.restarting or not app.limit.acquire(blocking=False):
                    return self.respond(403, {})
                try:
                    if data:
                        if data.keys() != {"editor", "remove"} or type(data["remove"]) is not bool:
                            return self.respond(400, {})
                        registration.update(data["editor"], data["remove"], apply=True)
                    self.respond(200, {"clients": registration.listing()})
                finally:
                    app.limit.release()
            elif method == "accounts":
                from . import accounts
                app = self.server.app
                if app.client or app.lens or data.keys() != {"enabled"} or not app.limit.acquire(blocking=False):
                    return self.respond(403, {})
                try:
                    if data["enabled"] is not bool(app.config.get("discoverPlans")):
                        accounts.consent(app.config, data["enabled"])
                    rows = accounts.scan(app.config, refresh=True) if data["enabled"] else []
                    self.respond(200, {"providers": rows})
                finally:
                    app.limit.release()
            elif method == "storage-policy":
                if self.server.app.client or self.server.app.lens:
                    return self.respond(403, {})
                value = spaceview.policy(self.server.app.config, data)
                self.server.app.space.wake.set()
                self.respond(200, value)
            elif method == "check-update":
                from . import updates
                self.respond(200, updates.check_for_release())
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
            self.respond(409, {"error": "Unavailable. Check the connection and try again."})


def server(app):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Request)
    srv.app = app
    srv.daemon_threads = True
    return srv, f"http://127.0.0.1:{srv.server_port}/{app.token}/"


def launch(url, app):
    if sys.platform == "darwin":
        try:
            from .mac import present
            return present(url, app)
        except ImportError:
            if getattr(sys, "frozen", False) or app.smoke:
                raise
    import shutil
    candidates = ["microsoft-edge", "chromium", "chromium-browser", "google-chrome", "brave"]
    if os.name == "nt":
        candidates = [str(Path(os.environ[k]) / "Microsoft/Edge/Application/msedge.exe")
                      for k in ("PROGRAMFILES(X86)", "PROGRAMFILES") if k in os.environ]
    target = next((binary for name in candidates if (binary := shutil.which(name))), None)
    if target:
        subprocess.Popen([target, "--app=" + url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif not webbrowser.open(url):
        print(url, flush=True)
        if not sys.stdout:
            raise RuntimeError("No desktop browser available")
    while time.monotonic() - app.last < 180:
        if app.monitor.stopped.wait(1):
            time.sleep(3)
            return


def open_window(config, args):
    if args.smoke_window:
        if sys.platform != "darwin" or args.no_window:
            raise ValueError("Window smoke tests require the native Mac desktop")
        args.privacy = True
    app = Desktop(config, args.privacy, args.project)
    app.smoke = args.smoke_window
    srv, url = server(app)
    app.monitor.start()
    app.space.start()
    if not args.privacy and config.get("client") is not True and config.get("backend", "native") == "native":
        def process_queue():
            while not app.monitor.stopped.is_set():
                coordinator.drain(config, stop=app.monitor.stopped)
                app.monitor.stopped.wait(5)
        threading.Thread(target=process_queue, daemon=True).start()
    try:
        if args.no_window:
            print(url, flush=True)
            srv.serve_forever(poll_interval=.4)
        else:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            launch(url, app)
            srv.shutdown()
    except KeyboardInterrupt:
        pass
    finally:
        app.monitor.close()
        app.space.close()
        srv.server_close()
