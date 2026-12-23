import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error
import urllib.request

from conductor_fleet import desktop, settings, updates


class WindowChecks(unittest.TestCase):
    def test_native_owner_reaches_navigation_delegate(self):
        owner = SimpleNamespace(smoke=True)
        with patch.object(sys,"platform","darwin"),patch("conductor_fleet.mac.present",autospec=True) as native:
            desktop.launch("http://127.0.0.1:1/example/",owner)
        native.assert_called_once_with("http://127.0.0.1:1/example/",owner)

    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        env = patch.dict(os.environ,CONDUCTOR_HOME=str(Path(self.root.name).resolve()/"user"))
        env.start()
        self.addCleanup(env.stop)

    def local(self, privacy=True):
        app = desktop.Desktop(settings.load(), privacy)
        server, url = desktop.server(app)
        thread = threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.01},daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return url

    def post(self, url, route, payload, origin=None):
        headers = {"Content-Type":"application/json","X-Conductor":"desktop",
                   "Origin":origin or url.rsplit("/",2)[0]}
        req = urllib.request.Request(url+route, headers=headers, data=json.dumps(payload).encode())
        try:
            with urllib.request.urlopen(req,timeout=4) as response:
                return response.status,json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code,json.loads(error.read())

    def test_private_presentation_is_readonly(self):
        url = self.local()
        for route in ("submit","storage-policy","accounts","editor-links","apply-update"):
            self.assertEqual(self.post(url,route,{"version":"1.0.0"})[0],403,route)
        self.assertEqual(self.post(url,"plan",{},origin="https://example.org")[0],403)
        with urllib.request.urlopen(url+"tasks.js",timeout=3) as response:
            self.assertIn(b"taskList",response.read())

    def test_only_local_editor_names_and_flags_are_accepted(self):
        url = self.local(privacy=False)
        with patch("conductor_fleet.registration.update") as change, \
             patch("conductor_fleet.registration.listing",return_value=[]) as listing:
            self.assertEqual(self.post(url,"editor-links",{}),(200,{"clients":[]}))
            for data in [{"path":"secret"},{"editor":"codex","remove":1},{"editor":"codex","remove":False,"x":1}]:
                self.assertEqual(self.post(url,"editor-links",data)[0],400)
            change.assert_not_called()
            self.assertEqual(self.post(url,"editor-links",{"editor":"codex","remove":False})[0],200)
            change.assert_called_once_with("codex",False,apply=True)
            self.assertEqual(listing.call_count,2)

    def test_browser_cannot_choose_a_package_or_switch_versions(self):
        url = self.local(False)
        with patch.object(updates, "apply") as install, patch.object(updates, "fetch",return_value={}), \
                patch.object(updates,"destination",return_value=Path("/installed")), \
                patch.object(updates,"verify",return_value={"version":"1.2.3"}):
            for payload in ({"version":"1.2.2"}, {"version":"1.2.3","path":"/chosen"}, {"rollback":True}):
                self.assertNotEqual(self.post(url,"apply-update",payload)[0],200)
            install.assert_not_called()
            install.return_value={"restart":True,"version":"1.2.3","target":"private"}
            code,res = self.post(url,"apply-update",{"version":"1.2.3"})
            self.assertEqual((code,res),(200,{"restart":True,"version":"1.2.3"}))
            self.assertEqual(install.call_count,1)

    def test_client_view_keeps_names_and_refuses_changes(self):
        home = Path(os.environ["CONDUCTOR_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home/"settings.json").write_text(json.dumps({
            "name":"mbp","client":True,"backend":"buildctl","roots":[],"peers":[]}))
        app = desktop.Desktop(settings.load(), False)
        self.assertTrue(app.client)
        self.assertIsNone(app.lens)
        self.assertTrue(app.space.read_only)
        sample = {"hosts":[{"name":"aimacmini"}],"projects":[],"connected":False,
                  "volumes":[],"tasks":[]}
        with patch.object(app.monitor,"read",return_value=sample):
            view = app.view()
        self.assertTrue(view["client"])
        self.assertFalse(view["privacy"])
        self.assertEqual(view["hosts"][0]["name"],"aimacmini")
        url = self.local(privacy=False)
        with patch("conductor_fleet.registration.update") as change, \
             patch("conductor_fleet.registration.listing",return_value=[]):
            for route, payload in (
                ("submit",{"project":"x"}),
                ("storage-policy",{"automatic":False}),
                ("accounts",{"enabled":False}),
                ("apply-update",{"version":"1.0.0"}),
                ("plan",{"project":"x","brief":"build"}),
                ("editor-links",{"editor":"codex","remove":False}),
            ):
                self.assertEqual(self.post(url,route,payload)[0],403,route)
            change.assert_not_called()
            self.assertEqual(self.post(url,"editor-links",{}),(200,{"clients":[]}))

    def test_client_setting_must_be_boolean(self):
        home = Path(os.environ["CONDUCTOR_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home/"settings.json").write_text(json.dumps({"name":"mbp","client":"yes"}))
        with self.assertRaises(ValueError):
            settings.load()
