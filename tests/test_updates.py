"""No network access or production signing material. Exercise a disposable installation."""
import base64
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from conductor_fleet import updates, settings, store, __version__

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    Ed25519PrivateKey = None


@unittest.skipUnless(Ed25519PrivateKey, "install the updates extra")
class Update(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.original = self.root/"installed"/"conductor.pyz"
        self.candidate = self.root/"conductor.pyz"
        self.manifest = self.root/"conductor-update.json"
        self.original.parent.mkdir()
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes_raw()
        for mock in (patch.object(updates,"PUBLIC",base64.b64encode(public).decode()),
                     patch.dict(os.environ,CONDUCTOR_HOME=str(self.root/"user")),
                     patch.object(sys,"argv",[str(self.original)])):
            mock.start()
            self.addCleanup(mock.stop)
        self.bundle(self.original,__version__)
        self.bundle(self.candidate,"0.4.1")
        self.initial = updates.checksum(self.original)
        self.user = {"name":"example", "roots":[str(self.root)]}
        settings.put_json(settings.home()/"settings.json",self.user)
        with closing(store.connect()) as db:
            db.execute("INSERT INTO archive VALUES(?,?,?,?)",("a"*64,12,"store",5))
        self.sign()

    def bundle(self,path,version):
        info = {"ok":True,"version":version,"os":settings.system()}
        with zipfile.ZipFile(path,"w") as archive:
            archive.writestr("__main__.py","print("+repr(json.dumps(info))+")")

    def sign(self):
        row = {"bytes":self.candidate.stat().st_size, "sha256":updates.checksum(self.candidate)}
        release = {"product":"conductor-fleet","schema":1,"version":"0.4.1","assets":{"conductor.pyz":row}}
        signature = self.key.sign(updates.canonical(release))
        self.envelope = {"release":release,"signature":base64.b64encode(signature).decode()}
        settings.put_json(self.manifest,self.envelope)

    def install(self):
        return updates.apply(self.original,self.envelope,self.manifest)

    def test_round_trip_and_settings(self):
        self.assertTrue(updates.check_for_release(self.manifest)["available"])
        receipt = self.install()
        self.assertEqual(receipt["state"],"installed")
        self.assertEqual(updates.checksum(self.original),updates.checksum(self.candidate))
        self.assertEqual(updates.checksum(Path(receipt["backup"])),self.initial)
        with closing(store.connect()) as db:
            db.execute("INSERT INTO archive VALUES(?,?,?,?)",("b"*64,1,"store",7))
        with patch.object(updates,"__version__","0.4.1"):
            updates.apply(self.original,rollback=True)
        self.assertEqual(updates.checksum(self.original), self.initial)
        self.assertEqual(json.loads((settings.home()/"settings.json").read_text()),self.user)
        with closing(store.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM archive").fetchone()[0],2)
        mirror = settings.home()/"updates"/receipt["snapshot"]/"queue.sqlite"
        with closing(sqlite3.connect(mirror)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM archive").fetchone()[0],1)

    def test_reject_changed_signature_and_asset(self):
        self.envelope["release"]["version"]="0.4.2"
        with self.assertRaisesRegex(ValueError,"signature"):
            self.install()
        self.sign()
        self.candidate.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"signed release"):
            self.install()
        self.assertEqual(updates.checksum(self.original), self.initial)

    def test_auto_restore_on_failed_start(self):
        with patch.object(updates,"smoke",side_effect=[None,subprocess.TimeoutExpired("smoke",30)]):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.install()
        self.assertEqual(updates.checksum(self.original),self.initial)
        self.assertFalse((settings.home()/"updates"/"latest.json").exists())

    def test_future_version_and_pending_work(self):
        with patch.object(updates,"__version__","9.1.0"):
            with self.assertRaisesRegex(ValueError,"earlier"):
                self.install()
        with closing(sqlite3.connect(settings.home()/"worker.sqlite")) as db:
            db.execute("CREATE TABLE execution(result TEXT)")
            db.execute("INSERT INTO execution VALUES(NULL)")
            db.commit()
        with self.assertRaisesRegex(ValueError,"Active"):
            self.install()
        self.assertEqual(updates.checksum(self.original),self.initial)

    def test_incomplete_or_modified_rollback(self):
        receipt = self.install()
        Path(receipt["backup"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"backup changed"):
            updates.apply(self.original,rollback=True)
        self.assertEqual(updates.checksum(self.original),updates.checksum(self.candidate))
