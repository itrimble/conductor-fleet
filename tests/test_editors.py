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

    def test_multi_root_request_tracks_only_local_registered_projects(self):
        second = self.root/"A new project"
        nested = second/"nested"
        nested.mkdir(parents=True)
        init = {"jsonrpc":"2.0","id":1,"method":"initialize",
                "params":{"capabilities":{"roots":{"listChanged":True}}}}
        roots = [self.project.as_uri(),second.as_uri(),nested.as_uri(),self.root.as_uri(),
                 "file://server/share","file:relative","https://example.org/demo",self.base.as_uri(),
                 self.root.as_uri()+"/%2e%2e/escape",self.project.as_uri()+"?secrets",None,{},3]
        result = {"jsonrpc":"2.0","id":"workspace-1","result":{"roots":[{"uri":u} for u in roots]}}
        messages = [init, {"method":"notifications/initialized","jsonrpc":"2.0"},result,
                    {"method":"notifications/roots/list_changed","jsonrpc":"2.0"},
                    {**result,"id":"workspace-2","result":{"roots":[]}},
                    result, {"method":"ping","id":2,"jsonrpc":"2.0"}]
        out = io.StringIO()
        with patch.object(Path,"cwd",return_value=self.base):
            space = editor.Workspace(self.cfg,"vscode",None)
        self.assertEqual(space.current,())
        with patch("sys.stdin",io.StringIO("".join(json.dumps(m)+"\n" for m in messages))), \
             contextlib.redirect_stdout(out):
            editor._serve(self.cfg,space)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies],[1,"workspace-1","workspace-2",2])
        self.assertTrue(all(x["method"] == "roots/list" for x in replies[1:3]))
        self.assertEqual({x["name"] for x in editor.editors()},{second.name,self.project.name})
        self.assertEqual(space.current,())
        self.assertFalse(space.identities)
        self.assertNotIn(str(self.base),out.getvalue())

    def test_explicit_project_cannot_be_swapped_by_a_client(self):
        space = editor.Workspace(self.cfg,"codex",self.project)
        space.accept({"jsonrpc":"2.0","method":"initialize","params":{"capabilities":{"roots":{}}}})
        self.assertFalse(space.offered)
        self.assertEqual(space.identities,{self.item["id"]})
        with self.assertRaises(ValueError):
            editor.Workspace(self.cfg,"codex",self.base)

    def test_context_filters_work_and_hides_paths_and_private_fields(self):
        view = {"local":"laptop","projects":[{**self.item,"hosts":["laptop"],"local":True}],
                "editors":[{"editor":"Cursor","name":"sample","source":"connected","host":"laptop","args":"private"}],
                "tasks":[{"id":"work","project":"sample","state":"queued","reason":"short of disk","argv":"private"},
                         {"id":"other","project":"private","state":"running"},
                         {"id":"past","project":"sample","state":"failed"}],
                "sync":[{"state":"blocked","projects":["sample"],"conflicts":2,"paths":["private"]},
                        {"state":"current","projects":["sample"]},{"state":"blocked","projects":["private"]}],
                "volumes":[{"host":"laptop","role":"system","online":True,"free":7,"reserve":10,"total":100}],
                "connected":True,"at":self.now,"hosts":[]}
        result = editor.invoke("fleet_workspace",{},view,{self.item["id"]})
        self.assertNotIn("private",json.dumps(result))
        self.assertNotIn(str(self.root),json.dumps(result))
        self.assertEqual(result["localDiskShortfallBytes"],3)
        info = result["projects"][0]
        self.assertEqual([j["id"] for j in info["work"]],["work"])
        self.assertEqual(info["work"][0]["reason"],"short of disk")
        self.assertEqual(info["syncIssues"][0]["conflicts"],2)
        self.assertEqual(info["editors"][0]["editor"],"Cursor")
        self.assertFalse(editor.invoke("fleet_workspace",{},view)["projects"])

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
        self.assertEqual(view["editors"][0]["activity"],"thinking")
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
