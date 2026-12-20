import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from conductor_fleet import broker, editor, observation, projects


class EditorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.root = self.base/"work"
        self.project = self.root/"sample"
        self.project.mkdir(parents=True)
        self.cfg = {"name":"laptop", "roots":[str(self.root)]}
        self.now = time.time()
        self.env = patch.dict(os.environ, {"CONDUCTOR_HOME":str(self.base/"state")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.item = projects.project(self.project)

    def test_mcp_heartbeat_is_scoped_and_expires(self):
        out = io.StringIO()
        request = json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}})
        with patch("sys.stdin",io.StringIO(request+"\n")), contextlib.redirect_stdout(out):
            editor.serve(self.cfg,"codex",self.project)
        self.assertEqual(len(editor.editors()),1)
        self.assertEqual(editor.editors()[0]["editor"],"codex")
        self.assertNotIn(str(self.root),json.dumps(editor.editors()))
        self.assertNotIn("project",out.getvalue())
        with patch("time.time",return_value=self.now+120):
            self.assertFalse(editor.editors())
        with self.assertRaises(ValueError):
            editor.join(self.cfg, "codex", self.base)

    def test_process_project_needs_a_fresh_reading_and_inventory_match(self):
        item = {"project":"sample","harness":"claude","state":"thinking","updated":self.now,
                "title":"private text","sessionId":"never-share","cwd":str(self.project)}
        other = [{**item,"updated":self.now-3600}, {**item,"project":"unregistered"},
                 {**item,"harness":"chatgpt-app","state":"idle"}, {**item,"updated":None}]
        snapshot = {"machines":{"laptop":{"at":self.now,"agentSessions":[item,*other]}}, "jobs":[]}
        state = broker.project_status(self.cfg,snapshot)
        rows = [{"name":"laptop","online":True,"at":self.now,"volumes":[],"editors":[],
                 "projects":[self.item],"sync":{}}]
        view = observation.overview(self.cfg,state,rows,[])
        self.assertEqual(len(view["editors"]),1)
        self.assertEqual(view["editors"][0]["id"],self.item["id"])
        self.assertEqual(view["editors"][0]["editor"],"Claude Code")
        self.assertEqual(view["editors"][0]["source"],"observed")
        content = json.dumps(view)
        for token in ("unregistered","private text","never-share",str(self.root),"agentSessions","pulses"):
            self.assertNotIn(token, content)

    def test_peer_heartbeat_cannot_claim_a_different_machine(self):
        item = {"id":self.item["id"], "editor":"zed", "host":"laptop", "name":"spoof", "at":self.now}
        rows = [{"name":"peer","online":True,"at":self.now,"volumes":[],"editors":[],
                 "projects":[self.item],"sync":{},"connections":[item]}]
        view = observation.overview(self.cfg,{"hosts":[],"tasks":[]},rows,[])
        self.assertEqual(len(view["editors"]),1)
        self.assertEqual(view["editors"][0]["name"],"sample")
        self.assertEqual(view["editors"][0]["host"],"peer")
        self.assertIsNone(view["editors"][0]["id"])
        self.assertFalse(view["editors"][0]["local"])
        self.assertNotIn("spoof",json.dumps(view))
