"""The storage policy must be useful even when there is no active job."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from conductor_fleet import retention as space, settings, storage


class Capacity(unittest.TestCase):
    def test_spike_and_scope(self):
        volume = {"free": 101, "reserve": 100, "total": 20000}
        tasks = [{"state": "succeeded", "disk": 120, "updated": 800, "host": "a"}] * 12
        tasks += [{"state": "queued", "disk": 210, "pin": "b"}]
        result = space.forecast(volume, tasks, "a", now=810)
        self.assertEqual(result["target"], 220)
        self.assertEqual(result["gap"], 119)
        self.assertEqual(result["waiting"], 0)

    def test_demand_respects_slots_and_source(self):
        tasks = [{"state": "running", "disk": 100, "host": "a"},
                 {"state": "queued", "disk": 230, "sourceBytes": 20},
                 {"state": "queued", "disk": 9999, "alternatives": [{"host": "b"}]}]
        forecast = space.forecast({"free": 100, "reserve": 50, "total": 9000}, tasks, "a", slots=2)
        self.assertEqual(forecast["target"], 420)

    def test_stale_sync_denies(self):
        with self.assertRaises(ValueError):
            space.protected({"syncControllers": ["a"]}, {"connected": True, "at": time.time(),
                                                        "controllers": [], "unavailable": []})


class Result(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, CONDUCTOR_HOME=str(root/"app"))
        env.start()
        self.addCleanup(env.stop)
        self.job = job = "a"*16
        self.broker = broker = root / "BuildOrchestration"
        self.out = broker / "results-local" / job / "source"
        self.out.mkdir(parents=True)
        self.old = self.out / "build" / "artifact"
        self.old.parent.mkdir()
        self.old.write_bytes(b"keep this")
        self.request = broker / "requests" / job
        self.request.mkdir(parents=True)
        self.end = time.time()+10
        metadata = {"id": job, "source_digest": "a"*64, "argv": ["test"]}
        self.receipt = {**metadata, "started": 2, "finished": self.end, "exit_code": 0, "launched": True, "host": "a"}
        self.spec = {**metadata, "outputs": ["build"], "project": "test"}
        settings.put_json(self.request/"request.json", {"spec": self.spec})
        settings.put_json(self.request/"status.json", {"state": "terminal", "updated": self.end, "result": 0})
        settings.put_json(self.out.parent/"receipt.json", self.receipt)
        (self.request/"service.lock").touch()
        self.c = {"name":"a", "results": str(self.out.parent.parent), "machines": {"a": {}},
                  "housekeeping":{"archive":"archive"}}
        self.view = {"connected":True,"tasks":[],"sync":[],"controllers":[],"unavailable":[],
                     "at":time.time(),"inventoryAt":time.time()}
        self.cutoff = self.end+20

    def test_age_and_busy_project(self):
        for age, blocked in [(time.time()-60,set()), (self.cutoff, {"test"})]:
            with self.assertRaises(ValueError):
                space.eligible(self.c, self.job, age, blocked)

    def test_extra_files_and_links(self):
        (self.out/"unknown").write_text("untouched")
        with self.assertRaises(ValueError):
            space.eligible(self.c, self.job, self.cutoff, set())
        (self.out/"unknown").unlink()
        if os.name!="nt":
            (self.out/"build"/"outside").symlink_to(self.root)
            with self.assertRaises(ValueError):
                space.eligible(self.c, self.job, self.cutoff, set())

    def test_full_readback_including_job_id(self):
        *_, meta = space.eligible(self.c, self.job, self.cutoff, set())
        blob = self.root/"output.zip"
        manifest = space.build_package(self.out, self.receipt, meta, blob)
        other = settings.private(self.root / "other")
        space.inspect_package(blob, self.job, original=self.out, destination=other, expected=manifest)
        self.assertEqual((other / "build" / "artifact").read_bytes(), self.old.read_bytes())
        with self.assertRaises(ValueError):
            space.inspect_package(blob, "f"*16)
        self.old.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            space.inspect_package(blob, self.job, original=self.out)

    def test_the_same_files_always_make_the_same_package(self):
        *_, meta = space.eligible(self.c, self.job, self.cutoff, set())
        made = []
        for second in (0, 10):
            clock = Mock(wraps=time)
            clock.localtime = Mock(return_value=time.struct_time((2026, 1, 1, 0, 0, second, 3, 1, 0)))
            blob = self.root / f"{second}.zip"
            with patch.object(space.zipfile, "time", clock):
                space.build_package(self.out, self.receipt, meta, blob)
            made.append(blob.read_bytes())
        self.assertEqual(*made)

    def test_complete_move_and_restore(self):
        volume = {"writable":True, "available": 10000000}
        obj = self.root / "nas" / "object"
        with (patch.object(space,"external",return_value=self.root),
              patch.object(space,"metadata_safe",return_value=True),
              patch.object(space,"visible_use",return_value=False),
              patch.object(storage,"locate",return_value=(volume,obj)),
              patch.object(storage,"disk_info",return_value=(10**12,900_000_000_000,"1"))):
            with self.assertRaises(ValueError):
                stale = {**self.view, "tasks":[{"project":"test","id":self.job,"state":"running"}]}
                space.archive_job(self.c,self.job,self.cutoff,self.view,lambda:stale)
            self.assertTrue(self.old.is_file())
            with self.assertRaisesRegex(ValueError,"target already reached"):
                space.archive_job(self.c,self.job,self.cutoff,self.view,lambda:self.view,target_free=1)
            self.assertTrue(self.old.is_file())
            self.assertFalse(space.index_path(self.job).exists())
            record = space.archive_job(self.c,self.job,self.cutoff,self.view,lambda:self.view)
            self.assertFalse(self.out.exists())
            self.assertTrue((self.out.parent / "receipt.json").exists())
            self.assertEqual(space.read(space.index_path(self.job)), record)
            new = self.root / "restored"
            space.restore_job(self.c,self.job,new)
            self.assertEqual((new/"build"/"artifact").read_bytes(), b"keep this")
            with self.assertRaises(ValueError):
                space.restore_job(self.c,self.job,new)
