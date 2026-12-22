import tempfile
import unittest
from pathlib import Path

from conductor_fleet import capabilities, placement
from conductor_fleet.settings import GIB


def host(name, **values):
    return {"name": name, "os": "linux", "at": 100, "online": True, "tools": ["python3"],
            "disk": 20 * GIB, "memory": 3 * GIB, "slots": 2, "route": {"kind": "lan"}, **values}


def work(**values):
    return {"memory": 2 * GIB, "disk": GIB, "requires": ["python3"], "timeout": 60,
            "step": "tests", "source_bytes": 1024, **values}


class Cards(unittest.TestCase):
    def test_skills_follow_installed_tools(self):
        mac = capabilities.card("Darwin", ["xcodebuild", "swift", "ffmpeg", "dotnet", "cmake", "clang"])
        self.assertEqual(mac["os"], "macos")
        self.assertEqual(mac["skills"], ["mac-apps", "video", "native-cpp", "dotnet"])
        linux = capabilities.card("linux", ["godot", "blender", "ffmpeg", "cmake", "gcc", "docker"])
        self.assertEqual(linux["skills"], ["games", "3d", "video", "native-cpp", "containers"])
        self.assertNotIn("mac-apps", linux["skills"])

    def test_emulator_and_dotnet_are_not_a_recompile_or_a_windows_pc(self):
        card = capabilities.card("macos", ["rpcs3", "dotnet", "ffmpeg"])
        self.assertNotIn("ps3-recomp", card["skills"])
        self.assertNotIn("windows-build", card["skills"])
        self.assertIn("dotnet", card["skills"])
        windows = capabilities.card("windows", [])
        self.assertIn("windows-build", windows["skills"])
        proven = capabilities.card("linux", [], environments=[{"name": "ps3recomp", "state": "present"}])
        self.assertEqual(proven["skills"], ["ps3-recomp"])

    def test_recomp_checkout_is_seen_and_other_projects_stay_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            game = root / "gow3-recomp"
            (game / "ps3recomp").mkdir(parents=True)
            decoy = root / "notes"
            decoy.mkdir()
            (decoy / "ps3recomp").mkdir()
            home = root / "home"
            home.mkdir()
            found = capabilities.observe([root], home=home)
            self.assertEqual(found, [{"name": "ps3recomp", "state": "present"}])
            engine = home / "UnrealEngine" / "Engine"
            engine.mkdir(parents=True)
            names = {row["name"] for row in capabilities.observe([root], home=home)}
            self.assertEqual(names, {"ps3recomp", "unreal"})

    def test_missing_capability_blocks_and_old_hosts_do_not_inherit_one(self):
        spec = work(capabilities=["ps3-recomp"])
        video = host("video", capabilities=["video"])
        ready = host("ready", capabilities=["ps3-recomp"])
        silent = host("silent")
        self.assertIsNone(placement.decide([video], spec, now=100)["selected"])
        self.assertIn("missing capability ps3-recomp", placement.decide([video], spec, now=100)["explanation"])
        self.assertIsNone(placement.decide([silent], spec, now=100)["selected"])
        self.assertEqual(placement.decide([ready], spec, now=100)["selected"], "ready")
        self.assertEqual(placement.decide([silent], work(), now=100)["selected"], "silent")
