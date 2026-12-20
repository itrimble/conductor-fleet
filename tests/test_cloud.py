import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from conductor_fleet import accounts, cloud, settings


class Access(unittest.TestCase):
    def test_off_by_default_and_metadata_only(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, CONDUCTOR_HOME=folder), \
                patch.object(accounts, "executable", return_value="/usr/bin/tool"), \
                patch.object(accounts,"auth") as auth:
            config = settings.load()
            accounts.scan(config, True)
            auth.assert_not_called()
            accounts.consent(config, True)
            auth.return_value = {"signedIn":True,"plan":"Max"}
            self.assertTrue(accounts.scan(config, True))
            self.assertEqual(auth.call_count, 3)
            accounts.consent(config, False)
            self.assertEqual(accounts.scan(config), [])
            self.assertEqual(json.loads((Path(folder)/"plans.json").read_text()), [])

    def test_whitelist(self):
        auth = {"subscriptionType":"max","loggedIn":True, "authMethod":"claude.ai",
                "email":"private","account":"private","apiKey":"private"}
        response = Mock(returncode=0,stdout=json.dumps(auth))
        with patch("subprocess.run",return_value=response):
            self.assertEqual(accounts.auth("claude","exe","."), {"account":"Claude","plan":"Max","signedIn":True})
        self.assertIsNone(accounts.plan("unknown-plan-private"))
        window = {"usedPercent":30,"resetsAt":123,"windowDurationMins":300,"extra":"private"}
        result = accounts.limits({"rateLimits":{"primary":window,"secondary":{"usedPercent":-1},"key":"private"}})
        self.assertEqual(result,[{"used":30,"reset":123,"minutes":300}])


class Fallback(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        env = patch.dict(os.environ, CONDUCTOR_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.task = {"os":"linux","memory":10,"disk":20,"argv":["check"]}
        self.policy = {"enabled":True,"provider":"gh","workflow":"build.yml",
                       "repository":"example/tool","ref":"main","taskDigest":cloud.fingerprint(self.task),
                       "commit":"0"*40,"dailyLimit":1,"project":str(self.root)}
        self.config = {**settings.load(),"discoverPlans":True, "cloudProfiles":{"approved":self.policy}}
        settings.put_json(self.root/"settings.json", self.config)
        self.host = {"name":"local","os":"linux","online":True,"slots":1,"at":time.time(),
                     "memory":100,"disk":30}
        self.view = {"connected":True, "at":time.time(),"inventoryAt":time.time(),
                     "tasks":[], "hosts":[self.host]}
        for target in (patch.object(cloud,"checkout"), patch.object(cloud,"available"),
                       patch.object(cloud.observation,"guard_all",return_value=""),
                       patch.object(cloud.observation,"snapshot",return_value=self.view)):
            target.start()
            self.addCleanup(target.stop)

    def test_no_provider_by_default(self):
        self.assertFalse(cloud.candidate({},self.root,self.task,None,True)["dispatch"])
        for policy in ({}, {"discoverPlans":True}, {**self.config, "discoverPlans":False}):
            with self.assertRaises(ValueError):
                cloud.candidate(policy,self.root,self.task,"approved")
        for edit in ({"ref":"../main"},{"provider":"command"},{"dailyLimit":100},{"enabled":False},
                     {"workflow":"other/workflow.yml"},{"repository":"-x/y"}):
            with self.assertRaises(ValueError):
                cloud.validate({**self.policy,**edit})

    def test_fresh_telemetry_and_idle_scope(self):
        self.assertIsNone(cloud.candidate(self.config,self.root,self.task,"approved"))
        for state in ({"connected":False},{"unavailable":["worker"]},{"inventoryAt":0},
                      {"tasks":[{"project":self.root.name,"state":"queued"}]}):
            with self.assertRaises(ValueError):
                cloud.capacity(self.config,self.root,self.task,{**self.view,**state})
        with self.assertRaises(ValueError):
            cloud.candidate(self.config,self.root,{**self.task,"memory":14},"approved")

    def test_handoff_once_and_verify(self):
        self.host["disk"] = 0
        result = {"state":"submitted","run":87}
        with patch.object(cloud,"dispatch",return_value=result) as request:
            r = cloud.candidate(self.config,self.root,self.task,"approved")
            self.assertEqual(r,cloud.candidate(self.config,self.root,self.task,"approved"))
            request.assert_called_once_with(self.policy)
            self.assertNotIn("argv", json.dumps(r))
        data = {"id":87, "event":"workflow_dispatch","head_sha":"0"*40,"path":".github/workflows/build.yml",
                "status":"completed","conclusion":"success"}
        with patch.object(cloud,"github",return_value={"id":87}):
            with self.assertRaises(ValueError):
                cloud.reconcile(self.config,r["id"])
        with patch.object(cloud,"github",return_value=data):
            self.assertEqual(cloud.reconcile(self.config,r["id"])["state"],"succeeded")

    def test_uncertain_does_not_rerun_or_dispatch_a_second_task(self):
        self.host["memory"] = 0
        with patch.object(cloud,"dispatch",side_effect=TimeoutError()) as request:
            self.assertEqual(cloud.candidate(self.config,self.root,self.task,"approved")["state"],"uncertain")
            self.assertEqual(cloud.candidate(self.config,self.root,self.task,"approved")["state"],"uncertain")
            self.policy["commit"] = "1"*40
            settings.put_json(self.root/"settings.json", self.config)
            with self.assertRaisesRegex(ValueError,"24-hour"):
                cloud.candidate(self.config,self.root,self.task,"approved")
            request.assert_called_once()
