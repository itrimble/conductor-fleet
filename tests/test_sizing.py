import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from conductor_fleet import cli, settings, sizing
from conductor_fleet.settings import GIB


class Sizing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.results = self.root / "results-local"

    def run_of(self, name, argv, memory, project="/work/app", requires=(), code=0):
        for path, data in ((self.results / name / "receipt.json", {"memory": memory, "exit_code": code}),
                           (self.root / "requests" / name / "request.json",
                            {"spec": {"project_path": project, "argv": argv, "requires": list(requires)}})):
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(data))

    def test_twice_the_recent_peak_of_the_same_command(self):
        rss = "peakSampledTreeBytes"
        self.run_of("a", ["bash", "check.sh", "1", "30"], {rss: 3 * GIB})
        self.run_of("b", ["bash", "check.sh", "31", "60"], {rss: GIB})
        self.run_of("c", ["bash", "other.sh"], {rss: 40 * GIB})
        self.run_of("d", ["bash", "check.sh"], {rss: 40 * GIB}, project="/work/else")
        self.run_of("e", ["bash", "check.sh"], {rss: 0})
        self.run_of("f", ["bash", "check.sh"], None)
        (self.results / "broken").mkdir()
        spec = {"argv": ["bash", "check.sh", "5"], "requires": []}
        runs = sizing.past(self.results, "/work/app", spec["argv"])
        self.assertEqual(sorted(size for size, _ in runs), [GIB, 3 * GIB])
        self.assertEqual(sizing.choose(runs, spec, 16 * GIB)[0], 6 * GIB)
        self.assertEqual(sizing.choose([(GIB // 4, True)], spec)[0], 2 * GIB)
        self.assertEqual(sizing.past(self.root / "missing", "/work/app", spec["argv"]), [])

    def test_a_first_run(self):
        plain, big = {"argv": ["npm", "test"]}, {"argv": ["swift", "build"]}
        self.assertEqual(sizing.choose([], plain)[0], 4 * GIB)
        self.assertEqual(sizing.choose([], big)[0], 8 * GIB)
        self.assertEqual(sizing.choose([], {"argv": ["bash", "x"], "requires": ["media:renderer:ffmpeg"]})[0], 8 * GIB)
        self.assertEqual(sizing.choose([], plain, GIB // 2)[0], 2 * GIB)
        self.assertEqual(sizing.choose([], plain, 12 * GIB)[0], 12 * GIB)

    def test_only_a_complete_measurement_can_lower_a_request(self):
        old = {"exit_code": 0, "memory": {"peakSampledGroupRSSBytes": GIB // 4}}
        new = {"exit_code": 0, "memory": {"peakSampledGroupRSSBytes": GIB // 4, "peakSampledTreeBytes": 3 * GIB}}
        failed = {"exit_code": 1, "memory": {"peakSampledTreeBytes": GIB // 4}}
        spec = {"argv": ["bash", "build.sh"]}
        self.assertEqual(sizing.peak({"memory": {"peakSampledTreeBytes": True}}), (0, False))
        for partial in (old, failed):
            self.assertEqual(sizing.choose([sizing.peak(partial)], spec)[0], 4 * GIB)
            self.assertEqual(sizing.choose([sizing.peak(partial)], spec, 12 * GIB)[0], 12 * GIB)
            self.assertEqual(sizing.choose([sizing.peak(partial), sizing.peak(new)], spec, 12 * GIB)[0], 6 * GIB)
        self.assertEqual(sizing.choose([(6 * GIB, False)], spec)[0], 12 * GIB)

    def test_run_sends_the_measured_size_unless_told_otherwise(self):
        project = self.root / "code" / "app"
        project.mkdir(parents=True)
        config = {"backend": "buildctl", "results": str(self.results), "projects": [str(self.root)]}
        self.run_of("a", ["npm", "test"], {"peakSampledTreeBytes": 3 * GIB}, project=str(project))
        for extra, expected in ((["--memory", "20"], 6), ([], 6), (["--memory", "20", "--memory-exact"], 20)):
            with patch.object(settings, "load", return_value=config), \
                    patch("conductor_fleet.broker.invoke", return_value={}) as sent:
                args = cli.parser().parse_args(["run", "--project", str(project), *extra, "--", "npm", "test"])
                cli.run(args, config)
            self.assertEqual(sent.call_args.args[2]["memory"], expected * GIB)


    def test_minimum_macos_reaches_the_broker(self):
        project = self.root / "code" / "app"
        project.mkdir(parents=True)
        config = {"backend": "buildctl", "projects": [str(self.root)], "name": "laptop"}
        def send(*extra):
            args = cli.parser().parse_args(["run", "--project", str(project), *extra, "--", "make"])
            with patch("conductor_fleet.observation.guard_all", return_value=None), \
                    patch("conductor_fleet.broker.binary", return_value="buildctl"), \
                    patch("conductor_fleet.broker.status", return_value={"machines": {}, "jobs": []}), \
                    patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as ran:
                cli.run(args, config)
            return ran.call_args.args[0]
        sent = send("--min-macos", "26", "--output", "App.app")
        self.assertEqual(sent[sent.index("--min-macos") + 1], "26")
        self.assertEqual(sent[sent.index("--os") + 1], "macos")
        self.assertNotIn("--min-macos", send())
        for bad in (["--min-macos", "26"], ["--min-macos", "x", "--output", "a"],
                    ["--min-macos", "26", "--os", "linux", "--output", "a"]):
            with self.assertRaises(ValueError):
                send(*bad)


if __name__ == "__main__":
    unittest.main()
