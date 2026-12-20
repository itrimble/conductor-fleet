"""Physical-space estimates are advisory and cannot grant access to a folder."""
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from conductor_fleet import reclaim, retention, spaceview


class Recoverable(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.copy = self.root / "build"
        self.copy.mkdir()
        self.data = self.copy / "output"
        self.data.write_bytes(b"final output")

    def test_darwin_response_needs_private_bit_and_exact_layout(self):
        bits = (32, 0x80000000, 0, 0, 0, 8, 0)
        result = struct.pack("=IIIIIIq", *bits)
        self.assertEqual(reclaim.unpack(result), 0)
        self.assertIsNone(reclaim.unpack(result[:30]))
        for index, value in [(0, 99), (1, 0), (5, 0), (6, -1)]:
            invalid = list(bits)
            invalid[index] = value
            self.assertIsNone(reclaim.unpack(struct.pack("=IIIIIIq", *invalid)))

    def test_fully_shared_not_relocated(self):
        with patch.object(reclaim, "private_bytes", return_value=0):
            result = reclaim.folder(self.copy)
        self.assertTrue(result["lowReturn"])
        self.assertFalse(result["approximate"])
        self.assertEqual(result["estimatedFreeBytes"], 0)
        self.assertEqual(result["files"], 1)
        self.assertEqual(self.data.read_bytes(), b"final output")
        self.assertNotIn("output", str(result))

    def test_sparse_file_uses_allocated_bytes_for_fallback(self):
        info = SimpleNamespace(st_size=2**30, st_blocks=16, st_nlink=1, st_mode=stat.S_IFREG)
        with patch.object(reclaim, "private_bytes", return_value=None):
            result = reclaim.estimate([(self.data, info)])
        self.assertTrue(result["approximate"])
        self.assertEqual(result["estimatedFreeBytes"], 8192)
        self.assertTrue(result["lowReturn"])

    def test_unsupported_systems_do_not_report_private_bytes(self):
        info = SimpleNamespace(st_size=12345, st_nlink=1, st_mode=stat.S_IFREG)
        with patch.object(reclaim, "private_bytes", return_value=None):
            result = reclaim.estimate([(self.data, info)])
        self.assertEqual(result["estimatedFreeBytes"], 12345)
        self.assertEqual(result["unknownFiles"], 1)
        self.assertFalse(result["lowReturn"])

    @unittest.skipIf(os.name == "nt", "Symlink access requires Windows developer mode")
    def test_reject_symlink_root_and_do_not_follow_inner_links(self):
        link = self.root / "alias"
        link.symlink_to(self.copy)
        (self.copy / "alias").symlink_to(self.root)
        with self.assertRaises(ValueError):
            reclaim.folder(link)
        os.link(self.data, self.root / "other")
        result = reclaim.folder(self.copy)
        self.assertEqual(result["linkedFiles"], 1)
        self.assertEqual(result["estimatedFreeBytes"], 0)
        self.assertEqual(result["files"], 1)

    def test_directory_cache_with_zero_device_id_uses_real_file_identity(self):
        from contextlib import nullcontext
        entry = SimpleNamespace(path=str(self.data), stat=lambda **kw: SimpleNamespace(st_dev=0, st_nlink=0))
        with patch.object(os, "scandir", return_value=nullcontext([entry])):
            result = reclaim.folder(self.copy)
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["bytes"], self.data.stat().st_size)
        self.assertEqual(result["linkedFiles"], 0)

    def test_hard_links_count_files_but_never_spare_bytes(self):
        os.link(self.data, self.root/"another")
        result = reclaim.folder(self.copy)
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["linkedFiles"], 1)
        self.assertEqual(result["estimatedFreeBytes"], 0)

    def test_declared_outputs_cannot_change(self):
        metadata = retention.tree(self.copy, ["output"], 9e9, 9e9)
        self.data.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            reclaim.declared(self.copy, metadata)

    @unittest.skipUnless(sys.platform == "darwin", "APFS-specific measurement")
    def test_real_clone_cost_if_supported(self):
        self.data.write_bytes(os.urandom(2**20))
        if not reclaim.private_bytes(self.data):
            self.skipTest("Volume does not supply private-size readings")
        result = subprocess.run(["/bin/cp", "-c", str(self.data), str(self.root/"clone")], check=False)
        if result.returncode or reclaim.private_bytes(self.root/"clone") != 0:
            self.skipTest("Volume did not create a shared clone")
        self.assertTrue(reclaim.folder(self.copy)["lowReturn"])
        self.assertEqual(self.data.read_bytes(), (self.root/"clone").read_bytes())

    def test_folder_priority_uses_expected_gain_and_only_selected_items(self):
        copies = [self.copy, self.root/"second", self.root/"shared", self.root/"busy"]
        for path in copies[1:]:
            path.mkdir()
            (path/"dummy").write_bytes(b"example")
        config = {"housekeeping": {"relocate": True, "folders": [{"path":str(p)} for p in copies]}}

        def guard(c, v, path):
            if path.name == "busy":
                raise ValueError("Project active")

        with (patch.object(spaceview.sys, "platform", "darwin"),
              patch.object(spaceview, "decisions", return_value={"gap": 100}),
              patch.object(spaceview, "folder_guard", side_effect=guard),
              patch.object(retention, "protected"),
              patch.object(reclaim, "private_bytes", side_effect=[100, 200, 0]),
              patch.object(spaceview.offload, "relocate") as move):
            result = spaceview.sweep(config, lambda: {})
            self.assertEqual(result["lowReturn"], 1)
            self.assertEqual(result["protected"], 1)
            self.assertEqual([p["path"] for p in result["folders"]], [str(copies[1]), str(copies[0])])
            move.assert_not_called()

    def test_opt_out_and_stale_evidence_block_measurement(self):
        with (patch.object(spaceview, "decisions", return_value={"gap": 99}),
              patch.object(reclaim, "folder") as measure):
            with self.assertRaises(ValueError):
                spaceview.sweep({"housekeeping":{"automatic":True}}, lambda: {"connected":False}, True)
            with patch.object(retention, "protected"), self.assertRaises(ValueError):
                spaceview.sweep({}, lambda: {}, True)
            measure.assert_not_called()
