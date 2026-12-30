"""Unit tests for the errors module: raw-message cleanup and run classification.

The bot has no terminal UI — the console carries plain one-shot log lines
(log.log_line). Here we check _friendly (Pyrogram messages -> readable text)
and the agent-run result classifiers (_is_run_error / _is_model_unavailable).
"""

import io
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import errors as er  # noqa: E402
from pocket_agent import log  # noqa: E402


class TestFriendly(unittest.TestCase):
    """Converting raw Pyrogram messages into readable text."""

    def test_timeout(self):
        self.assertIn("no response", er._friendly('Retrying "updates.GetState" due to: Request timed out'))

    def test_gaierror(self):
        self.assertIn("resolve host", er._friendly("Connection failed: gaierror [Errno 8] nodename"))

    def test_connection(self):
        self.assertIn("No connection", er._friendly("Connection failed: Connection reset"))

    def test_interdc(self):
        self.assertIn("Telegram", er._friendly("An error occurred while Telegram was intercommunicating with DC4"))

    def test_unknown_short(self):
        self.assertEqual(er._friendly("something unclear"), "something unclear")


class TestRunError(unittest.TestCase):
    """A model/wrapper drop is detected from the exit code or the answer text."""

    def test_is_run_error_by_exit_code_and_markers(self):
        self.assertTrue(er._is_run_error(type("R", (), {"exit_code": 1, "text": "..."})()))
        self.assertTrue(er._is_run_error(type("R", (), {"exit_code": 0, "text": "API Error: 502 ..."})()))
        self.assertFalse(er._is_run_error(type("R", (), {"exit_code": 0, "text": "Exchange rate ..."})()))


class TestModelUnavailable(unittest.TestCase):
    """_is_model_unavailable: determines model unavailability (issue #5)."""

    def _res(self, text, exit_code=0):
        return type("R", (), {"text": text, "exit_code": exit_code})()

    def test_model_unavailable_markers(self):
        self.assertTrue(er._is_model_unavailable(self._res("API Error: 502 Cannot connect ...")))
        self.assertTrue(er._is_model_unavailable(self._res("Cannot connect to host")))
        self.assertTrue(er._is_model_unavailable(self._res("... 503 Service Unavailable")))
        self.assertTrue(er._is_model_unavailable(self._res("model not found")))

    def test_normal_answer_not_unavailable(self):
        self.assertFalse(er._is_model_unavailable(self._res("Exchange rate for tomorrow...")))
        self.assertFalse(er._is_model_unavailable(self._res("")))

    def test_other_error_not_unavailable(self):
        self.assertFalse(er._is_model_unavailable(self._res("Error: prompt too long")))


class TestLogLine(unittest.TestCase):
    """log_line: a plain one-shot write to stderr (the service journal carries
    it). No in-place redraw, no escape codes — the terminal UI is gone."""

    def test_writes_single_line_to_stderr(self):
        buf = io.StringIO()
        saved = sys.stderr
        try:
            sys.stderr = buf
            log.log_line("hello\n")
        finally:
            sys.stderr = saved
        self.assertEqual(buf.getvalue(), "hello\n")

    def test_empty_line_still_newline_terminated(self):
        buf = io.StringIO()
        saved = sys.stderr
        try:
            sys.stderr = buf
            log.log_line("   ")
        finally:
            sys.stderr = saved
        self.assertEqual(buf.getvalue(), "   \n")


if __name__ == "__main__":
    unittest.main()