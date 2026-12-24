import json
from pathlib import Path
import unittest
from unittest.mock import patch

from conductor_fleet import cli, diagnosis

CONFIG = {"name": "box", "advise": True, "plannerHost": "box", "plannerEndpoint": "http://127.0.0.1:18150",
          "model": "local"}
JOB = "a" * 16


def reply(**answer):
    return {"choices": [{"message": {"content": json.dumps(answer)}}]}


class Diagnosis(unittest.TestCase):
    def judge(self, answer, lines=("ok", "error: missing openssh"), available=True):
        with patch.object(diagnosis.planning, "models", return_value=[{"id": "local", "available": available}]), \
                patch.object(diagnosis.planning, "local_call", return_value=answer) as call:
            result = diagnosis.judge(CONFIG, list(lines))
        self.sent = json.dumps(call.call_args.args[2])
        return result

    def test_the_model_names_a_cause_and_a_real_line(self):
        self.assertEqual(self.judge(reply(line=2, cause="dependency")), {"line": 2, "cause": "dependency"})
        self.assertIn("2: error: missing openssh", self.sent)

    def test_an_answer_outside_the_list_is_refused(self):
        for bad in ({"line": 3, "cause": "test"}, {"line": 1, "cause": "passed"}, {"line": True, "cause": "test"}):
            with self.assertRaises(ValueError):
                self.judge(reply(**bad))

    def test_a_busy_model_is_not_disturbed(self):
        with self.assertRaisesRegex(ValueError, "Waiting"):
            self.judge(reply(line=1, cause="test"), available=False)

    def test_the_excerpt_hides_secrets_and_keeps_early_errors(self):
        log = "error: first cause\nAPI_TOKEN=hunter2\n" + "fine\n" * 500 + "\x1b[31mghp_abcdefghij\x1b[0m end"
        lines = diagnosis.excerpt(log)
        self.assertIn("error: first cause", lines)
        self.assertLessEqual(len(lines), diagnosis.MAX_LINES)
        self.assertNotIn("hunter2", " ".join(lines))
        self.assertNotIn("ghp_", " ".join(lines))
        self.assertNotIn("\x1b", " ".join(lines))

    def test_secrets_are_hidden_in_every_common_shape(self):
        for line in ('"password": "hunter2 more"', "api-key: hunter2", "Authorization: Basic hunter2",
                     "https://me:hunter2@example.com/x", "tool --password hunter2 --x", "tool --token=hunter2",
                     "-----BEGIN PRIVATE KEY-----hunter2", "client_secret => hunter2", "Cookie: id=hunter2",
                     "https://example.com/?sig=1&access_token=hunter2"):
            self.assertNotIn("hunter2", " ".join(diagnosis.excerpt("error " + line)), line)

    def test_ordinary_errors_stay_readable(self):
        line = "SyntaxError: Unexpected token '<' in JSON"
        self.assertEqual(diagnosis.excerpt(line), [line])

    def test_a_long_line_cannot_cut_a_secret_out_of_the_mask(self):
        self.assertNotIn("hunter2", " ".join(diagnosis.excerpt("x" * 225 + " password=hunter2")))

    def test_the_standby_answers_when_the_first_cannot(self):
        config = {**CONFIG, "plannerHost": "far", "plannerStandby": ["box"]}
        with patch.object(diagnosis.connections, "ssh", side_effect=ValueError), \
                patch.object(diagnosis, "judge", return_value={"line": 1, "cause": "test"}):
            self.assertEqual(diagnosis.ask(config, ["x"])["cause"], "test")

    def test_explains_with_the_line_from_the_log(self):
        with patch.object(diagnosis, "read_log", return_value="ok\nmissing openssh"), \
                patch.object(diagnosis, "ask", return_value={"line": 2, "cause": "dependency"}):
            found = diagnosis.explain(CONFIG, JOB, "box")
        self.assertEqual((found["evidence"], found["by"]), ("missing openssh", "model"))

    def test_no_model_means_no_explanation(self):
        with patch.object(diagnosis, "read_log", return_value="x"), \
                patch.object(diagnosis, "ask", side_effect=ValueError):
            self.assertIsNone(diagnosis.explain(CONFIG, JOB, "box"))
        self.assertIsNone(diagnosis.explain({**CONFIG, "advise": False}, JOB, "box"))

    def test_only_the_log_of_that_job_is_read(self):
        for path in ("/etc/passwd", f"/runs/{'b' * 16}/build.log", None):
            with patch.object(diagnosis.broker, "local_receipt", return_value={"log": path}), \
                    self.assertRaises(ValueError):
                diagnosis.read_log(CONFIG, JOB, "box")

    def test_the_other_machine_can_be_asked(self):
        with patch.object(cli.sys, "stdin") as stdin, patch.object(cli, "load", return_value=CONFIG), \
                patch.object(diagnosis, "judge", return_value={"line": 1, "cause": "test"}) as judge:
            stdin.buffer.read.return_value = b'["x"]'
            self.assertEqual(cli.main(["_diagnose"]), 0)
        self.assertEqual(judge.call_args.args[1], ["x"])
