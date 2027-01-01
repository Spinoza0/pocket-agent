"""Unit tests for hang detection and full-stop on timeout.

Two failure modes motivated these tests (incident 2027-01-01, chat session
ses_d2f19ff43ffe...):

1. FALSE KILL — the agent stream reports a tool only when it FINISHES, so one
   blocking tool longer than AGENT_TIMEOUT_SECONDS looks exactly like a hang
   and the idle timer killed real work. Fix: before killing, ask the opencode
   DB whether the session's latest tool is still "running" (runner.
   _tool_grace_seconds, pure logic; end-to-end with a silent subprocess).

2. ZOMBIE SESSION — killing the bot's subprocess does not stop the opencode
   server session: it kept working and respawning tools ~13 minutes after the
   kill. Fix: every stop path (timeout / cap / cancel) interrupts the server
   session via `opencode api session.interrupt`, which also kills the running
   tool's process (verified against a real `sleep 300`).
"""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import config, i18n, runner  # noqa: E402


def _tool_state(status: str, created_ms: float) -> dict:
    """A parsed session_part.data of type 'tool' with the given state."""
    return {"type": "tool", "name": "shell",
            "state": {"status": status, "input": {"command": "sleep 300"}},
            "time": {"created": created_ms}}


class TestLatestToolStateOrdering(unittest.TestCase):
    """The DB query must order by time_created, not ordinal: ordinal is the
    part's position inside its own message (many parts share ordinal=1, one
    message's last part can outrank newer ones), so ordinal-only ordering
    returns an arbitrary stale part. Observed 2027-01-01: /watch kept
    showing a 3.5-hour-old part; the grace check had the same blind spot."""

    def test_newest_by_time_wins_over_high_ordinal(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "opencode.db")
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE session_part (message_id TEXT, "
                       "session_id TEXT, ordinal INTEGER, type TEXT, "
                       "data TEXT, time_created INTEGER)")
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?)",
                       ("m1", "ses_order", 50, "tool",
                        json.dumps(_tool_state("completed", 1000)), 1000))
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?)",
                       ("m2", "ses_order", 1, "tool",
                        json.dumps(_tool_state("running", 2000)), 2000))
            db.commit()
            db.close()
            with patch.object(config, "OPENCODE_DB", path):
                state = runner._latest_tool_state("ses_order")
        self.assertIsNotNone(state)
        self.assertEqual(state["state"]["status"], "running")


class TestToolGrace(unittest.TestCase):
    NOW_MS = 1_798_806_000_000.0
    LIMIT = 1800

    def test_fresh_running_tool_grants_grace(self):
        # A tool that started 60 s ago with a 30-min limit: ~29 min left.
        grace = runner._tool_grace_seconds(
            _tool_state("running", self.NOW_MS - 60_000), self.NOW_MS, self.LIMIT)
        self.assertIsNotNone(grace)
        self.assertAlmostEqual(grace, self.LIMIT - 60, delta=2)

    def test_stale_running_tool_grants_nothing(self):
        # Status stuck at "running" for longer than the limit (server crashed
        # mid-tool, or the turn ended without updating the part) — no
        # exemption, a truly hung run must still die.
        grace = runner._tool_grace_seconds(
            _tool_state("running", self.NOW_MS - (self.LIMIT + 60) * 1000),
            self.NOW_MS, self.LIMIT)
        self.assertIsNone(grace)

    def test_completed_tool_grants_nothing(self):
        grace = runner._tool_grace_seconds(
            _tool_state("completed", self.NOW_MS - 60_000), self.NOW_MS, self.LIMIT)
        self.assertIsNone(grace)

    def test_error_tool_grants_nothing(self):
        grace = runner._tool_grace_seconds(
            _tool_state("error", self.NOW_MS - 60_000), self.NOW_MS, self.LIMIT)
        self.assertIsNone(grace)

    def test_missing_or_malformed_grants_nothing(self):
        self.assertIsNone(runner._tool_grace_seconds(None, self.NOW_MS, self.LIMIT))
        self.assertIsNone(runner._tool_grace_seconds({}, self.NOW_MS, self.LIMIT))
        self.assertIsNone(runner._tool_grace_seconds(
            {"state": {"status": "running", "time": {}}}, self.NOW_MS, self.LIMIT))
        self.assertIsNone(runner._tool_grace_seconds(
            {"state": {"status": "running", "time": {"created": "not-a-number"}}},
            self.NOW_MS, self.LIMIT))
        self.assertIsNone(runner._tool_grace_seconds(
            {"state": "not-a-dict", "time": {"created": self.NOW_MS}},
            self.NOW_MS, self.LIMIT))

    def test_limit_zero_disables_exemption(self):
        grace = runner._tool_grace_seconds(
            _tool_state("running", self.NOW_MS - 60_000), self.NOW_MS, 0)
        self.assertIsNone(grace)


class TestCaptureSessionId(unittest.TestCase):
    def test_opencode_shape(self):
        # opencode --format json carries "sessionID" on every event.
        self.assertEqual(
            runner._capture_session_id('{"type":"step_start","sessionID":"ses_abc"}'),
            "ses_abc")

    def test_claude_shape(self):
        # claude stream-json carries "session_id" on the system/init event.
        self.assertEqual(
            runner._capture_session_id(
                '{"type":"system","subtype":"init","session_id":"ses_xyz"}'),
            "ses_xyz")

    def test_garbage_returns_none(self):
        self.assertIsNone(runner._capture_session_id("not json"))
        self.assertIsNone(runner._capture_session_id('{"type":"text"}'))


def _run_scenario(build_cmd, timeout_s, max_run_s, tool_limit_s, tool_state,
                   interrupt_recorder=None):
    """Run runner.run_agent with the given command and patched DB/limits."""

    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            patches = [
                patch.object(runner, "build_command",
                             lambda *a, **k: build_cmd),
                patch.object(runner.config, "AGENT_BACKEND", "opencode"),
                patch.object(runner.config, "AGENT_TIMEOUT_SECONDS", timeout_s),
                patch.object(runner.config, "AGENT_MAX_RUN_SECONDS", max_run_s),
                patch.object(runner.config, "TOOL_RUN_LIMIT_SECONDS", tool_limit_s),
                patch.object(runner, "_latest_tool_state", lambda sid: tool_state),
            ]
            if interrupt_recorder is not None:
                async def fake_interrupt(sid):
                    interrupt_recorder.append(sid)
                patches.append(
                    patch.object(runner, "_interrupt_server_session", fake_interrupt))
            for p in patches:
                p.start()
            try:
                return await asyncio.wait_for(
                    runner.run_agent("task", Path(tmp),
                                      resume_session_id="ses_test_chat"),
                    timeout=60)
            finally:
                for p in reversed(patches):
                    p.stop()

    return asyncio.run(scenario())


class TestGraceEndToEnd(unittest.TestCase):
    """The idle timer must not kill a silent run whose tool is still working."""

    def test_running_tool_saves_silent_run(self):
        # A process silent for 12 s, idle limit 5 s — the idle timer fires,
        # but the DB says a tool is running (started now, 30-min limit):
        # the run waits out the grace and finishes on its own, exit 0,
        # and the server session is NOT interrupted.
        interrupts = []
        res = _run_scenario(
            ["bash", "-c", "sleep 12"],
            timeout_s=5, max_run_s=3600, tool_limit_s=1800,
            tool_state=_tool_state("running", time.time() * 1000.0),
            interrupt_recorder=interrupts)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(interrupts, [])

    def test_stale_tool_does_not_save_silent_run(self):
        # Same silent run, but the "running" tool part is already older than
        # the limit (stale status) — no grace, the run is killed and the
        # server session is interrupted.
        interrupts = []
        res = _run_scenario(
            ["bash", "-c", "sleep 60"],
            timeout_s=5, max_run_s=3600, tool_limit_s=2,
            tool_state=_tool_state("running", time.time() * 1000.0 - 10_000),
            interrupt_recorder=interrupts)
        self.assertEqual(res.exit_code, 1)
        self.assertIn(i18n.t("runner.timeout"), res.text)
        self.assertEqual(interrupts, ["ses_test_chat"])

    def test_completed_tool_does_not_save_silent_run(self):
        # The latest tool finished a minute ago; the silence that follows is
        # a real stall — kill + interrupt.
        interrupts = []
        res = _run_scenario(
            ["bash", "-c", "sleep 60"],
            timeout_s=5, max_run_s=3600, tool_limit_s=1800,
            tool_state=_tool_state("completed", time.time() * 1000.0 - 60_000),
            interrupt_recorder=interrupts)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(interrupts, ["ses_test_chat"])


class TestTimeoutInterruptsServer(unittest.TestCase):
    """Every stop path must interrupt the server session, or it outlives the run."""

    def test_cap_path_interrupts_too(self):
        # A chatty run (idle never fires) stopped by the wall-clock cap must
        # still interrupt the server session.
        interrupts = []
        res = _run_scenario(
            ["bash", "-c", "while true; do echo tick; sleep 0.2; done"],
            timeout_s=600, max_run_s=1, tool_limit_s=1800,
            tool_state=None,
            interrupt_recorder=interrupts)
        self.assertEqual(res.exit_code, 1)
        self.assertIn(i18n.t("runner.cap_exceeded", minutes=1), res.text)
        self.assertEqual(interrupts, ["ses_test_chat"])

    def test_interrupt_failure_keeps_timeout_result(self):
        # `opencode api` blowing up (missing CLI) must not turn a clean
        # timeout report into an exception.
        real_exec = asyncio.create_subprocess_exec

        async def selective_exec(*args, **kwargs):
            if args and args[0] == "opencode" and len(args) > 2 and args[1] == "api":
                raise FileNotFoundError("opencode CLI missing")
            return await real_exec(*args, **kwargs)

        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                with patch.object(
                        runner, "build_command",
                        lambda *a, **k: ["bash", "-c", "sleep 60"]), \
                     patch.object(runner.config, "AGENT_BACKEND", "opencode"), \
                     patch.object(runner.config, "AGENT_TIMEOUT_SECONDS", 5), \
                     patch.object(runner.config, "AGENT_MAX_RUN_SECONDS", 3600), \
                     patch.object(runner, "_latest_tool_state", lambda sid: None), \
                     patch.object(runner.asyncio, "create_subprocess_exec",
                                  selective_exec):
                    return await asyncio.wait_for(
                        runner.run_agent("task", Path(tmp),
                                          resume_session_id="ses_test_chat"),
                        timeout=60)

        res = asyncio.run(scenario())
        self.assertEqual(res.exit_code, 1)
        self.assertIn(i18n.t("runner.timeout"), res.text)


class TestLiveSessionIdCapture(unittest.TestCase):
    """A run with no resume id must still capture the session id from the
    stream, so the timeout path has something to interrupt."""

    def test_session_id_from_stream_reaches_the_interrupt(self):
        interrupts = []

        async def fake_interrupt(sid):
            interrupts.append(sid)

        async def scenario():
            # The command prints a JSON event carrying sessionID, then goes
            # silent past the idle limit.
            cmd = ["bash", "-c",
                   'echo \'{"type":"step_start","sessionID":"ses_from_stream"}\'; sleep 60']
            with tempfile.TemporaryDirectory() as tmp:
                with patch.object(runner, "build_command", lambda *a, **k: cmd), \
                     patch.object(runner.config, "AGENT_BACKEND", "opencode"), \
                     patch.object(runner.config, "AGENT_TIMEOUT_SECONDS", 5), \
                     patch.object(runner.config, "AGENT_MAX_RUN_SECONDS", 3600), \
                     patch.object(runner.config, "TOOL_RUN_LIMIT_SECONDS", 1800), \
                     patch.object(runner, "_latest_tool_state", lambda sid: None), \
                     patch.object(runner, "_interrupt_server_session", fake_interrupt):
                    return await asyncio.wait_for(
                        runner.run_agent("task", Path(tmp)), timeout=60)

        res = asyncio.run(scenario())
        self.assertEqual(res.exit_code, 1)
        # resume_session_id was None — the id came from the stream.
        self.assertEqual(interrupts, ["ses_from_stream"])


if __name__ == "__main__":
    unittest.main()
