import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from conductor_fleet import broker, coordinator, editor, observation
from conductor_fleet import planning, probes, projects, storage, wire, worker
from conductor_fleet.settings import GIB, home, load, private, put_json


class Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = patch.dict(os.environ, {"CONDUCTOR_HOME": str(self.base / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.root = self.base / "projects" / "hello"
        self.root.mkdir(parents=True)
        self.config = {"name": "local", "roots": [str(self.root.parent)], "peers": []}
        put_json(home() / "settings.json", self.config)
        self.command = [sys.executable, "-c",
                        "from pathlib import Path; Path('answer').write_text(Path('input').read_text().upper())"]
        (self.root / "input").write_text("verified")
        self.spec = dict(argv=self.command, memory=32 * 1024**2, disk=32 * 1024**2, requires=[],
                         step="sample", os="any", outputs=["answer"], timeout=10)

    def test_discovery_refresh(self):
        self.assertEqual(len(projects.discover(load())), 1)
        (self.root.parent / "next").mkdir()
        (self.root.parent / ".cache").mkdir()
        self.assertEqual(len(projects.discover(self.config)), 2)
        self.assertFalse((self.root / ".git").exists())

    def test_untrusted_path_and_snapshot(self):
        place = private(self.base / "private")
        for name in (".env", "../other", ".git/index", "password.key", "D:drive", "aux.txt", "a\\b", "/foo"):
            with self.assertRaises(ValueError):
                storage.checked_path(self.root, name)
        with self.assertRaises(ValueError):
            projects.manifest(self.root, [])
        meta, dest = projects.capture(self.root, ["input"], place)
        (self.root / "input").write_text("updated")
        self.assertEqual((dest / "input").read_text(), "verified")
        self.assertNotEqual(projects.manifest(self.root, ["input"])["digest"], meta["digest"])

    @unittest.skipIf(os.name == "nt", "Requires user symlinks")
    def test_no_external_links(self):
        (self.root / "link").symlink_to(self.base)
        with self.assertRaises(ValueError):
            storage.checked_path(self.root, "link/input")

    def test_archive_integrity(self):
        folder = self.base / "archive"
        folder.mkdir()
        self.config["volumes"] = [dict(role="archive", name="NAS", path=str(folder))]
        with patch("os.path.ismount", return_value=True), patch.object(
            storage, "disk_info", return_value=(500 * GIB, 300 * GIB, "A")
        ):
            source = self.root / "input"
            item = storage.archive(self.config, "NAS", source)
            self.assertTrue(item["copied"])
            self.assertFalse(storage.archive(self.config, "NAS", source)["copied"])
            copy = self.root / "restored"
            storage.restore(self.config, item, copy)
            self.assertEqual(source.read_bytes(), copy.read_bytes())
            with self.assertRaises(ValueError):
                storage.restore(self.config, item, copy)
            _, blob = storage.locate(self.config, "NAS", item["digest"])
            blob.write_bytes(b"replaced")
            with self.assertRaises(ValueError):
                storage.archive(self.config, "NAS", source)
            self.assertEqual(blob.read_bytes(), b"replaced")

    def test_no_unverified_transfers(self):
        record = projects.manifest(self.root, ["input"])
        destination = self.base / "incoming"
        for index, data in enumerate((b"incompl", b"x" * 8)):
            with self.assertRaises(ValueError):
                wire.receive(io.BytesIO(data), destination / str(index), record["files"])

    def test_worker_identity_required(self):
        payload = io.BytesIO(b'{"action":"probe"}\n')
        with self.assertRaisesRegex(ValueError, "disabled"):
            worker.serve_one(self.config, inp=payload, out=io.BytesIO())

    def test_round_trip_and_duplicate_launch(self):
        manifest = projects.manifest(self.root, ["input"])
        spec = {**self.spec, "source_bytes": manifest["size"]}
        header = {"task": "1" * 16, "ticket": "2" * 32, "action": "run", "host": "local",
                  "source": manifest["digest"], "spec": spec, "files": manifest["files"]}
        body = io.BytesIO()
        wire.put(body, header)
        wire.send(body, self.root, manifest["files"])
        probe = {"name": "local", "at": time.time(), "online": True, "tools": [],
                 "disk": 10 * GIB, "memory": 2 * GIB, "slots": 1}
        row = {"id": header["task"], "spec": {**spec, "snapshot": str(self.root)},
               **{k: header[k] for k in ("host", "source", "ticket")}}
        with patch.object(probes, "local", return_value=probe), patch.object(
            storage, "workspace", return_value=home()
        ), patch.object(storage, "disk_info", return_value=(500 * GIB, 200 * GIB, "a")), patch.object(
            worker, "run_command", wraps=worker.run_command
        ) as ran:
            records = []
            for trial in range(2):
                body.seek(0)
                output = io.BytesIO()
                worker.serve_one({**self.config, "acceptJobs": True}, inp=body, out=output)
                output.seek(0)
                if trial == 0:
                    self.assertEqual(wire.get(output)["state"], "ready")
                response = wire.get(output)
                records.append(coordinator.collect(row, response, output))
            self.assertEqual(records[0], records[1])
            self.assertEqual(ran.call_count, 1)
            self.assertEqual(records[0]["state"], "succeeded")
        self.assertFalse((self.root / "answer").exists())
        self.assertEqual((self.base / "results" / row["id"] / "answer").read_text(), "VERIFIED")

    def test_scratch_preference_does_not_hide_larger_system_capacity(self):
        system = dict(name="System", role="system", free=140 * GIB, reserve=50 * GIB,
                      available=90 * GIB, writable=True, online=True)
        scratch = dict(system, name="Fast", role="scratch", available=GIB)
        drives = [system, scratch, dict(system, role="archive", available=500 * GIB),
                  dict(scratch, writable=False, available=400 * GIB),
                  dict(scratch, duplicate=True, available=300 * GIB)]
        with patch.object(probes, "statbar", return_value={}), patch.object(probes.runaway, "watch", return_value=[]):
            self.assertEqual(probes.local(self.config, drives=drives)["disk"], 90 * GIB)
            self.assertEqual(storage.choose(drives, GIB), scratch)
            self.assertEqual(storage.choose(drives, 5 * GIB), system)
            self.assertIsNone(storage.choose(drives, 91 * GIB))
            system["free"] = 2 * GIB
            self.assertEqual(probes.local(self.config, drives=drives)["disk"], 0)

    def test_remote_conflict_after_queueing_blocks_until_current(self):
        from contextlib import closing
        from conductor_fleet import connections, store

        config = {**self.config, "syncControllers": ["mini"]}
        local = dict(name="local", online=True, at=time.time(), disk=10 * GIB,
                     memory=2 * GIB, slots=2, os="linux", tools=[])
        session = dict(name="sync", mode="two-way-safe", projects=["hello"],
                       peer="local", state="current")
        report = dict(name="mini", online=True, sync=dict(available=True, items=[session]))
        with closing(store.connect()) as db, patch.object(
            connections, "sessions", return_value={"available": True, "items": []}
        ), patch.object(connections, "tailnet", return_value={}), patch.object(
            observation, "peer_inventory", return_value=report
        ) as inventory, patch.object(coordinator, "hosts", return_value=[local]), patch.object(
            storage, "workspace", return_value=private(self.base / "snapshots")
        ):
            ids = [coordinator.submit(db, config, self.root, self.spec, ["input"], key=k)
                   for k in ("first", "second")]
            inventory.reset_mock()
            session["state"] = "conflict"
            self.assertEqual(coordinator.tick(db, config), [])
            self.assertEqual(inventory.call_count, 1)
            for task in ids:
                self.assertIn("conflict", store.task(db, task)["reason"])
            report["online"] = False
            self.assertEqual(coordinator.tick(db, config), [])
            self.assertIn("unavailable", store.task(db, ids[0])["reason"])
            report["online"] = True
            session["state"] = "current"
            self.assertEqual(len(coordinator.tick(db, config)), 2)

    def test_remote_controller_conflict(self):
        report = [{"name": "mini", "sync": {"items": [
            {"name": "session", "mode": "two-way-safe", "projects": ["hello"], "peer": "local",
             "state": "conflict"}]}}]
        self.assertIn("conflict", observation.other_end(self.root, self.config, report))
        self.assertFalse(observation.other_end(self.root.parent / "another", self.config, report))

    def test_editor_boundary(self):
        editor.heartbeat(self.config, "code", self.root)
        self.assertEqual(editor.editors()[0]["name"], self.root.name)
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        response = editor.reply(rpc, lambda: {})
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in response["result"]["tools"]))
        for name in ("run", "fleet_preview", "fleet_explain"):
            rpc.update(method="tools/call", params={"name": name, "arguments": {"argv": ["unsafe"]}})
            self.assertTrue(editor.reply(rpc, lambda: {})["result"]["isError"])

    def test_broker_alias_must_be_explicit(self):
        record = dict(id="1", host="mini.local", source_digest="abcd", argv=["echo"], exit_code=0, launched=True)
        job = {"id": "1", "host": "mini", "result": 0, "spec": {"source_digest": "abcd", "argv": ["echo"]}}
        self.assertFalse(broker.receipt_summary(self.config, job, record)["verified"])
        self.config["machines"] = {"mini": {"aliases": ["mini.local"]}}
        self.assertTrue(broker.receipt_summary(self.config, job, record)["verified"])
        self.assertFalse(broker.receipt_summary(self.config, job, {**record, "exit_code": 7})["verified"])

    def test_statbar_pressure_overrides_raw_memory(self):
        drives = [{"name": "System", "role": "system", "online": True, "available": 150 * GIB,
                   "free": 200 * GIB, "reserve": 40 * GIB, "writable": True}]
        sb = {"memory": {"pressure": "warning"}, "readiness": {"availableForJobBytes": 0}}
        with patch.object(probes, "statbar", return_value=sb), patch.object(
                probes, "memory", return_value=(64 * GIB, 20 * GIB)), patch.object(
                probes.runaway, "watch", return_value=[]):
            result = probes.local(self.config, drives=drives)
        self.assertEqual(result["memory"], 0)
        self.assertIn("memory pressure", result["pressure"])


class Intelligence(unittest.TestCase):
    def setUp(self):
        self.health = {"boxes": {"cpu": {"online": True, "mode": "regular", "bench": []}},
                       "busy": [], "in_use": [], "in_flight": [], "loads": [],
                       "models": [{"id": "first", "host": "cpu", "busy": False}]}
        self.inventory = {"data": [dict(status="running", id="first", hosts=["cpu"]),
                                   dict(status="loadable", id="second", hosts=["cpu"])]}
        self.config = {"router": "http://127.0.0.1:9988"}

    def test_reserved_and_unavailable(self):
        for change in ({"busy": ["cpu"]}, {"in_use": ["cpu"]}, {"excluded": ["cpu"]},
                       {"coordination": {"healthy": False}}, {"in_flight": [1]}):
            with patch.object(planning, "local_call", side_effect=[{**self.health, **change}, self.inventory]):
                self.assertFalse(planning.models(self.config)[0]["available"])
        self.health["boxes"]["cpu"]["bench"] = ["job"]
        with patch.object(planning, "local_call", side_effect=[self.health, self.inventory]):
            with self.assertRaises(ValueError):
                planning.propose(self.config, "compile", "Python")

    def test_a_benchmark_on_one_machine_leaves_the_model_on_the_other(self):
        free = {"online": True, "mode": "regular", "bench": []}
        health = {**self.health, "boxes": {"cpu": {**free, "exclusive": True}, "gpu": free},
                  "busy": ["cpu"], "in_use": ["cpu", "gpu"], "excluded": ["cpu"],
                  "models": [{"id": "first", "host": h, "busy": False} for h in ("cpu", "gpu")]}
        catalog = {"data": [dict(status="running", id="first", hosts=["cpu", "gpu"])]}
        for shared, change, expected in ((True, {}, True), (False, {}, False),
                                         (True, {"excluded": ["cpu", "gpu"]}, False),
                                         (True, {"busy": ["cpu", "gpu"]}, False)):
            with patch.object(planning, "local_call", side_effect=[{**health, **change}, catalog]):
                self.assertEqual(planning.models(self.config, shared=shared)[0]["available"], expected)

    def test_nonlocal_endpoint(self):
        for root in ("http://nonlocal.example", "https://localhost", "http://127.0.0.1:80@external.example/"):
            with self.assertRaises(ValueError):
                planning.local_call(root, "/health")

    def test_model_cannot_create_commands(self):
        for proposal in ({"steps": ["test", "arbitrary"]}, {"steps": ["test"], "command": ["unsafe"]}):
            data = {"choices": [{"message": {"content": json.dumps(proposal)}}]}
            with patch.object(planning, "local_call", side_effect=[self.health, self.inventory, data]):
                with self.assertRaises(ValueError):
                    planning.propose(self.config, "compile", "Python")

    def test_why_is_kept_when_clean_and_dropped_when_it_is_a_path(self):
        sentence = "Run the checks before a package."
        clean = {"choices": [{"message": {"content": json.dumps({"steps": ["test"], "why": sentence})}}]}
        dirty = {"choices": [{"message": {"content": json.dumps(
            {"steps": ["test"], "why": "see /Users/ian/secret"}), "reasoning_content": "look in /tmp"}}]}
        missing = {"choices": [{"message": {"content": json.dumps({"steps": ["review"]})}}]}
        with patch.object(planning, "local_call", side_effect=[self.health, self.inventory, clean]):
            steps, _model, thought = planning.propose(self.config, "compile", "Python")
        self.assertEqual(steps, {"test"})
        self.assertEqual(thought, sentence)
        with patch.object(planning, "local_call", side_effect=[self.health, self.inventory, dirty]):
            steps, _model, thought = planning.propose(self.config, "compile", "Python")
        self.assertEqual(steps, {"test"})
        self.assertEqual(thought, "")
        with patch.object(planning, "local_call", side_effect=[self.health, self.inventory, missing]):
            steps, _model, thought = planning.propose(self.config, "compile", "Python")
        self.assertEqual(steps, {"review"})
        self.assertEqual(thought, "")

    def test_package_requires_build_and_test(self):
        result = planning.plan({}, Path.cwd(), "package the app")
        self.assertEqual({step["id"] for step in result["steps"]}, {"package", "build", "test"})
        self.assertEqual(result["steps"][-1]["after"], ["test", "build"])
