from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from conductor_fleet import broker, decisions, desktop, settings
from conductor_fleet.mask import Mask


class ThoughtRecord(unittest.TestCase):
    def test_a_path_or_command_is_not_a_thought(self):
        self.assertEqual(decisions.clean_thought("strix2 has room and the resident model stays loaded"),
                         "strix2 has room and the resident model stays loaded")
        self.assertEqual(decisions.clean_thought("look in /Users/ian/secret"), "")
        self.assertEqual(decisions.clean_thought("run `python -c` now"), "")
        self.assertTrue(decisions.clean_thought("word " * 80).endswith("word") or
                        len(decisions.clean_thought("word " * 80)) <= 400)

    def test_direction_keeps_the_decision_and_drops_the_command(self):
        spec = {"argv": ["python3", "-c", "print(1)"], "project": "/Users/ian/secret",
                "directionDecision": {"attempted": True, "succeeded": True, "rulesOnly": False,
                                      "source": "model", "why": "prefer the quieter box"},
                "placementIntent": {"preferred_host": "strix2", "allowed_fallbacks": ["strix1", "strix2"],
                                    "if_blocked": "return_to_planner", "source": "model"},
                "placementTrace": [{"host": "strix2", "result": "admitted", "reason": "ready"},
                                   {"host": "strix1", "result": "unused", "reason": "ready"}]}
        shown = decisions.project_direction(spec)
        text = json.dumps(shown)
        self.assertNotIn("argv", text)
        self.assertNotIn("/Users", text)
        self.assertNotIn("python", text)
        self.assertEqual(shown["preferredHost"], "strix2")
        self.assertEqual(shown["fallbacks"], ["strix1"])
        self.assertEqual(shown["why"], "prefer the quieter box")
        self.assertEqual(shown["considered"][0]["result"], "admitted")
        self.assertFalse(shown["rulesOnly"])

    def test_rules_only_phrase_stays_on_a_failed_model(self):
        shown = decisions.project_direction({"directionDecision": {
            "attempted": True, "succeeded": False, "rulesOnly": True, "source": "rules",
            "reason": "rules-only fallback"}})
        self.assertTrue(shown["rulesOnly"])
        self.assertEqual(shown["reason"], "rules-only fallback")
        refused = decisions.project_direction({"directionDecision": {
            "attempted": False, "succeeded": False, "rulesOnly": False, "reason": "policy refused"}})
        self.assertFalse(refused["rulesOnly"])
        self.assertEqual(refused["reason"], "policy refused")

    def test_feed_shows_live_thinking_and_keeps_history(self):
        view = {"editors": [{"editor": "Grok", "name": "conductor-fleet", "host": "mbp",
                             "activity": "thinking", "at": 20, "title": "private prompt"}],
                "tasks": [{"id": "job", "project": "conductor-fleet", "state": "queued", "updated": 30,
                           "host": None, "direction": decisions.project_direction({
                               "directionDecision": {"attempted": True, "succeeded": True, "source": "model",
                                                     "why": "strix2 is the better fit"},
                               "placementIntent": {"preferred_host": "strix2", "allowed_fallbacks": ["strix1"],
                                                   "if_blocked": "wait", "source": "model"}}),
                           "alternatives": []}]}
        shown = decisions.feed(view)
        self.assertEqual(shown["live"][0]["activity"], "thinking")
        self.assertNotIn("private prompt", json.dumps(shown))
        self.assertEqual(shown["live"][1]["preferredHost"], "strix2")
        self.assertEqual(shown["history"][0]["thinking"], "strix2 is the better fit")
        hidden = decisions.feed(view, hide_notes=True)
        self.assertEqual(hidden["history"][0]["thinking"], "")
        self.assertFalse(any(item.get("kind") == "plan" for item in hidden["history"]))

    def test_a_plan_preview_is_remembered_without_the_brief(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {"CONDUCTOR_HOME": root}):
                record = decisions.from_plan({"at": 50, "planner": "halogen", "thinking": "Run the checks first.",
                                              "notes": ["Model busy"], "brief": "print the secret",
                                              "steps": [{"id": "test", "name": "Run automated checks",
                                                         "placement": {"selected": "strix1",
                                                                       "explanation": "strix1 meets every requirement"}}]})
                self.assertNotIn("secret", json.dumps(record))
                with closing(decisions.store.connect()) as db:
                    decisions.remember(db, record)
                again = decisions.recent()
                self.assertEqual(again[0]["thinking"], "Run the checks first.")
                self.assertEqual(again[0]["steps"][0]["host"], "strix1")

    def test_privacy_renames_the_machine_and_drops_the_thought(self):
        state = {"local": "mbp", "unavailable": [], "controllers": [], "editors": [
                    {"activity": "thinking", "name": "secret", "editor": "Grok", "host": "strix1"}],
                 "space": {"moves": []}, "projects": [], "sync": [], "volumes": [], "archives": [], "models": [],
                 "hosts": [{"name": "strix1", "kind": "compute", "label": "Strix", "models": [], "online": True, "tools": []}],
                 "tasks": [{"id": "job-1", "project": "secret", "step": "linux build", "host": "strix1", "pin": None,
                            "state": "running", "reason": "because /Users/ian", "explanation": "because /Users/ian",
                            "direction": {"why": "use the quiet box", "preferredHost": "strix1", "fallbacks": [],
                                          "considered": [{"host": "strix1", "result": "admitted", "reason": "ready"}]},
                            "alternatives": []}]}
        masked = Mask({}).present(state)
        self.assertEqual(masked["editors"], [])
        task = masked["tasks"][0]
        self.assertEqual(task["explanation"], "")
        self.assertEqual(task["direction"]["why"], "")
        self.assertNotEqual(task["direction"]["preferredHost"], "strix1")
        shown = decisions.feed(masked, [{"kind": "plan", "thinking": "secret", "project": "secret"}], hide_notes=True)
        self.assertNotIn("secret", json.dumps(shown))
        self.assertNotIn("strix1", json.dumps(shown))

    def test_broker_summary_projects_direction_for_the_window(self):
        job = {"id": "a" * 16, "state": "queued", "host": None, "created": 1, "updated": 2, "spec": {
            "project": "conductor-fleet", "os": "linux", "memory_bytes": 1, "disk_bytes": 1, "argv": ["make"],
            "directionDecision": {"attempted": True, "succeeded": True, "source": "model", "rulesOnly": False,
                                  "why": "strix2 is quieter"},
            "placementIntent": {"preferred_host": "strix2", "allowed_fallbacks": ["strix1"],
                                "if_blocked": "return_to_planner", "source": "model"}}}
        summary = broker.task_summary({}, job)
        self.assertEqual(summary["direction"]["preferredHost"], "strix2")
        self.assertNotIn("make", json.dumps(summary["direction"]))

    def test_the_window_state_includes_the_trail(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            with patch.dict(os.environ, {"CONDUCTOR_HOME": str(home)}):
                (home / "settings.json").write_text(json.dumps({"name": "mbp", "client": True, "backend": "buildctl"}))
                app = desktop.Desktop(settings.load(), False)
                sample = {"hosts": [{"name": "aimacmini"}], "projects": [], "connected": False,
                          "volumes": [], "tasks": [], "editors": [
                              {"editor": "Grok", "name": "conductor-fleet", "host": "mbp", "activity": "thinking", "at": 1}]}
                with patch.object(app.monitor, "read", return_value=sample):
                    view = app.view()
                self.assertEqual(view["decisions"]["live"][0]["editor"], "Grok")
                self.assertEqual(view["decisions"]["live"][0]["activity"], "thinking")
