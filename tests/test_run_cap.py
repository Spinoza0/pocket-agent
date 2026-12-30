"""Unit tests for the wall-clock ceiling on agent runs.

AGENT_TIMEOUT_SECONDS stops a STALLED run (no output for the window);
AGENT_MAX_RUN_SECONDS stops a run that keeps writing forever (retry loop,
toolchain loop). runner._pick_wait decides which limit fires — pure logic,
tested here. The end-to-end case uses a real subprocess that keeps writing,
so the idle limit can never fire — only the cap can.
"""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import i18n, runner  # noqa: E402


class TestPickWait(unittest.TestCase):
    NOW = 1000.0

    def test_cap_reached_wins_over_idle(self):
        # Both limits reached (idle 10s long gone, cap 20s long gone) —
        # the cap report wins.
        wait, fired = runner._pick_wait(
            now=self.NOW, run_start=0.0, last_activity=self.NOW - 5,
            idle_limit=10, cap_limit=20)
        self.assertEqual(fired, "cap")
        self.assertEqual(wait, 0.0)

    def test_idle_reached(self):
        wait, fired = runner._pick_wait(
            now=self.NOW, run_start=self.NOW - 5, last_activity=self.NOW - 100,
            idle_limit=10, cap_limit=3600)
        self.assertEqual(fired, "idle")

    def test_no_limit_reached_returns_min_wait(self):
        wait, fired = runner._pick_wait(
            now=self.NOW, run_start=self.NOW - 5, last_activity=self.NOW - 2,
            idle_limit=10, cap_limit=3600)
        self.assertIsNone(fired)
        # min(idle left = 8, cap left = 3595) = 8
        self.assertAlmostEqual(wait, 8.0)

    def test_cap_is_the_shorter_wait_when_closer(self):
        wait, fired = runner._pick_wait(
            now=self.NOW, run_start=self.NOW - 3590, last_activity=self.NOW,
            idle_limit=600, cap_limit=3600)
        self.assertIsNone(fired)
        # cap left = 10 < idle left = 600
        self.assertAlmostEqual(wait, 10.0)

    def test_idle_disabled(self):
        wait, fired = runner._pick_wait(
            now=self.NOW, run_start=self.NOW - 5, last_activity=self.NOW - 9999,
            idle_limit=0, cap_limit=3600)
        self.assertIsNone(fired)
        self.assertAlmostEqual(wait, 3595.0)

    def test_cap_disabled(self):
        wait, fired = runner._pick_wait(
            now=self.NOW, run_start=0.0, last_activity=self.NOW - 3,
            idle_limit=10, cap_limit=0)
        self.assertIsNone(fired)
        self.assertAlmostEqual(wait, 7.0)


class TestCapEndToEnd(unittest.TestCase):
    """A run that keeps writing output must be stopped by the wall-clock cap."""

    def test_cap_kills_chatty_run(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                with patch.object(
                        runner, "build_command",
                        lambda *a, **k: ["bash", "-c",
                                         "while true; do echo tick; sleep 0.2; done"]), \
                     patch.object(runner.config, "AGENT_MAX_RUN_SECONDS", 1), \
                     patch.object(runner.config, "AGENT_TIMEOUT_SECONDS", 600):
                    return await asyncio.wait_for(
                        runner.run_agent("tick forever", Path(tmp)), timeout=30)

        res = asyncio.run(scenario())
        self.assertEqual(res.exit_code, 1)
        self.assertIn(i18n.t("runner.cap_exceeded", minutes=1), res.text)


if __name__ == "__main__":
    unittest.main()