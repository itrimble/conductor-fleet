from conductor_fleet import forecast as model, placement, planning, offload, settings, spaceview
import os
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class Estimates(unittest.TestCase):
    def setUp(self):
        self.spec = {"project": "/private/work", "requires": ["python3"], "os": "linux",
                     "argv": ["python3", "-m", "private"], "outputs": ["private.bin"],
                     "source_bytes": 268435456, "memory_bytes": 10**9, "disk_bytes": 2*10**9}
        self.rows = [{**model.features(self.spec, host), "active": speed, "updated": i}
                     for i in range(9) for host, speed in (("fast", 15), ("slow", 40))]

    def test_disclosure(self):
        value = model.validate_workload(model.workload(self.spec))
        self.assertNotIn("private", json.dumps(value))
        self.assertNotIn("python3", json.dumps(value))
        self.assertNotIn("private", json.dumps(self.rows))
        for k, v in [("os", "payload"), ("memory", "project"), ("foo", "bar"),
                     ("compiler", 1), ("inputs", -1), ("disk", True)]:
            with self.assertRaises(ValueError):
                model.validate_workload({**value, k: v})

    def test_rerank_eligible_only(self):
        rows = [(4.1, "slow"), (4.0, "fast")]
        name, details = model.rank_hosts(self.rows, self.spec, rows, None, {"focus": "interactive"})
        self.assertEqual(name, "fast")
        self.assertEqual(details["fast"]["finish"], 15)
        self.assertTrue(details["fast"]["rankedByTime"])
        self.assertLessEqual(max(abs(v["adjustment"]) for v in details.values()), .8)
        self.assertEqual(model.rank_hosts(self.rows, self.spec, rows[:1], "fast")[0], "slow")
        self.assertEqual(model.rank_hosts(self.rows, self.spec, [(6, "slow"), (4, "fast")], None)[0], "slow")

    def test_adviser_affects_close_calls_only(self):
        rows = [(4.25, "slow"), (4.0, "fast")]
        self.assertEqual(model.rank_hosts([], self.spec, rows, "fast")[0], "slow")
        self.assertEqual(model.rank_hosts([], self.spec, rows, "fast", {"focus": "locality"})[0], "fast")
        self.assertEqual(model.rank_hosts([], self.spec, rows, "fast", {"focus": "fast"})[0], "slow")

    def test_cold_and_sparse(self):
        self.assertFalse(model.predict(self.rows[:4], self.rows[0]))
        self.assertFalse(model.predict(self.rows[:7], self.rows[0])["comparable"])
        wild = [{**r, "active": 800 if r["updated"] > 7 else 10} for r in self.rows]
        self.assertFalse(model.predict(wild, self.rows[0])["comparable"])
        with self.assertRaises(ValueError):
            model.validate_workload(None)


class Advisor(unittest.TestCase):
    def test_blocks_bad_answer_or_when_busy(self):
        with patch.object(planning, "models", return_value=[dict(id="q", daily=True, available=False)]), \
                patch.object(planning, "local_call") as call:
            with self.assertRaises(ValueError):
                planning.advise({"router":"local"}, model.workload({}))
            call.assert_not_called()
        with patch.object(planning, "models", return_value=[dict(id="q", daily=True, available=True)]), \
                patch.object(planning, "local_call") as call:
            for data in [{"focus": "interactive", "run": "command"}, {"focus":"arbitrary"}]:
                call.return_value = {"choices":[{"message":{"content":json.dumps(data)}}]}
                with self.assertRaises(ValueError):
                    planning.advise({"router":"local"}, model.workload({}))
            call.return_value = {"choices":[{"message":{"content":'{"focus":"throughput"}'}}]}
            result = planning.advise({"router":"local"}, model.workload({"project":"private"}))
            self.assertEqual(result, {"model":"q","focus":"throughput"})
            self.assertNotIn("private",str(call.call_args.args))

    def test_user_protection(self):
        args = {"memory": 10, "disk": 10, "step":"check", "preference":{"focus":"locality","model":"test"}}
        host = {"name":"a","at":10,"os":"macos","online":True,"slots":1,"memory":100,"disk":100,"paused":True}
        result = placement.decide([host, {**host,"name":"b","paused":False}], args, now=12)
        self.assertEqual(result["selected"],"b")
        self.assertTrue(result["alternatives"][0]["blockers"])
        self.assertIsNone(placement.decide([host],args,now=12)["selected"])

    def test_no_opt_in_no_request(self):
        with patch("subprocess.run") as run:
            self.assertEqual(planning.preference({"router":"http://127.0.0.1:9999"}, {}), {})
            run.assert_not_called()

    def test_planner_stays_on_the_designated_machine(self):
        laptop = {"name": "mbp", "plannerHost": "aimacmini", "advise": True,
                  "router": "http://127.0.0.1:18150"}
        with patch.object(planning, "local_call") as call, patch("subprocess.run") as run:
            self.assertEqual(planning.models(laptop), [])
            with self.assertRaises(ValueError):
                planning.advise(laptop, model.workload({}))
            self.assertEqual(planning.preference(laptop, {}), {})
            call.assert_not_called()
            run.assert_not_called()
        mini = {"name": "aimacmini", "plannerHost": "aimacmini",
                "plannerEndpoint": "http://127.0.0.1:8090", "router": "http://127.0.0.1:18150"}
        with patch.object(planning, "local_call", return_value={}) as call:
            self.assertEqual(planning.models(mini), [])
            self.assertEqual(call.call_args.args[0], "http://127.0.0.1:8090")


class ManagedStorage(unittest.TestCase):
    def test_preserve_quarantine(self):
        old = {"file": "0086;12345678;;"}
        added = {"file": "0286;12345679;;"}
        self.assertEqual(offload.quarantines(old,added)["file"]["source"],old["file"])
        for newer in ({}, {"file":"0086;12345679;;"}, {"file":"0286;00000000;;"}, {"file":"0286;ffffffff;;"}):
            with self.assertRaises(ValueError):
                offload.quarantines(old,newer)
        with self.assertRaises(ValueError):
            offload.quarantines(added,old)

    def test_preferences_fail_closed(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, CONDUCTOR_HOME=root):
            c = settings.load()
            for change in ({"archive":True}, {"relocate":True}, {"cleanScratch":"yes"},
                           {"folders":["/"]}, {"root":"."}, {}):
                with self.assertRaises(ValueError):
                    spaceview.policy(c,change)
            self.assertFalse((Path(root)/"settings.json").exists())
            view = {"volumes":[]}
            self.assertFalse(spaceview.summary(c,view,{}, {})["automatic"])
            spaceview.policy(c,{"automatic":True,"cleanScratch":True})
            self.assertTrue(settings.load()["housekeeping"]["cleanScratch"])
            spaceview.policy(c,{"automatic":False})
            self.assertFalse(settings.load()["housekeeping"]["automatic"])

    def test_no_forecast_when_worker_absent(self):
        self.assertEqual(spaceview.decisions({"name":"a"},{"volumes":[]},{}), {})
