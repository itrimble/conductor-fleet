import io
import json
import os
from contextlib import redirect_stdout, closing
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class ApprovedTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.path = self.base/"projects"/"app"
        self.path.mkdir(parents=True)
        self.env = patch.dict(os.environ, {"CONDUCTOR_HOME": str(self.base/"settings")})
        self.env.start()
        self.addCleanup(self.env.stop)
        from conductor_fleet import settings
        self.cfg = {"name":"studio","roots":[str(self.path.parent)]}
        settings.put_json(settings.home()/"settings.json", self.cfg)
        self.params = ["run","--project", str(self.path), "--save-as","Unit tests",
                       "--memory","1","--disk","2","--requires","python3","--",
                       sys.executable,"-c","print('test-output')"]

    def save(self):
        from conductor_fleet import cli
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(self.params),0)
        return json.loads(output.getvalue())

    def test_save_has_no_execution_side_effect_and_exports_no_arguments(self):
        from conductor_fleet import recipes, settings
        with patch("conductor_fleet.coordinator.submit",side_effect=AssertionError):
            entry = self.save()
        self.assertTrue(entry["saved"])
        items = recipes.listing(self.cfg)
        self.assertEqual(len(items),1)
        self.assertEqual(items[0]["title"], "Unit tests")
        self.assertNotIn("test-output",json.dumps(items))
        self.assertNotIn(str(self.path),json.dumps(items))
        self.assertFalse((settings.home()/"queue.sqlite").exists())

    def test_queue_duplicate_request_is_one_receipt(self):
        from conductor_fleet import recipes, store
        for command in (["init","-q"],["add","run.py"]):
            (self.path/"run.py").write_text("print('example')")
            subprocess.run(["git","-C",str(self.path),*command],check=True)
        item = self.save()["task"]
        payload = {"project":item["project"], "id":item["id"],"request":"12ab"*4}
        with patch("conductor_fleet.observation.guard_all", return_value=None), \
                patch("conductor_fleet.connections.sessions", return_value={"available":False,"items":[]}), \
                patch("conductor_fleet.storage.workspace",return_value=self.base/"work"):
            (self.base/"work").mkdir()
            a = recipes.enqueue(self.cfg,payload)
            b = recipes.enqueue(self.cfg,payload)
        self.assertEqual(a,b)
        self.assertEqual(a["state"],"queued")
        with closing(store.connect()) as db:
            self.assertEqual(db.execute("select count(*) from task").fetchone()[0],1)

    def test_renamed_root_changed_settings_or_custom_command_are_refused(self):
        from conductor_fleet import recipes
        item = self.save()["task"]
        req = {"project":item["project"], "id":item["id"],"request":"abcd"*4}
        for bad in ({**req,"id":"../bin"},{**req,"argv":["other"]},
                    {**req,"project":"0"*16},{**req,"request":None}):
            with self.assertRaises(ValueError):
                recipes.enqueue(self.cfg,bad)
        with self.assertRaises(ValueError):
            recipes.enqueue({**self.cfg,"backend":"buildctl"},req)
        self.path.rename(self.path.with_name("other"))
        self.path.mkdir()
        with self.assertRaises(ValueError):
            recipes.enqueue(self.cfg,req)

    def test_restart_of_ambiguous_broker_submission_is_prevented(self):
        from conductor_fleet import recipes,settings
        self.cfg.update(backend="buildctl",buildctl="/bin/mock")
        settings.put_json(settings.home()/"settings.json",self.cfg)
        item = self.save()["task"]
        req = {"project":item["project"], "id":item["id"],"request":"fabe"*4}
        with patch("conductor_fleet.broker.invoke", side_effect=RuntimeError) as launch:
            with self.assertRaises(RuntimeError):
                recipes.enqueue(self.cfg,req)
            self.assertEqual(recipes.enqueue(self.cfg,req)["state"],"check receipt")
            self.assertEqual(launch.call_count,1)
