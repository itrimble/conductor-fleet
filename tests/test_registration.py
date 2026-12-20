"""Exercise editor enrollment on disposable settings files only."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from conductor_fleet import registration as links


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base/"Editor account"
        self.root.mkdir()
        self.bin = self.root/"Conductor app"/"executable"
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch.dict(os.environ, {"CONDUCTOR_HOME":str(self.base/"state")}))
        self.enterContext(patch.object(sys, "frozen", True, create=True))
        self.enterContext(patch.object(sys, "executable", str(self.bin)))
        self.clients = links.clients()

    def save(self, client, text):
        client.file.parent.mkdir(parents=True, exist_ok=True)
        client.file.write_bytes(text.encode())
        if os.name != "nt":
            client.file.chmod(0o600)

    def test_each_adapter_preserves_unrelated_settings_and_previous_servers(self):
        for name, client in self.clients.items():
            with self.subTest(name=name):
                old = ('# keep this\ntheme = "blå"\n[mcp_servers.other]\ncommand = "local"\n'
                       if client.toml else json.dumps({
                          "other": {client.section: {"conductor":"private-value"}},
                          "theme":"blå",client.section:{"other":{"command":"local"}},
                          "after": ["stay",3]},indent=3,ensure_ascii=False) + "\n")
                self.save(client, old)
                before = links.parse(client, old)
                self.assertEqual(links.update(name)["state"],"available")
                self.assertEqual(client.file.read_bytes(),old.encode())
                self.assertEqual(links.update(name,apply=True)["state"],"configured")
                enrolled, first, meta = links.read(client)
                if os.name != "nt":
                    self.assertEqual(meta.st_mode & 0o777,0o600)
                entry = first[client.section].pop("conductor")
                self.assertEqual(first,before)
                command = [str(self.bin),"mcp","--editor",name]
                if name == "opencode":
                    self.assertEqual(entry,{"type":"local","command":command,"enabled":True})
                else:
                    self.assertEqual([entry["command"],*entry["args"]],command)
                    if name in ("vscode","claude"):
                        self.assertEqual(entry["type"],"stdio")
                links.update(name,apply=True)
                self.assertEqual(enrolled,client.file.read_bytes().decode())
                self.assertEqual(links.update(name,True,True)["state"],"available")
                self.assertEqual(links.read(client)[1],before)
                self.assertEqual(client.file.read_bytes().decode().rstrip(),old.rstrip())
        response = json.dumps(links.listing())
        self.assertNotIn("private-value",response)
        self.assertNotIn("blå",response)
        self.assertNotIn(str(self.root),response)
        self.assertEqual([p.name for p in (self.base/"state").iterdir()],["editor-config.lock"])

    def test_json_first_only_last_and_absent_sections(self):
        client = self.clients["cursor"]
        entry = client.entry()
        for old in (' {}\n','{"mcpServers":{}}','{"other":"value"}'):
            self.save(client,old)
            links.update("cursor",apply=True)
            self.assertEqual(links.read(client)[1]["mcpServers"],{"conductor":entry})
            links.update("cursor",True,True)
            self.assertEqual(links.read(client)[1]["mcpServers"],{})
        for servers in ({"conductor":entry,"x":{}},{"x":{},"conductor":entry},
                        {"x":{},"conductor":entry,"last":{"literal":"}"}}):
            self.save(client,json.dumps({"mcpServers":servers}))
            links.update("cursor",True,True)
            del servers["conductor"]
            self.assertEqual(links.read(client)[1]["mcpServers"],servers)

    def test_invalid_conflicting_and_ambiguous_files_are_untouched(self):
        client = self.clients["cursor"]
        for text in ('[]','{"mcpServers":[]}','{"mcpServers":{"conductor":null}}',
                     '{"mcpServers":{"conductor":{"command":"someone-else"}}}',
                     '{"secret":1,"secret":2}','{"name":3,}', '// JSONC\n{}', '{'):
            self.save(client,text)
            self.assertEqual(links.status(client)["state"],"review")
            for remove in (True,False):
                with self.assertRaises(ValueError):
                    links.update("cursor",remove,True)
                self.assertEqual(client.file.read_bytes(),text.encode())
        with self.assertRaises(ValueError):
            links.update("../other",False,True)
        with self.assertRaises(ValueError):
            links.update("cursor","yes",True)
        self.assertEqual(links.update("codex")["state"],"absent")
        with self.assertRaises(ValueError):
            links.update("codex",apply=True)
        self.assertFalse(self.clients["codex"].file.exists())

    def test_concurrent_edit_aborts_the_replacement(self):
        client = self.clients["claude"]
        self.save(client,"{}")
        real = links.read
        def edit(c):
            value = real(c)
            if c.file.read_bytes() == b"{}":
                c.file.write_bytes(b'{"new":1}')
            return value
        with patch.object(links,"read",side_effect=edit):
            with self.assertRaises(ValueError):
                links.update("claude",apply=True)
        self.assertEqual(client.file.read_bytes(),b'{"new":1}')
        self.assertEqual(list(self.root.iterdir()),[client.file])

    def test_private_local_settings_only(self):
        client = self.clients["vscode"]
        self.save(client,"{}")
        target = self.base/"linked.json"
        os.link(client.file,target)
        self.assertEqual(links.status(client)["state"],"review")
        with self.assertRaises(ValueError):
            links.update("vscode",apply=True)
        if os.name != "nt":
            client.file.unlink()
            client.file.symlink_to(target)
            self.assertEqual(links.status(client)["state"],"review")
            client.file.unlink()
            self.save(client,"{}")
            client.file.chmod(0o666)
            self.assertEqual(links.status(client)["state"],"review")
        self.assertEqual(target.read_bytes(),b"{}")

    def test_different_installation_cannot_take_over_a_connection(self):
        client = self.clients["codex"]
        self.save(client,"# comment only\n")
        links.update("codex",apply=True)
        saved = client.file.read_bytes()
        with patch.object(sys, "executable", str(self.base/"another")):
            self.assertEqual(links.status(client)["state"],"review")
            with self.assertRaises(ValueError):
                links.update("codex",True,True)
        self.assertEqual(client.file.read_bytes(),saved)

    def test_an_uninstalled_checkout_cannot_leave_broken_entries(self):
        self.save(self.clients["claude"],"{}")
        with patch.object(sys,"frozen",False),patch("subprocess.run") as verify:
            verify.return_value.returncode = 1
            with self.assertRaises(ValueError):
                links.update("claude",apply=True)
            self.assertIn("-I",verify.call_args.args[0])
        self.assertEqual(self.clients["claude"].file.read_bytes(),b"{}")
