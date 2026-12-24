from conductor_fleet import broker, decisions, forecast as model, offload
from conductor_fleet import placement, planning, settings, spaceview
from conductor_fleet.mask import Mask
import os
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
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

    def test_omlx_catalog_names_the_configured_model(self):
        health = {"status": "healthy", "default_model": "Ornith-1.5-9B-oQ4e-mtp",
                  "engine_pool": {"loaded_count": 0}}
        catalog = {"data": [{"id": "Ornith-1.5-9B-oQ4e-mtp", "owned_by": "omlx"},
                            {"id": "other", "owned_by": "omlx"}]}
        mini = {"name": "aimacmini", "plannerHost": "aimacmini",
                "plannerEndpoint": "http://127.0.0.1:8000", "model": "Ornith-1.5-9B-oQ4e-mtp",
                "plannerToken": "local-planner-key"}
        with patch.object(planning, "local_call", side_effect=[health, catalog]) as call:
            rows = planning.models(mini)
        self.assertEqual(rows, [{"id": "Ornith-1.5-9B-oQ4e-mtp", "available": True,
                                 "hosts": ["local"], "daily": True, "context": None}])
        self.assertEqual(call.call_args_list[0].args[0], "http://127.0.0.1:8000")
        self.assertEqual(call.call_args_list[0].kwargs["token"], "local-planner-key")
        self.assertNotIn("local-planner-key", json.dumps(rows))
        with patch.object(planning, "local_call", side_effect=[health, catalog]):
            self.assertEqual(planning.models({**mini, "model": "missing"}), [])

    def test_the_model_names_one_eligible_machine(self):
        health = {"status": "healthy", "default_model": "Ornith-1.5-9B-oQ4e-mtp"}
        catalog = {"data": [{"id": "Ornith-1.5-9B-oQ4e-mtp"}]}
        chat = {"choices": [{"message": {"content": json.dumps({"host": "strix2", "why": "It has room."})}}]}
        mini = {"name": "aimacmini", "plannerHost": "aimacmini",
                "plannerEndpoint": "http://127.0.0.1:8000", "model": "Ornith-1.5-9B-oQ4e-mtp",
                "plannerToken": "local-planner-key"}
        summary = {"os": "linux", "step": "build", "memoryGiB": 4, "diskGiB": 5,
                   "tools": ["python3"], "brief": "/Users/ian/secret"}
        with patch.object(planning, "local_call", side_effect=[health, catalog, chat]) as call:
            picked = planning.choose_host(mini, ["strix1", "strix2"], summary)
        self.assertEqual(picked["host"], "strix2")
        self.assertEqual(picked["why"], "It has room.")
        self.assertEqual(call.call_args_list[-1].kwargs["token"], "local-planner-key")
        self.assertEqual(call.call_args_list[-1].kwargs["timeout"], planning.CHOICE_SECONDS)
        self.assertNotIn("local-planner-key", json.dumps(picked))
        self.assertNotIn("secret", json.dumps(call.call_args_list[-1].args[2]))
        bad = {"choices": [{"message": {"content": json.dumps({"host": "mbp", "why": "Closer."})}}]}
        with patch.object(planning, "local_call", side_effect=[health, catalog, bad]):
            with self.assertRaises(ValueError):
                planning.choose_host(mini, ["strix1", "strix2"], {"os": "linux", "step": "build"})

    def test_a_model_choice_replaces_the_time_rank(self):
        spec = {"os": "any", "step": "build", "memory": 4 * settings.GIB, "disk": 5 * settings.GIB,
                "requires": [], "capabilities": [], "source_bytes": 0}
        hosts = [self.ready("a"), self.ready("b")]
        self.assertEqual(placement.decide(hosts, spec)["selected"], "a")
        self.assertEqual(placement.decide(hosts, spec, choice="b")["selected"], "b")
        blocked = placement.decide(hosts, {**spec, "pin": "a"}, choice="b")
        self.assertIsNone(blocked["selected"])
        self.assertIn("cannot take", blocked["explanation"])

    def test_an_asked_plan_uses_the_model_and_waits_when_it_cannot_answer(self):
        mini = {"name": "aimacmini", "plannerHost": "aimacmini",
                "plannerEndpoint": "http://127.0.0.1:8000", "model": "Ornith-1.5-9B-oQ4e-mtp"}
        hosts = [self.ready("a"), self.ready("b")]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(planning, "propose", return_value=(
                    {"build"}, "Ornith-1.5-9B-oQ4e-mtp", "Use the quiet machine")), \
                    patch.object(planning, "choose_host", return_value={
                        "model": "Ornith-1.5-9B-oQ4e-mtp", "host": "b", "why": "It has room."}):
                result = planning.plan(mini, root, "build the app", hosts, ask=True)
            self.assertEqual(result["planner"], "Ornith-1.5-9B-oQ4e-mtp")
            self.assertEqual(result["steps"][0]["placement"]["selected"], "b")
            self.assertNotIn("lowest estimated", result["steps"][0]["placement"]["explanation"])
            with patch.object(planning, "propose", side_effect=ValueError("down")), \
                    patch.object(planning, "ask_planner") as ask:
                waiting = planning.plan(mini, root, "package the app", hosts, ask=True)
            self.assertEqual(waiting["steps"], [])
            self.assertEqual(waiting["planner"], "waiting")
            self.assertTrue(any("unavailable" in note for note in waiting["notes"]))
            ask.assert_not_called()
            record = decisions.from_plan(waiting)
            self.assertEqual(record["source"], "model")
            self.assertFalse(record["rulesOnly"])
            self.assertTrue(record["inference"]["attempted"])
            self.assertFalse(record["inference"]["succeeded"])
            self.assertNotEqual(record["inference"]["reason"], "rules-only fallback")
            with patch.object(planning, "propose", return_value=(
                    {"build"}, "Ornith-1.5-9B-oQ4e-mtp", "Use the quiet machine")), \
                    patch.object(planning, "choose_host", side_effect=ValueError("down")):
                missed = planning.plan(mini, root, "build the app", hosts, ask=True)
            self.assertEqual(missed["steps"][0]["placement"]["selected"], "a")
            self.assertTrue(any("did not choose" in note for note in missed["notes"]))
            with patch.object(planning, "propose", return_value=({"build"}, "m", "")), \
                    patch.object(planning, "ask_planner") as ask:
                alone = planning.plan(mini, root, "build the app", hosts[1:], ask=True)
            self.assertEqual(alone["steps"][0]["placement"]["selected"], "b")
            ask.assert_not_called()
            self.assertNotEqual(missed["planner"], "rules")

    def test_a_remote_planner_cannot_name_another_machine(self):
        laptop = {"name": "mbp", "plannerHost": "aimacmini", "router": "http://127.0.0.1:18150"}
        with patch.object(planning, "local_call") as call:
            with self.assertRaises(ValueError):
                planning.ask_planner({"name": "mbp", "router": "http://127.0.0.1:18150"},
                                     ["strix1"], {"os": "linux", "step": "build"})
            call.assert_not_called()
        reply = json.dumps({"model": "Ornith-1.5-9B-oQ4e-mtp", "host": "mbp", "why": "Closer."})
        with patch("conductor_fleet.connections.ssh", return_value=["ssh", "aimacmini"]), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, stdout=reply)):
            with self.assertRaises(ValueError):
                planning.ask_planner(laptop, ["strix1", "strix2"], {"os": "linux", "step": "build"})
        good = json.dumps({"model": "Ornith-1.5-9B-oQ4e-mtp", "host": "strix2", "why": "It has room."})
        with patch("conductor_fleet.connections.ssh", return_value=["ssh", "aimacmini"]), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, stdout=good)) as run:
            picked = planning.ask_planner(laptop, ["strix1", "strix2"],
                                          {"os": "linux", "step": "build", "tools": ["python3"]})
        self.assertEqual(picked["host"], "strix2")
        command = run.call_args.args[0]
        self.assertTrue(command[-1].endswith("_choose"))
        self.assertNotIn("18150", json.dumps(command))
        sent = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(sent["eligible"], ["strix1", "strix2"])
        self.assertNotIn("plannerToken", json.dumps(sent))

    def test_the_broker_pins_the_model_host_or_leaves_it_to_the_rules(self):
        spec = {"os": "linux", "step": "build", "memory": 2 * settings.GIB, "disk": settings.GIB,
                "requires": ["python3"], "outputs": ["out"], "argv": ["make"], "pin": None}
        config = {"advise": True, "name": "aimacmini", "plannerHost": "aimacmini",
                  "backend": "buildctl", "buildctl": sys.executable}
        rows = {name: {**self.ready(name), "tools": ["python3"]} for name in ("strix1", "strix2")}
        fleet = {"machines": dict.fromkeys(rows, {}), "jobs": []}
        identity = "ab" * 8
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CONDUCTOR_HOME": folder}):
            with patch("conductor_fleet.observation.guard_all", return_value=None), \
                    patch.object(broker, "status", return_value=fleet), \
                    patch.object(broker, "host_summary", side_effect=lambda alias, *_: rows[alias]), \
                    patch("conductor_fleet.planning.ask_planner", return_value={
                        "model": "Ornith-1.5-9B-oQ4e-mtp", "host": "strix2", "why": "It has room."}), \
                    patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
                result = broker.invoke(config, Path(folder), spec, key=identity)
            self.assertEqual(result["id"], identity)
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--host") + 1], "strix2")
            saved = json.loads((Path(folder) / "choices" / f"{identity}.json").read_text())
            self.assertEqual(saved["host"], "strix2")
            if os.name != "nt":
                self.assertEqual((Path(folder) / "choices" / f"{identity}.json").stat().st_mode & 0o777, 0o600)
            self.assertNotIn("plannerToken", json.dumps(saved))
            shown = broker.task_summary(config, {"id": identity, "state": "queued", "host": "strix2", "spec": {
                "project": "demo", "os": "linux", "hosts": ["strix2"], "decisions": [], "argv": ["make"]}})
            self.assertEqual(shown["direction"]["source"], "model")
            self.assertEqual(shown["direction"]["preferredHost"], "strix2")
            self.assertFalse(shown["direction"]["rulesOnly"])
            other = broker.task_summary(config, {"id": identity, "state": "running", "host": "mbp", "spec": {
                "project": "demo", "os": "linux", "hosts": ["mbp"], "decisions": [], "argv": ["make"]}})
            self.assertIsNone(other["direction"])
            with patch("conductor_fleet.observation.guard_all", return_value=None), \
                    patch.object(broker, "status", return_value=fleet), \
                    patch.object(broker, "host_summary", side_effect=lambda alias, *_: rows[alias]), \
                    patch("conductor_fleet.planning.ask_planner", side_effect=ValueError(
                        "The model is unavailable.")), \
                    patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as ruled:
                broker.invoke(config, Path(folder), spec, key="cd" * 8)
            self.assertNotIn("--host", ruled.call_args.args[0])
            with patch("conductor_fleet.observation.guard_all", return_value=None), \
                    patch.object(broker, "status") as status, \
                    patch("conductor_fleet.planning.ask_planner") as ask, \
                    patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as pinned:
                broker.invoke(config, Path(folder), {**spec, "pin": "strix1"}, key="ef" * 8)
            status.assert_not_called()
            ask.assert_not_called()
            pinned_argv = pinned.call_args.args[0]
            self.assertEqual(pinned_argv[pinned_argv.index("--host") + 1], "strix1")

    def test_the_model_compares_figures_and_the_listing_order_cannot_sway_it(self):
        seen = []

        def reply(_base, path, payload=None, **_):
            if path == "/health":
                return {"status": "healthy", "default_model": "m"}
            if path == "/v1/models":
                return {"data": [{"id": "m"}]}
            seen.append(json.loads(payload["messages"][1]["content"]))
            return {"choices": [{"message": {"content": json.dumps({"why": "It is idle.", "host": "strix2"})}}]}

        config = {"name": "mini", "plannerHost": "mini", "plannerEndpoint": "http://127.0.0.1:8000", "model": "m"}
        facts = {"strix1": {"cpuBusyPercent": 80, "secret": "/Users/x"}, "strix2": {"cpuBusyPercent": 2.04},
                 "other": {"cpuBusyPercent": float("nan")}}
        with patch.object(planning, "local_call", side_effect=reply):
            for names in (["strix1", "strix2"], ["strix2", "strix1"]):
                planning.choose_host(config, names, {"os": "linux", "machines": facts})
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0]["machines"], [{"name": "strix1", "cpuBusyPercent": 80.0},
                                                {"name": "strix2", "cpuBusyPercent": 2.0}])

    def lab(self, **changes):
        """A shared router with one model running on two boxes."""
        box = {"online": True, "mode": "regular", "bench": [], "loading": [], "lock": "", "daily": {"model": "m"}}
        health = {"boxes": {"box1": dict(box), "box2": dict(box)}, "busy": [], "in_use": [], "loads": [],
                  "in_flight": [], "models": [{"id": "m", "host": "box1", "busy": False},
                                              {"id": "m", "host": "box2", "busy": False}], **changes}
        return health, {"data": [{"id": "m", "status": "running", "hosts": ["box1", "box2"]}]}

    def test_a_choice_shares_a_model_that_is_already_answering_someone(self):
        config = {"name": "box2", "plannerHost": "box2", "plannerEndpoint": "http://127.0.0.1:18150", "model": "m"}
        busy = [{"id": "m", "host": "box1", "busy": True}, {"id": "m", "host": "box2", "busy": True}]
        health, catalog = self.lab(in_flight=[{"model": "m"}], models=busy)
        chat = {"choices": [{"message": {"content": json.dumps({"why": "It is idle.", "host": "b"})}}]}
        with patch.object(planning, "local_call", side_effect=[health, catalog]):
            self.assertFalse(any(row["available"] for row in planning.models(config)))
        with patch.object(planning, "local_call", side_effect=[health, catalog, chat]):
            self.assertEqual(planning.choose_host(config, ["a", "b"], {"os": "any"})["host"], "b")
        # A benchmark still owns its box, and the router names that box in busy.
        for change in ({"busy": ["box1", "box2"]}, {"excluded": ["box1", "box2"]}, {"loads": [{"model": "x"}]}):
            health, catalog = self.lab(**change)
            with patch.object(planning, "local_call", side_effect=[health, catalog]):
                with self.assertRaises(ValueError):
                    planning.choose_host(config, ["a", "b"], {"os": "any"})

    def test_a_standby_answers_when_the_first_planner_cannot(self):
        config = {"name": "laptop", "plannerHost": "box2", "plannerStandby": ["box1", "box2"]}
        good = subprocess.CompletedProcess([], 0, stdout=json.dumps({"model": "m", "host": "b", "why": "Idle."}))
        down = subprocess.CompletedProcess([], 255, stdout="")
        for first in (down, subprocess.TimeoutExpired("ssh", 60),
                      subprocess.CompletedProcess([], 0, stdout="not json")):
            with patch("conductor_fleet.connections.ssh", side_effect=lambda name, _config: ["ssh", name]), \
                    patch("subprocess.run", side_effect=[first, good]) as run:
                self.assertEqual(planning.ask_planner(config, ["a", "b"], {"os": "any"})["host"], "b")
            self.assertEqual([call.args[0][1] for call in run.call_args_list], ["box2", "box1"])
        with patch("conductor_fleet.connections.ssh", side_effect=lambda name, _config: ["ssh", name]), \
                patch("subprocess.run", return_value=down) as run:
            with self.assertRaises(ValueError):
                planning.ask_planner(config, ["a", "b"], {"os": "any"})
        self.assertEqual(run.call_count, 2)
        endpoint = {**config, "plannerEndpoint": "http://127.0.0.1:1"}
        self.assertEqual(planning.planner_endpoint({**endpoint, "name": "box1"}), "http://127.0.0.1:1")
        self.assertIsNone(planning.planner_endpoint(endpoint))

    def test_two_jobs_with_one_machine_each_never_reach_the_model(self):
        config = {"advise": True, "name": "laptop", "plannerHost": "box2"}
        rows = {"mac": {**self.ready("mac"), "os": "macos"}, "box1": {**self.ready("box1"), "os": "linux"}}
        base = {"step": "build", "memory": settings.GIB, "disk": settings.GIB, "requires": [], "outputs": []}
        with patch.object(broker, "status", return_value={"machines": dict.fromkeys(rows, {}), "jobs": []}), \
                patch.object(broker, "host_summary", side_effect=lambda alias, *_: rows[alias]), \
                patch("conductor_fleet.planning.ask_planner") as ask:
            with ThreadPoolExecutor(2) as pool:
                picked = list(pool.map(lambda system: broker._model_host(
                    config, {**base, "os": system}, "ab" * 8), ("macos", "linux")))
        self.assertEqual(picked, ["mac", "box1"])
        ask.assert_not_called()

    def test_a_memory_wait_names_what_is_using_the_memory(self):
        def proc(name, gib):
            return {"pid": 1, "name": name, "residentBytes": 1, "footprintBytes": int(gib * settings.GIB)}
        machine = {"memoryTelemetry": {"processes": [
            proc("Notes", .3), proc("python", 1.5), proc("com.apple.Virtualization.VirtualMachine", 27),
            proc("python", 2), proc("/Users/x/secret", 9), proc("please close every other app now", 9), {"name": "bad", "footprintBytes": True}, "junk"]}}
        held = broker.memory_holders(machine)
        self.assertEqual([row["name"] for row in held], ["a virtual machine", "python"])
        self.assertEqual(broker.memory_holders({}), [])
        spec = {"os": "any", "step": "build", "memory": 4 * settings.GIB, "disk": settings.GIB}
        full = {**self.ready("a"), "memory": 0, "pressure": ["RAM reserve"], "holding": held}
        why = placement.decide([full], spec)["alternatives"][0]["blockers"]
        self.assertIn("RAM short by 4.0 GiB", why)
        self.assertIn("no room for a job of any size", why)
        self.assertIn("largest in memory: a virtual machine 27.0 GiB, python 3.5 GiB", why)
        self.assertEqual(placement.decide([{**self.ready("a"), "holding": held}], spec)["selected"], "a")
        shown = Mask({})._choices([{"host": "a", "blockers": why}])
        self.assertNotIn("python", json.dumps(shown))
        # The broker's own waiting jobs get the same note, in the list and in the one-line reason.
        job = {"id": "j", "state": "queued", "spec": {"os": "any", "decisions": [
            {"host": "a", "reason": "memory headroom", "memory": {"shortfallBytes": 2 * settings.GIB}},
            {"host": "b", "reason": "needs macos"}]}}
        rows = {"a": full, "b": {**self.ready("b"), "holding": held}}
        task = broker.explain_memory(broker.task_summary({}, job), rows)
        self.assertIn("a — RAM short by 2.0 GiB, no room for a job of any size, largest in memory: "
                      "a virtual machine 27.0 GiB", task["reason"])
        self.assertEqual(task["alternatives"][1]["blockers"], ["Requires macOS"])

    def test_standby_planners_are_checked_names(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CONDUCTOR_HOME": folder}):
            for value, valid in ((["box1"], True), ("box1", False), (["-oProxyCommand=x"], False)):
                (Path(folder) / "settings.json").write_text(json.dumps({"plannerHost": "box2", "plannerStandby": value}))
                if valid:
                    self.assertEqual(settings.load()["plannerStandby"], value)
                else:
                    with self.assertRaises(ValueError):
                        settings.load()

    def test_past_runs_count_only_finished_work_of_the_same_project(self):
        def job(state, project, seconds):
            return {"state": state, "host": "strix1", "updated": 100 + seconds,
                    "spec": {"project": project, "phaseHistory": [{"phase": "executing", "at": 100}]}}
        jobs = [job("succeeded", "demo", 9), job("failed", "demo", 1), job("succeeded", "else", 2)]
        self.assertEqual(broker.past_runs(jobs, "demo"), {"strix1": [9]})

    def test_a_submission_waits_for_the_model_then_stops(self):
        busy = broker.Waiting("The model is unavailable. Nothing was placed.")
        with patch.object(broker.time, "sleep") as sleep:
            with patch.object(broker, "_model_host", side_effect=[busy, busy, "strix2"]):
                self.assertEqual(broker._await_model({}, {}, "ab" * 8, "demo", 60), "strix2")
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10])
            sleep.reset_mock()
            with patch.object(broker, "_model_host", side_effect=ValueError("requires windows")) as asked, \
                    self.assertRaises(ValueError):
                broker._await_model({}, {}, "ab" * 8, "demo", 60)
            asked.assert_called_once()
            with patch.object(broker, "_model_host", side_effect=busy), self.assertRaises(broker.Waiting):
                broker._await_model({}, {}, "ab" * 8, "demo", 0)
            sleep.assert_not_called()

    def ready(self, name):
        return {"name": name, "os": "linux", "at": time.time(), "online": True, "slots": 1,
                "memory": 8 * settings.GIB, "disk": 20 * settings.GIB, "tools": [],
                "route": {"kind": "lan"}}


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
