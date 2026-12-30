"""Logging tests: the --log level parsing and the journal (stderr) handler.

The bot writes no log files — every record goes to stderr, which the service
journal carries. setup_journal_logging attaches ONE root-level StreamHandler,
so Pyrogram's loggers (propagating to root) reach the journal too.
"""

import io
import logging
import sys
import unittest

from pocket_agent import log


class TestParseLogLevel(unittest.TestCase):
    """parse_log_level: the --log[=level] flag -> journal verbosity."""

    def test_no_flag_is_default(self):
        self.assertEqual(log.parse_log_level(["python", "-m", "pocket_agent"]),
                         log._DEFAULT_LEVEL)

    def test_bare_flag_is_default(self):
        self.assertEqual(log.parse_log_level(["--log"]), log._DEFAULT_LEVEL)

    def test_log_equals_info(self):
        self.assertEqual(log.parse_log_level(["--log=info"]), logging.INFO)

    def test_log_equals_debug(self):
        self.assertEqual(log.parse_log_level(["--log=debug"]), logging.DEBUG)

    def test_log_equals_error(self):
        self.assertEqual(log.parse_log_level(["--log=error"]), logging.ERROR)

    def test_unknown_level_falls_back_to_default(self):
        self.assertEqual(log.parse_log_level(["--log=verbose"]), log._DEFAULT_LEVEL)

    def test_among_other_args(self):
        self.assertEqual(log.parse_log_level(["--log=info", "--verbose"]),
                         logging.INFO)


class TestSetupJournalLogging(unittest.TestCase):
    """setup_journal_logging attaches a stderr handler to the ROOT logger, and
    records from ANY logger (e.g. pyrogram's) reach it."""

    def test_attaches_stderr_handler_at_level(self):
        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        try:
            root.handlers = []  # basicConfig attaches only when root has none
            log.setup_journal_logging(logging.DEBUG)
            self.assertEqual(root.level, logging.DEBUG)
            handlers = [h for h in root.handlers
                        if isinstance(h, logging.StreamHandler)]
            self.assertTrue(handlers, "no StreamHandler attached to root")
            self.assertIs(handlers[0].stream, sys.stderr)
            # A record on a child logger (Pyrogram-style) must reach the handler.
            buf = io.StringIO()
            handlers[0].stream = buf
            logging.getLogger("pyrogram.connection").warning("Connection failed: boom")
            handlers[0].stream = sys.stderr
            self.assertIn("Connection failed", buf.getvalue())
        finally:
            root.handlers = saved_handlers
            root.setLevel(saved_level)

    def test_default_level_is_info(self):
        # "All logs of any kind into the journal": the default carries every
        # meaningful event; per-packet noise is DEBUG-only.
        self.assertEqual(log._DEFAULT_LEVEL, logging.INFO)


class TestLogLine(unittest.TestCase):
    """log_line: a plain one-shot write to stderr."""

    def test_writes_single_line(self):
        buf = io.StringIO()
        saved = sys.stderr
        try:
            sys.stderr = buf
            log.log_line("hello\n")
        finally:
            sys.stderr = saved
        self.assertEqual(buf.getvalue(), "hello\n")


class TestParseNoProxy(unittest.TestCase):
    """parse_no_proxy: the --no-proxy CLI switch."""

    def test_absent_is_false(self):
        self.assertFalse(log.parse_no_proxy(["pocket-agent", "--log"]))

    def test_present_is_true(self):
        self.assertTrue(log.parse_no_proxy(["pocket-agent", "--no-proxy"]))

    def test_present_alongside_log(self):
        self.assertTrue(log.parse_no_proxy(["pocket-agent", "--log=DEBUG", "--no-proxy"]))


if __name__ == "__main__":
    unittest.main()