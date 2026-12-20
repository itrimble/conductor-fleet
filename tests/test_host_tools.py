import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from conductor_fleet import broker, cli, connections, observation


class HostEnvironment(TestCase):
    def test_linux_host_path_is_restored(self):
        original = {"LD_LIBRARY_PATH": "/bundle:/opt/tools", "LD_LIBRARY_PATH_ORIG": "/opt/tools",
                    "PATH": "/bin", "OTHER": "kept"}
        cli.restore_host_libraries(original, "linux", True)
        self.assertEqual(original, {"LD_LIBRARY_PATH": "/opt/tools", "PATH": "/bin", "OTHER": "kept"})

    def test_absent_or_empty_path_does_not_add_working_directory(self):
        for start in ({}, {"LD_LIBRARY_PATH_ORIG": ""}):
            env = {**start, "LD_LIBRARY_PATH": "/bundle"}
            cli.restore_host_libraries(env, "linux", True)
            self.assertEqual(env, {})

    def test_unpacked_and_other_platforms_keep_their_own_environment(self):
        for platform, frozen in (("linux", False), ("darwin", True), ("win32", True)):
            env = {"LD_LIBRARY_PATH": "unmodified", "LD_LIBRARY_PATH_ORIG": "original"}
            cli.restore_host_libraries(env, platform, frozen)
            self.assertEqual(env["LD_LIBRARY_PATH"], "unmodified")

    def test_status_error_never_echoes_an_external_command(self):
        with patch.object(broker, "binary", return_value="/private/broker"), patch.object(
                subprocess, "run", side_effect=subprocess.CalledProcessError(126, "sensitive command")):
            with self.assertRaisesRegex(RuntimeError, "broker status") as context:
                broker.status({})
            self.assertNotIn("sensitive", str(context.exception))


@skipUnless(os.name == "posix", "Unix control sockets")
class BrokerConnection(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        home = patch.object(Path, "home", return_value=root)
        home.start()
        self.addCleanup(home.stop)
        self.parent = root / ".ssh"
        self.parent.mkdir(mode=0o700)
        self.directory = self.parent / "cond-broker"
        self.directory.mkdir(mode=0o700)
        self.config = {"name": "workstation", "backend": "buildctl", "brokerPeer": "builder"}

    def test_broker_only_and_forwarding_off(self):
        for other in ({"name": "workstation"}, {**self.config, "backend":"native"}):
            self.assertNotIn("ControlMaster=auto", connections.ssh("builder", other))
        self.assertNotIn("ControlMaster=auto", connections.ssh("another", self.config))
        args = connections.ssh("builder", self.config)
        self.assertEqual(args[-1], "builder")
        for key in ("ControlPath=~/.ssh/cond-broker/%C", "ControlMaster=auto",
                    "ForwardAgent=no", "StrictHostKeyChecking=yes", "ClearAllForwardings=yes"):
            self.assertIn(key, args)

    def test_unsafe_directory_never_used(self):
        self.directory.chmod(0o755)
        with self.assertRaises(ValueError):
            connections.ssh("builder", self.config)
        self.directory.rmdir()
        self.directory.symlink_to(self.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            connections.ssh("builder", self.config)

    def test_locked_out_inventory_is_offline(self):
        self.directory.chmod(0o750)
        with patch.object(connections, "route", return_value={"kind": "lan"}):
            result = observation.peer_inventory("builder", self.config, {})
        self.assertFalse(result["online"])
