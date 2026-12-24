from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from conductor_fleet import checks, cli, cloud, settings


def clock():
    """Conductor's own clock without the pauses. Python's shared one stays real, because other code uses it."""
    fake = Mock(wraps=time)
    fake.sleep = Mock()
    return fake


def commit(root, text):
    (root / "file.txt").write_text(text)
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", text]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return cloud.git(root, "rev-parse", "HEAD")


class OwnCheck(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.project = base / "tool"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True)
        self.sha = commit(self.project, "wanted")
        self.config = {**settings.load(), "backend": "buildctl"}
        self.pull = {"state": "open", "head": {"sha": self.sha, "repo": {"full_name": "example/tool"}},
                     "base": {"repo": {"full_name": "example/tool"}}}
        self.posted, self.ran = [], []
        self.outcome = {"state": "succeeded", "verified": True, "exit": 0, "elapsed": 83, "id": "a" * 16}
        for target in (patch.dict(os.environ, CONDUCTOR_HOME=str(base / "home")),
                       patch.object(checks, "repository", return_value=("example/tool", str(self.project))),
                       patch.object(checks, "github", side_effect=self.github),
                       patch.object(checks, "execute", side_effect=self.execute)):
            target.start()
            self.addCleanup(target.stop)
        for target in [patch.object(checks, "time", clock())]:
            self.pause = target.start().sleep
            self.addCleanup(target.stop)

    def github(self, resource, fields=None):
        if fields is None:
            self.assertEqual(resource, "repos/example/tool/pulls/19")
            return self.pull
        self.posted.append((resource, fields))
        return {}

    def execute(self, config, root, spec, wait, origin=None):
        self.ran.append(((root / "file.txt").read_text(), spec))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def check(self, report=True, **options):
        return checks.run(self.config, self.project, 19, ["make", "test"], report=report, **options)

    def states(self):
        return [fields["state"] for _, fields in self.posted]

    def test_a_pass_is_reported_on_the_exact_commit(self):
        self.assertEqual(self.check()["state"], "success")
        self.assertEqual(self.states(), ["pending", "success"])
        self.assertEqual({where for where, _ in self.posted}, {f"repos/example/tool/statuses/{self.sha}"})
        self.assertEqual(self.ran[0][1]["os"], "macos")

    def test_unsaved_edits_are_not_what_gets_tested(self):
        (self.project / "file.txt").write_text("unsaved")
        self.check()
        self.assertEqual(self.ran[0][0], "wanted")
        self.assertEqual((self.project / "file.txt").read_text(), "unsaved")

    def test_a_newer_local_commit_is_not_what_gets_tested(self):
        commit(self.project, "newer")
        self.check()
        self.assertEqual(self.ran[0][0], "wanted")

    def test_a_commit_the_project_already_has_is_not_downloaded_again(self):
        with patch.object(checks, "repository", return_value=("example/tool", "https://github.invalid/none")):
            self.check()
        self.assertEqual(self.ran[0][0], "wanted")

    def test_nothing_is_sent_to_github_unless_asked(self):
        self.assertFalse(self.check(report=False)["reported"])
        self.assertEqual(self.posted, [])
        self.assertEqual(len(self.ran), 1)

    def test_a_fork_is_refused_before_anything_runs(self):
        for repo in ({"full_name": "stranger/tool"}, None):
            self.pull["head"]["repo"] = repo
            with self.assertRaisesRegex(ValueError, "fork"):
                self.check()
        self.assertEqual((self.ran, self.posted), ([], []))

    def test_a_closed_pull_request_is_refused(self):
        self.pull["state"] = "closed"
        with self.assertRaises(ValueError):
            self.check()
        self.assertEqual((self.ran, self.posted), ([], []))

    def test_a_failing_command_is_reported_as_a_failure(self):
        self.outcome.update(state="failed", exit=1)
        self.assertEqual(self.check()["state"], "failure")
        self.assertEqual(self.states(), ["pending", "failure"])

    def explained(self, cause, *outcomes):
        found = {"by": "model", "cause": cause, "evidence": "private line", "next": "do it"}
        with patch.object(checks, "execute", side_effect=[dict(o) for o in outcomes]) as ran, \
                patch.object(checks.diagnosis, "explain", return_value=found):
            return self.check(), ran.call_count

    def test_the_model_explains_a_failure_but_cannot_excuse_it(self):
        failed = {**self.outcome, "state": "failed", "exit": 1, "host": "box"}
        result, runs = self.explained("test", failed)
        self.assertEqual((result["state"], result["why"]["cause"], runs), ("failure", "test", 1))
        self.assertNotIn("private line", str(self.posted))

    def test_a_bad_download_is_tried_once_more(self):
        failed = {**self.outcome, "state": "failed", "exit": 1, "host": "box"}
        result, runs = self.explained("download", failed, self.outcome)
        self.assertEqual((result["state"], result["attempts"], result["why"], runs), ("success", 2, None, 2))
        self.pause.assert_called_with(checks.RETRY_PAUSE)
        result, runs = self.explained("download", failed, failed)
        self.assertEqual((result["state"], runs), ("failure", 2))

    def test_the_explanation_is_about_the_last_attempt(self):
        failed = {**self.outcome, "state": "failed", "exit": 1, "host": "box"}
        found = [{"by": "model", "cause": cause, "evidence": "", "next": ""} for cause in ("download", "test")]
        with patch.object(checks, "execute", side_effect=[dict(failed), dict(failed)]), \
                patch.object(checks.diagnosis, "explain", side_effect=found):
            result = self.check()
        self.assertEqual((result["state"], result["why"]["cause"], result["attempts"]), ("failure", "test", 2))

    def test_an_unverified_receipt_is_never_a_pass(self):
        self.outcome["verified"] = False
        self.assertEqual(self.check()["state"], "error")
        self.assertEqual(self.states(), ["pending", "error"])

    def test_a_cancelled_or_lost_job_is_an_error(self):
        for state in ("cancelled", "lost"):
            self.posted.clear()
            self.outcome = {"state": state, "verified": False, "exit": None, "elapsed": 0, "id": "a" * 16}
            self.assertEqual(self.check()["state"], "error")
            self.assertEqual(self.states(), ["pending", "error"])

    def test_source_changed_during_the_run_is_an_error(self):
        def tamper(config, root, spec, wait, origin=None):
            (root / "file.txt").write_text("changed")
            return self.outcome
        with patch.object(checks, "execute", side_effect=tamper):
            self.assertEqual(self.check()["state"], "error")

    def test_a_job_that_could_not_start_is_reported(self):
        self.outcome = RuntimeError("Broker returned 2")
        with self.assertRaises(RuntimeError):
            self.check()
        self.assertEqual(self.states(), ["pending", "error"])

    def test_an_unfinished_job_stays_pending(self):
        for outcome in ({"id": "a" * 16, "state": "unfinished"}, KeyboardInterrupt()):
            self.posted.clear()
            self.outcome = outcome
            if isinstance(outcome, dict):
                result = self.check()
                self.assertEqual((result["state"], result["job"]), ("pending", "a" * 16))
            else:
                with self.assertRaises(KeyboardInterrupt):
                    self.check()
            self.assertEqual(self.states(), ["pending"])

    def test_the_result_cannot_pass_for_the_required_check(self):
        for name in ("macos", "linux", "windows"):
            self.assertNotEqual(checks.label(name).casefold(), "conductor checks")
            self.assertIn("own computer", checks.label(name))

    def test_nothing_private_is_published(self):
        self.outcome["host"] = "private-host"
        self.check()
        self.assertNotIn("private-host", str(self.posted))
        self.assertNotIn(str(self.project), str(self.posted))
        self.assertNotIn("make", str(self.posted))

    def test_the_command_line(self):
        with patch.object(checks, "run", return_value={"state": "success"}) as run:
            args = cli.parser().parse_args(["check", "19", "--project", str(self.project), "--", "make", "test"])
            self.assertEqual(cli.process(args, self.config), 0)
            self.assertEqual(run.call_args.args[2:], (19, ["make", "test"]))
            self.assertFalse(run.call_args.kwargs["report"])
            run.return_value = {"state": "failure"}
            self.assertEqual(cli.process(args, self.config), 1)


BILLING = ("The job was not started because recent account payments have failed or your spending limit "
           "needs to be increased. Please check the 'Billing & plans' section in your settings")
NO_MAC = "The job was not acquired by Runner of type hosted even after multiple attempts"


class Blocked(OwnCheck):
    def setUp(self):
        super().setUp()
        self.found = [("Linux", "failure", BILLING), ("Mac", "cancelled", NO_MAC), ("Lint", "failure", "exit 1"),
                      ("Docs", "success", ""), ("Later", "skipped", ""), ("Slow", None, "")]
        self.config["ownChecks"] = {"example/tool": {
            name: {"os": "linux", "memory": 2, "argv": ["test", name]} for name in ("Linux", "Lint", "Docs", "Later")}}

    def github(self, resource, fields=None):
        if fields is None and resource.endswith("/check-runs?per_page=100"):
            self.assertIn(self.sha, resource)
            return {"check_runs": [{"id": i, "name": n, "conclusion": c, "status": "completed" if c else "queued"}
                                   for i, (n, c, _) in enumerate(self.found)]}
        if fields is None and resource.endswith("/annotations"):
            return [{"message": self.found[int(resource.split("/")[-2])][2]}]
        return super().github(resource, fields)

    def kinds(self):
        return {row["check"]: row["kind"] for row in checks.diagnose("example/tool", self.sha)}

    def test_tells_a_refusal_from_a_real_failure(self):
        self.assertEqual(self.kinds(), {"Linux": "refused", "Mac": "no computer", "Lint": "failed",
                                        "Docs": "passed", "Later": "skipped", "Slow": "waiting"})

    def test_an_unknown_reason_counts_as_a_real_failure(self):
        self.found = [("Linux", "failure", "something new"), ("Mac", "cancelled", "")]
        self.assertEqual(set(self.kinds().values()), {"failed", "cancelled"})

    def test_runs_only_what_github_never_ran_and_the_owner_approved(self):
        result = checks.unblock(self.config, self.project, 19)
        self.assertEqual([spec["argv"] for _, spec in self.ran], [["test", "Linux"], ["test", "Later"]])
        self.assertEqual(result["failed"], ["Lint"])
        self.assertEqual(result["noRecipe"], ["Mac", "Slow"])
        self.assertEqual(self.posted, [])

    def test_a_real_failure_is_never_a_success(self):
        self.assertEqual(checks.unblock(self.config, self.project, 19)["state"], "failure")

    def test_an_unapproved_check_leaves_the_answer_open(self):
        self.found = [f for f in self.found if f[0] != "Lint"]
        self.assertEqual(checks.unblock(self.config, self.project, 19)["state"], "pending")

    def test_everything_covered_is_a_success(self):
        self.found = [("Linux", "failure", BILLING), ("Docs", "success", "")]
        self.assertEqual(checks.unblock(self.config, self.project, 19)["state"], "success")
        self.outcome.update(state="failed", exit=1)
        self.assertEqual(checks.unblock(self.config, self.project, 19)["state"], "failure")

    def test_no_checks_at_all_is_not_a_success(self):
        self.found = []
        self.assertEqual(checks.unblock(self.config, self.project, 19)["state"], "pending")

    def test_a_fork_is_refused_here_too(self):
        self.pull["head"]["repo"] = None
        with self.assertRaisesRegex(ValueError, "fork"):
            checks.unblock(self.config, self.project, 19)
        self.assertEqual(self.ran, [])


class Following(unittest.TestCase):
    def job(self, state, result=None):
        return {"jobs": [{"id": "a" * 16, "state": state, "host": "box", "result": result, "spec": {}}]}

    def follow(self, views, receipt=None, wait=60):
        with patch.object(checks.broker, "invoke", return_value={"id": "a" * 16}), \
                patch.object(checks.broker, "status", side_effect=views), \
                patch.object(checks.broker, "receipt_summary", return_value=receipt), \
                patch.object(checks, "time", clock()):
            return checks.execute({"backend": "buildctl"}, Path("."), {}, wait)

    def test_waits_for_the_job_and_reads_its_receipt(self):
        receipt = {"verified": True, "exit": 0, "elapsed": 5}
        done = self.follow([{"jobs": []}, self.job("running"), self.job("succeeded", 0)], receipt)
        self.assertEqual((done["state"], done["verified"], done["exit"]), ("succeeded", True, 0))

    def test_one_failed_status_read_does_not_lose_the_job(self):
        views = [RuntimeError("timed out"), self.job("failed", 1)]
        self.assertEqual(self.follow(views, {"verified": True, "exit": 1, "elapsed": 1})["exit"], 1)

    def test_a_missing_receipt_is_not_verified(self):
        self.assertFalse(self.follow([self.job("succeeded", 0)] * 9, None)["verified"])

    def test_gives_up_waiting_without_inventing_a_result(self):
        stuck = self.job("queued")
        stuck["jobs"][0]["reason"] = "box: missing podman"
        self.assertEqual(self.follow([stuck], wait=0),
                         {"id": "a" * 16, "state": "unfinished", "waiting": "box: missing podman"})

    def test_a_clock_that_has_not_ticked_still_ends_the_wait(self):
        with patch.object(checks.time, "monotonic", return_value=7.0):
            self.assertEqual(self.follow([self.job("running")], wait=0)["state"], "unfinished")


class Network(unittest.TestCase):
    def ask(self, *outcomes, call=None):
        with patch.object(checks.accounts, "executable", return_value="gh"), patch.object(checks, "time", clock()), \
                patch.object(checks.subprocess, "run", side_effect=outcomes) as ran:
            try:
                return (call or (lambda: checks.github("repos/a/b")))(), ran.call_count
            except (ValueError, RuntimeError) as error:
                return str(error), ran.call_count

    def bad(self, text, code=1):
        return subprocess.CalledProcessError(code, ["gh"], stderr=text)

    def test_a_dropped_connection_is_tried_again(self):
        good = subprocess.CompletedProcess([], 0, stdout=b"{}")
        for text in (b"net/http: TLS handshake timeout", b"unexpected EOF", b"HTTP 502"):
            self.assertEqual(self.ask(self.bad(text), self.bad(text), good), ({}, 3))
        self.assertEqual(self.ask(subprocess.TimeoutExpired("gh", 25), good), ({}, 2))

    def test_gives_up_with_a_plain_reason(self):
        self.assertEqual(self.ask(*[self.bad(b"unexpected EOF")] * 4), ("Could not reach GitHub. Try again.", 4))

    def test_a_refusal_is_not_repeated(self):
        for text in (b"gh: Not Found (HTTP 404)", b"gh: Bad credentials (HTTP 401)"):
            message, calls = self.ask(self.bad(text))
            self.assertEqual(calls, 1)
            self.assertIn("HTTP 40", message)

    def test_a_download_is_tried_again_too(self):
        dropped = self.bad("fatal: unable to access: Failed to connect", 128)
        with patch.object(checks, "time", clock()), patch.object(cloud, "git", side_effect=[dropped, "done"]) as git:
            checks.download(Path("."), "https://github.com/a/b", "a" * 40)
        self.assertEqual(git.call_count, 2)


class Origin(unittest.TestCase):
    def test_only_a_plain_github_address_is_accepted(self):
        for url in ("https://github.com/example/tool.git", "git@github.com:example/tool"):
            with patch.object(cloud, "git", return_value=url):
                self.assertEqual(checks.repository(Path("."))[0], "example/tool")
        for url in ("https://token@github.com/example/tool", "https://example.com/example/tool",
                    "https://github.com/example/tool/extra", "ext::sh -c id"):
            with patch.object(cloud, "git", return_value=url), self.assertRaises(ValueError):
                checks.repository(Path("."))
