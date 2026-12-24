"""Which machine may take a job, and where it goes when that machine gets busy."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from conductor_fleet import broker, decisions, placement, planning
from conductor_fleet.settings import GIB

ID = "ab" * 8


def machine(name, system="macos", version=None, **changes):
    return {"name": name, "os": system, "macos": version, "at": time.time(), "online": True, "slots": 1,
            "memory": 8 * GIB, "disk": 20 * GIB, "tools": [], "route": {"kind": "lan"}, **changes}


def ran(host, seconds=30, argv=("make", "app"), state="succeeded", **spec):
    return {"state": state, "host": host, "updated": 100 + seconds, "spec": {
        "project": "app", "argv": list(argv), "phaseHistory": [{"phase": "executing", "at": 100}], **spec}}


class Moves(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "app"
        self.root.mkdir()
        self.jobs, self.asked, self.support, self.ordered, self.answers = [], [], True, True, None
        self.config = {"advise": True, "name": "laptop", "plannerHost": "box"}
        self.spec = {"os": "macos", "step": "build", "memory": 2 * GIB, "disk": GIB, "requires": [],
                     "outputs": ["App.zip"], "argv": ["make", "app"], "pin": None, "min_macos": "26.0"}
        for target in (patch.dict(os.environ, CONDUCTOR_HOME=folder.name),
                       patch("conductor_fleet.observation.guard_all", return_value=None),
                       patch.object(broker, "binary", return_value="buildctl"),
                       patch.object(broker, "status", side_effect=lambda *_: {
                           "machines": dict.fromkeys(self.hosts, {}), "jobs": self.jobs, "inOrder": self.ordered}),
                       patch.object(broker, "host_summary", side_effect=lambda name, *_: self.hosts[name]),
                       patch.object(planning, "ask_planner", side_effect=self.ask),
                       patch.object(broker.subprocess, "run", side_effect=self.run_broker)):
            target.start()
            self.addCleanup(target.stop)

    def ask(self, _config, names, summary, identity=None):
        self.asked.append((list(names), summary, identity))
        if self.answers is None:
            raise ValueError("The model is unavailable.")
        return {"model": "m", "host": next(a for a in self.answers if a in names), "why": "It is idle."}

    def run_broker(self, args, **_):
        if "--help" in args:
            return subprocess.CompletedProcess(args, 0, stdout="--in-order" if self.support else "--host")
        self.sent = args
        return subprocess.CompletedProcess(args, 0)

    def fleet(self, *hosts):
        self.hosts = {host["name"]: host for host in hosts}

    def submit(self, **changes):
        broker.invoke(self.config, self.root, {**self.spec, **changes}, key=ID)
        hosts = [self.sent[i + 1] for i, word in enumerate(self.sent) if word == "--host"]
        return hosts, "--in-order" in self.sent

    def test_reads_the_macos_version(self):
        for text, expected in (("Tahoe 26.6.2", 26), ("Golden Gate 27.2", 27), ("macOS 15", 15), (None, None), ("x", None)):
            self.assertEqual(broker.macos_major({"os_family": "macos", "os": text}), expected)
        self.assertIsNone(broker.macos_major({"os_family": "linux", "os": "Ubuntu 26.04"}))

    def test_an_app_for_an_older_macos_is_built_on_a_mac_that_is_old_enough(self):
        self.fleet(machine("new", version=27), machine("old", version=26))
        self.assertEqual(self.submit(), (["old"], False))
        self.assertEqual(self.asked, [])
        # Without a stated version, or when no Mac is old enough, both may take it.
        self.answers = ["new", "old"]
        self.assertEqual(self.submit(min_macos=None)[0], ["new", "old"])
        self.assertEqual(self.submit(min_macos="15")[0], ["new", "old"])

    def test_it_waits_for_the_right_mac(self):
        self.fleet(machine("new", version=27), machine("old", version=26, memory=0))
        with self.assertRaises(broker.Waiting) as waiting:
            self.submit()
        self.assertIn("new — its newer macOS can make an app that will not open on macOS 26.0", str(waiting.exception))

    def test_a_newer_mac_that_already_made_this_app_correctly_may_do_it_again(self):
        self.fleet(machine("new", version=27), machine("old", version=26))
        self.answers = ["new", "old"]
        for job, allowed in ((ran("new", min_macos="26.0"), True), (ran("new", min_macos="27"), False), (ran("new"), False),
                             (ran("new", min_macos="26", state="failed"), False),
                             (ran("new", min_macos="26", argv=["other"]), False)):
            self.jobs = [job]
            self.assertEqual("new" in self.submit()[0], allowed, job)

    def test_the_rule_holds_without_the_model(self):
        self.fleet(machine("new", version=27), machine("old", version=26), machine("older", version=26))
        self.assertEqual(self.submit(), (["old", "older"], False))
        self.config["advise"] = False
        self.assertEqual(self.submit(), (["old", "older"], False))

    def test_a_waiting_job_may_move_along_the_order_the_model_gave(self):
        self.fleet(machine("a"), machine("b"), machine("c"), machine("busy", memory=0), machine("held", paused=True),
                   machine("linux", "linux"), machine("off", online=False))
        self.answers = ["c", "a", "b"]
        self.assertEqual(self.submit(min_macos=None), (["c", "a", "b", "busy"], True))
        self.assertEqual([names for names, *_ in self.asked], [["a", "b", "c"], ["a", "b"]])
        self.assertEqual([identity for *_, identity in self.asked], [ID, None])

    def test_the_only_free_machine_can_still_give_way(self):
        self.fleet(machine("a"), machine("b", slots=0))
        self.assertEqual(self.submit(min_macos=None), (["a", "b"], True))

    def test_an_older_broker_gets_one_machine_as_before(self):
        self.support = False
        self.fleet(machine("a"), machine("b"), machine("c"))
        self.answers = ["c", "a", "b"]
        self.assertEqual(self.submit(min_macos=None), (["c"], False))
        self.assertEqual(len(self.asked), 1)

    def test_the_running_broker_must_say_it_keeps_the_order(self):
        # A new command can talk to a broker that has not been restarted.
        self.ordered = False
        self.fleet(machine("a"), machine("b"))
        self.answers = ["b", "a"]
        self.assertEqual(self.submit(min_macos=None), (["b"], False))
        self.assertEqual(decisions.remembered_choice(ID)["others"], [])

    def test_a_mac_that_cannot_do_the_job_does_not_rule_out_the_newer_one(self):
        for change in ({"online": False}, {"paused": True}, {"tools": []}):
            self.fleet(machine("new", version=27, tools=["xcodebuild"]),
                       machine("old", version=26, **{"tools": ["xcodebuild"], **change}))
            self.assertEqual(self.submit(requires=["xcodebuild"]), (["new"], False), change)

    def test_a_busy_right_mac_is_still_named_when_the_model_is_off(self):
        self.config["advise"] = False
        for change in ({"memory": 0}, {"at": 0}):
            self.fleet(machine("new", version=27), machine("old", version=26, **change), machine("linux", "linux"))
            self.assertEqual(self.submit(), (["old"], False), change)

    def test_a_named_machine_is_never_changed(self):
        self.fleet(machine("new", version=27), machine("old", version=26))
        self.assertEqual(self.submit(pin="new"), (["new"], False))

    def test_a_move_is_shown_as_a_move(self):
        self.fleet(machine("a"), machine("b"))
        self.answers = ["b", "a"]
        self.submit(min_macos=None)
        def shown(host, state="running", reason="CPU busy"):
            return broker.task_summary(self.config, {"id": ID, "state": state, "host": host, "spec": {
                "project": "app", "hosts": ["b", "a"], "decisions": [{"host": "b", "reason": reason}] if reason else []}})["direction"]
        self.assertEqual([(row["host"], row["result"], row["reason"]) for row in shown("a")["considered"]],
                         [("b", "refused", "CPU busy"), ("a", "admitted", "next on the list")])
        self.assertEqual(shown("a", reason=None)["considered"][0]["reason"], "no reason recorded")
        self.assertEqual((shown("b")["considered"], shown(None, "queued")["fallbacks"]), ([], ["a"]))
        self.assertIsNone(shown("stranger"))
        # A choice saved by an earlier version has no list.
        path = Path(os.environ["CONDUCTOR_HOME"]) / "choices" / f"{ID}.json"
        path.write_text(json.dumps({"model": "m", "host": "b", "why": ""}))
        self.assertEqual(decisions.remembered_choice(ID)["others"], [])

    def test_past_times_count_only_when_every_machine_has_them(self):
        self.fleet(machine("a"), machine("b"))
        self.answers = ["a", "b"]
        def times():
            self.asked.clear()
            self.submit(min_macos=None)
            return {name: row.get("typicalSeconds") for name, row in self.asked[0][1]["machines"].items()}
        self.jobs = [ran("a", 30)]
        self.assertEqual(times(), {"a": None, "b": None})
        self.jobs += [ran("b", 1, argv=["true"])]
        self.assertEqual(times(), {"a": None, "b": None})
        self.jobs += [ran("b", 50)]
        self.hosts["off"] = machine("off", online=False)
        self.assertEqual(times(), {"a": 30, "b": 50})

    def test_only_conditions_that_pass_make_a_later_choice(self):
        spec = {**self.spec, "min_macos": None}
        rows = placement.decide([machine("full", pressure=["RAM reserve"], memory=0), machine("lab", benchmark=True),
                                 machine("held", paused=True), machine("bare", tools=[]), machine("linux", "linux")], spec)
        self.assertEqual(placement.later(rows["alternatives"]), ["full", "lab"])


if __name__ == "__main__":
    unittest.main()
