import concurrent.futures
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conductor_fleet import connections, placement, projects, storage, store
from conductor_fleet.settings import GIB


def host(name, **values):
    return {"name": name, "os": "linux", "at": 100, "online": True, "tools": ["python3"],
            "disk": 20 * GIB, "memory": 3 * GIB, "slots": 2, "route": {"kind": "lan"}, **values}


def work(**values):
    return {"memory": 2 * GIB, "disk": GIB, "requires": ["python3"], "timeout": 60,
            "step": "tests", "source_bytes": 1024, **values}


class PolicyTests(unittest.TestCase):
    def test_collects_every_reason(self):
        result = placement.decide([host("a", pressure=["thermal pressure"], tools=[], at=54,
                                        memory=0, disk=0, gpuLock=True)], work(os="windows"), now=100)
        self.assertIsNone(result["selected"])
        self.assertEqual(len(result["alternatives"][0]["blockers"]), 7)
        self.assertIn("stale", result["explanation"])

    def test_never_erase_pin(self):
        for pin in ("unknown", "full"):
            r = placement.decide([host("full", disk=0), host("other")], work(pin=pin), now=100)
            self.assertIsNone(r["selected"])

    def test_learning_and_network_cost(self):
        rows = [{"family": "linux/python3", "elapsed": e, "host": name}
                for name, e in [("a", 10), ("b", 20)] for _ in range(6)]
        hosts = [host("a", route={"kind": "tailscale-relay"}), host("b")]
        self.assertEqual(placement.decide(hosts, work(), rows, now=100)["selected"], "a")
        changed = placement.decide(hosts, work(source_bytes=128000000), rows, now=100)
        self.assertEqual(changed["selected"], "b")
        self.assertEqual(changed["prediction"]["scope"], "machine")
        hosts[1]["syncBlock"] = "conflict"
        self.assertEqual(placement.decide(hosts, work(source_bytes=128000000), rows, now=100)["selected"], "a")

    def test_undocumented_capacity_cannot_win(self):
        for values in ({"offline": True, "online": False}, {"pressure": ["swapping"]}, {"paused": True},
                       {"slots": 0}, {"uncertain": True}, {"protected": True}, {"benchmark": True},
                       {"route": {"kind": "unreachable"}}):
            self.assertIsNone(placement.decide([host("a", **values)], work(), now=100)["selected"])

    def test_backfill(self):
        for seconds, answer in ((10, None), (360, "a")):
            result = placement.decide([host("a")], work(), now=100, protect={"a": seconds})
            self.assertEqual(result["selected"], answer)

    def test_uncertain_and_bad_history(self):
        forecast = placement.Forecast([{"family": "linux/python3", "elapsed": v, "host": "b"}
                                       for v in (-1, 12, 34, 56, float("inf"))])
        self.assertEqual(forecast.estimate("linux/python3", "a", "linux")["seconds"], 34)


class QueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = store.connect(self.root)
        self.addCleanup(self.db.close)
        self.project = projects.project(self.root)

    def queue(self, key="k", **values):
        return store.enqueue(self.db, self.project, work(**values), key, "sha", now=95)

    def test_duplicate_keys(self):
        self.assertEqual(self.queue(), self.queue())
        with self.assertRaises(ValueError):
            self.queue(step="different")

    def test_single_admission_under_contention(self):
        task_id = self.queue()
        def compete(_):
            db = store.connect(self.root)
            try:
                return store.reserve(db, task_id, [host("b")], now=100) is not None
            finally:
                db.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(compete, range(18))), 1)

    def test_two_editors_cannot_write(self):
        row = store.reserve(self.db, self.queue(writer=True), [host("a")], now=100)
        self.assertEqual(row["host"], "a")
        second = self.queue("second", writer=True)
        self.assertIsNone(store.reserve(self.db, second, [host("b")], now=101))
        self.assertIn("editor", store.task(self.db, second)["reason"])

    def test_pressure_and_ready_queue(self):
        first = self.queue()
        store.reserve(self.db, first, [host("a")], now=100)
        second = self.queue("second")
        self.assertIsNone(store.reserve(self.db, second, [host("a")], now=103))
        store.cancel(self.db, first)
        self.assertTrue(store.reserve(self.db, second, [host("a")], now=110))

    def test_expired_reservation_cannot_launch(self):
        key = self.queue()
        old = store.reserve(self.db, key, [host("a")], now=100)
        self.assertFalse(store.begin(self.db, key, old["ticket"], "peer", now=196))
        self.assertEqual(store.task(self.db, key)["state"], "queued")
        new = store.reserve(self.db, key, [host("b", at=196)], now=196)
        self.assertNotEqual(old["ticket"], new["ticket"])

    def test_missing_receipt_retains_lease_and_requires_evidence(self):
        key = self.queue()
        row = store.reserve(self.db, key, [host("a")], now=100)
        self.assertTrue(store.begin(self.db, key, row["ticket"], "peer", now=100))
        self.assertFalse(store.begin(self.db, key, row["ticket"], "peer", now=101))
        store.expire(self.db, 200)
        self.assertEqual(store.task(self.db, key)["state"], "uncertain")
        self.assertIsNone(store.reserve(self.db, key, [host("a", at=201)], now=201))
        self.assertEqual(self.db.execute("SELECT count(*) FROM lease").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            store.cancel(self.db, key)
        receipt = {"task": key, "host": "a", "ticket": row["ticket"], "source": "sha",
                   "state": "succeeded", "exit": 0, "check": "passed", "verified": True, "outputs": [],
                   "os": "linux", "elapsed": 10}
        for change in ({"check": "missing"}, {"source": "wrong"}, {"verified": False}):
            with self.assertRaises(ValueError):
                store.finish(self.db, {**receipt, **change})
        store.finish(self.db, receipt)
        store.finish(self.db, receipt)
        self.assertEqual(len(store.history(self.db)), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM lease").fetchone()[0], 0)

    def test_failed_dependencies_and_conflicts(self):
        key = self.queue()
        self.assertIsNone(store.reserve(self.db, key, [host("a")], "Sync project • conflict", now=100))
        dependent = self.queue("dep", after=[key])
        self.assertIsNone(store.reserve(self.db, dependent, [host("b")], now=101))
        store.cancel(self.db, key)
        self.assertIsNone(store.reserve(self.db, dependent, [host("b")], now=103))
        self.assertEqual(store.task(self.db, dependent)["state"], "skipped")


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.home() / "projects" / "test"
        self.session = {"name": "dev", "status": "watching", "mode": "two-way-safe",
                        "successfulCycles": 3, "alpha": {"protocol": "local", "connected": True,
                        "path": str(self.root)}, "beta": {"protocol": "ssh", "connected": True}}

    def guard(self, root=None):
        normalized = connections.normalize(self.session)
        return connections.guard(root or self.root, {"available": True, "items": [normalized]}, {})

    def test_healthy_and_faults(self):
        self.assertFalse(self.guard())
        self.session["conflicts"] = [{"root": ".git/index"}]
        self.assertIn("conflict", self.guard())
        self.assertFalse(self.guard(self.root.parent / "test2"))
        del self.session["conflicts"]
        self.session["alpha"]["scanProblems"] = [{"path": ".venv/bin/python"}]
        self.assertFalse(self.guard())
        self.session["beta"]["connected"] = False
        self.assertIn("disconnected", self.guard())

    def test_replica_and_missing_session(self):
        self.session["alpha"], self.session["beta"] = self.session["beta"], self.session["alpha"]
        self.session["mode"] = "one-way-replica"
        self.assertIn("replica", self.guard())
        self.assertTrue(connections.guard(self.root, {"available": False, "items": []},
                                          {"syncRequired": [str(self.root)]}))

    def test_route_types(self):
        peer = {"TailscaleIPs": ["100.77.1.2"], "Online": True, "CurAddr": "host:23",
                "Relay": "relay", "Active": True}
        tails = {"BackendState": "Running", "Peer": {"k": peer}}
        self.assertEqual(connections.classify("192.168.0.1", tails), "lan")
        self.assertEqual(connections.classify("100.77.1.2", tails), "tailscale-direct")
        peer["CurAddr"] = ""
        self.assertEqual(connections.classify("100.77.1.2", tails), "tailscale-relay")
        peer["Online"] = False
        self.assertEqual(connections.classify("100.77.1.2", tails), "unreachable")

    def test_archive_cannot_serve_as_scratch(self):
        home = {"role": "system", "online": True, "free": 12 * GIB, "available": 0, "reserve": 80 * GIB,
                "writable": True}
        nas = {**home, "role": "archive", "available": 900 * GIB}
        self.assertIsNone(storage.choose([home, nas], GIB))
        scratch = {**nas, "role": "scratch"}
        self.assertEqual(storage.choose([home, nas, scratch], GIB), scratch)
        self.assertIsNone(storage.choose([{**home, "free": GIB}, scratch], GIB))

    def test_no_fallback_to_unmounted_nas(self):
        with tempfile.TemporaryDirectory() as folder, patch("os.path.ismount", return_value=False):
            with self.assertRaises(ValueError):
                storage.measure({"role": "archive", "name": "vault", "path": folder})
