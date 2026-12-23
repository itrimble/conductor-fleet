import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from conductor_fleet import placement, planning, projects
from conductor_fleet.settings import GIB, home


def host(name, **values):
    return {"name": name, "os": "linux", "at": 100, "online": True, "tools": ["python3"],
            "disk": 20 * GIB, "memory": 3 * GIB, "slots": 2, "route": {"kind": "lan"}, **values}


class AssignmentTests(unittest.TestCase):
    def test_markers_choose_tools_without_reading_contents(self):
        xcode = projects.assignment({"App.xcodeproj", "package.json", "secret.txt"}, "demo")
        self.assertEqual(xcode["kind"], "Xcode")
        self.assertEqual(xcode["os"], "macos")
        self.assertEqual(xcode["tools"], ["xcodebuild", "node"])
        godot = projects.assignment({"project.godot"}, "armymen")
        self.assertEqual(godot["kind"], "Godot")
        self.assertEqual(godot["tools"], ["godot"])
        self.assertEqual(godot["os"], "any")
        self.assertEqual(projects.assignment(set(), "notes")["kind"], "Folder")
        self.assertEqual(projects.assignment(set(), "notes")["tools"], [])

    def test_a_nested_marker_counts_and_a_dependency_folder_does_not(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "game"
            nested = root / "addons"
            nested.mkdir(parents=True)
            (nested / "project.godot").write_text("config_version=5\n")
            hidden = root / "node_modules" / "left-pad"
            hidden.mkdir(parents=True)
            (hidden / "package.json").write_text("{}\n")
            (hidden / "secret.txt").write_text("do-not-read\n")
            item = projects.project(root)
            self.assertEqual(item["kind"], "Godot")
            self.assertEqual(item["tools"], ["godot"])
            self.assertNotIn("node", item["tools"])

    def test_recomp_is_a_capability_and_a_blend_is_not(self):
        game = projects.assignment({"CMakeLists.txt"}, "gow3-recomp")
        self.assertEqual(game["kind"], "CMake")
        self.assertIn("cmake", game["tools"])
        self.assertEqual(game["capabilities"], ["ps3-recomp"])
        plain = projects.assignment({"CMakeLists.txt"}, "engine")
        self.assertEqual(plain["capabilities"], [])
        unreal = projects.assignment({"City.uproject"}, "city")
        self.assertEqual(unreal["capabilities"], ["unreal"])
        self.assertEqual(projects.assignment({"shot.blend"}, "plates")["tools"], ["blender"])

    @unittest.skipIf(os.name == "nt", "Requires user symlinks")
    def test_one_project_link_is_seen_and_a_link_upward_is_not(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            root = base / "projects"
            real = base / "external" / "demo"
            real.mkdir(parents=True)
            (real / "project.godot").write_text("config_version=5\n")
            root.mkdir()
            (root / "demo").symlink_to(real)
            (root / "up").symlink_to(base)
            (root / "skip.txt").write_text("nope")
            found = projects.discover({"roots": [str(root)]})
            self.assertEqual([item["name"] for item in found], ["demo"])
            self.assertEqual(found[0]["kind"], "Godot")
            self.assertEqual(found[0]["tools"], ["godot"])
            self.assertNotIn(str(real), json.dumps({k: found[0][k] for k in ("kind", "tools", "os")}))

    def test_audit_file_keeps_tools_and_drops_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "work" / "demo"
            root.mkdir(parents=True)
            (root / "Cargo.toml").write_text("[package]\nname='demo'\n")
            with patch.dict(os.environ, {"CONDUCTOR_HOME": folder}):
                saved = projects.remember(projects.discover({"roots": [str(root.parent)]}))
                raw = (home() / "project-audit.json").read_text()
            self.assertNotIn(str(root), raw)
            self.assertEqual(saved["count"], 1)
            self.assertEqual(saved["projects"][0]["tools"], ["cargo"])
            self.assertEqual(saved["byKind"]["Rust"], 1)

    def test_plan_asks_for_the_project_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "game"
            root.mkdir()
            (root / "project.godot").write_text("config_version=5\n")
            (root / "secret.txt").write_text("/Users/hidden\n")
            result = planning.plan({}, root, "review and build the game")
            build = next(step for step in result["steps"] if step["id"] == "build")
            self.assertEqual(build["requires"], ["godot"])
            self.assertEqual(build["capabilities"], [])
            review = next(step for step in result["steps"] if step["id"] == "review")
            self.assertEqual(review["requires"], [])

    def test_godot4_satisfies_a_godot_project(self):
        spec = {"memory": GIB, "disk": GIB, "requires": ["godot"], "timeout": 60,
                "step": "build", "source_bytes": 0, "os": "any"}
        ready = host("strix", tools=["godot4"])
        missing = host("mini", tools=["python3"])
        self.assertEqual(placement.decide([ready], spec, now=100)["selected"], "strix")
        self.assertIsNone(placement.decide([missing], spec, now=100)["selected"])
        self.assertIn("missing godot", placement.decide([missing], spec, now=100)["explanation"])


if __name__ == "__main__":
    unittest.main()
