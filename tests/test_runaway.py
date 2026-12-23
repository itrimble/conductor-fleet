import signal
import unittest

from conductor_fleet import placement, runaway
from conductor_fleet.settings import GIB


def row(pid, **values):
    base = {"pid": pid, "ppid": 1, "state": "R", "cpu": 99.0, "age": 4 * 3600,
            "cpu_seconds": int(3.6 * 3600), "tty": "??", "uid": 501, "comm": "bun",
            "command": ("bun run --cwd /Users/ian/projects/baton/packages/cli src/index.ts "
                        "--standalone /Users/ian/projects/santa-raider")}
    base.update(values)
    return base


class Runaway(unittest.TestCase):
    def setUp(self):
        runaway._sigterm_at.clear()

    def test_duration_matches_ps(self):
        self.assertEqual(runaway.duration("34-00:55:37"), 34 * 86400 + 55 * 60 + 37)
        self.assertEqual(runaway.duration("16:55:54"), 16 * 3600 + 55 * 60 + 54)
        self.assertEqual(runaway.duration("862:01.47"), 862 * 60 + 1)
        self.assertEqual(runaway.duration("0:00.90"), 0)

    def test_orphaned_bun_wrapper_is_stopped_and_named_without_its_path(self):
        child = row(7915, ppid=7870, state="S", cpu=0.0, cpu_seconds=20, comm="bun",
                    command="bun src/index.ts serve")
        found = runaway.classify([row(7870), child], 501)
        self.assertEqual(found, [{
            "pid": 7870, "label": "bun … santa-raider", "cpu": 99.0, "age": 4 * 3600,
            "cpuSeconds": int(3.6 * 3600), "action": "stop", "stopped": False}])

    def test_a_terminal_session_and_a_busy_child_are_left_running(self):
        terminal = row(4826, ppid=4824, state="R+", cpu=99.0, tty="ttys025", age=50 * 60,
                       cpu_seconds=48 * 60,
                       command="bun run --standalone /Users/ian/projects/armymen/.worktrees/tiered-vfx")
        parent = row(50, command="bun run build /Users/ian/projects/game")
        child = row(51, ppid=50, cpu=40.0, command="node /Users/ian/projects/game/esbuild")
        found = {item["pid"]: item["action"] for item in runaway.classify([terminal, parent, child], 501)}
        self.assertEqual(found[4826], "watch")
        self.assertEqual(found[50], "watch")
        self.assertEqual(runaway.label(terminal["command"]), "bun … tiered-vfx")

    def test_protected_and_system_processes_are_never_stopped(self):
        kept = [
            row(9, command="rsync -aH /Users/ian/projects /Volumes/2TB External/projects"),
            row(10, command="/Users/ian/.omlx/bin/omlx-server"),
            row(11, command="buildctl service-request"),
            row(12, uid=0, cpu_seconds=30 * 60, comm="fseventsd",
                command="/System/Library/Frameworks/FSEvents.framework/Versions/A/Support/fseventsd"),
        ]
        actions = {item["pid"]: item["action"] for item in runaway.classify(kept, 501)}
        self.assertEqual(set(actions), {9, 10, 11, 12})
        self.assertTrue(all(action == "watch" for action in actions.values()))
        self.assertEqual(runaway.label(kept[3]["command"]), "fseventsd")

    def test_a_short_spike_is_ignored_and_a_few_minutes_is_only_named(self):
        self.assertEqual(runaway.classify([row(3, cpu_seconds=30, age=40)], 501), [])
        named = runaway.classify([row(4, cpu_seconds=REPORT, age=REPORT)], 501)
        self.assertEqual(named[0]["action"], "watch")

    def test_stop_is_term_then_kill_and_a_terminal_is_not_signaled(self):
        sent = []

        def killer(pid, sig):
            sent.append((pid, sig))
            return True

        runaway.watch([row(7870), row(4826, tty="ttys025", state="R+")],
                      killer=killer, uid=501, now=100, ancestors={1})
        self.assertEqual(sent, [(7870, signal.SIGTERM)])
        sent.clear()
        runaway.watch([row(7870)], killer=killer, uid=501, now=100 + runaway.KILL_AFTER, ancestors={1})
        self.assertEqual(sent, [(7870, getattr(signal, "SIGKILL", signal.SIGTERM))])
        stopped = runaway.watch([row(7870)], killer=killer, uid=501, now=200, ancestors={1})
        self.assertTrue(stopped[0]["stopped"])

    def test_a_probe_records_the_process_it_is_stopping(self):
        from unittest.mock import patch

        from conductor_fleet import probes
        drives = [{"name": "System", "role": "system", "online": True, "available": 90 * GIB,
                   "free": 140 * GIB, "reserve": 50 * GIB, "writable": True}]
        hog = {"pid": 7870, "label": "bun … santa-raider", "cpu": 99.0, "age": 4 * 3600,
               "cpuSeconds": int(3.6 * 3600), "action": "stop", "stopped": False}
        with patch.object(probes, "statbar", return_value={}), patch.object(
                probes, "memory", return_value=(64 * GIB, 20 * GIB)), patch.object(
                probes.runaway, "watch", return_value=[hog]):
            result = probes.local({"name": "mbp", "slots": 1, "roots": []}, drives=drives)
        self.assertEqual(result["runaways"], [hog])
        self.assertIn("runaway process", result["pressure"])

    def test_a_client_names_a_hot_process_without_signaling(self):
        sent = []
        found = runaway.watch([row(7870)], killer=lambda pid, sig: sent.append((pid, sig)) or True,
                              uid=501, now=100, ancestors={1}, act=False)
        self.assertEqual(sent, [])
        self.assertEqual(found[0]["action"], "watch")
        self.assertFalse(found[0]["stopped"])

    def test_a_client_probe_does_not_ask_to_stop(self):
        from unittest.mock import patch

        from conductor_fleet import probes
        calls = []

        def watch(*args, **kwargs):
            calls.append(kwargs.get("act", True))
            return []

        drives = [{"name": "System", "role": "system", "online": True, "available": 90 * GIB,
                   "free": 140 * GIB, "reserve": 50 * GIB, "writable": True}]
        with patch.object(probes, "statbar", return_value={}), patch.object(
                probes, "memory", return_value=(64 * GIB, 20 * GIB)), patch.object(
                probes.runaway, "watch", watch):
            probes.local({"name": "mbp", "client": True, "slots": 1, "roots": []}, drives=drives)
        self.assertEqual(calls, [False])

    def test_a_runaway_blocks_placement(self):
        host = {"name": "mbp", "os": "macos", "at": 100, "online": True, "tools": ["python3"],
                "disk": 20 * GIB, "memory": 3 * GIB, "slots": 2, "route": {"kind": "lan"},
                "pressure": ["runaway process"]}
        work = {"memory": GIB, "disk": GIB, "requires": ["python3"], "timeout": 60,
                "step": "tests", "source_bytes": 1024}
        self.assertIsNone(placement.decide([host], work, now=100)["selected"])

    def test_live_ps_lines_parse(self):
        text = ("    1     0 Ss     1.9 34-00:55:37 862:01.47 ??           0 /sbin/launchd    /sbin/launchd\n"
                " 4826  4824 S+     1.6 03-16:17:49  90:32.29 ttys025    501 bun              bun run --standalone demo\n")
        rows = [runaway.parse_line(line) for line in text.splitlines()]
        self.assertEqual([row["pid"] for row in rows], [1, 4826])
        self.assertEqual(rows[1]["tty"], "ttys025")
        self.assertEqual(rows[1]["age"], 3 * 86400 + 16 * 3600 + 17 * 60 + 49)
        self.assertEqual(runaway.classify(rows, 501), [])


REPORT = runaway.REPORT_CPU
