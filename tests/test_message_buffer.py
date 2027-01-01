"""Tests for the fixed-window message buffering (owner spec, 2027-01-01).

Two messages arriving in one chat within the window must become ONE prompt
(one block per message, in arrival order) and ONE agent run with ONE
indicator — sequential runs could invert arrival order (issue 01.01.2027
03:08:41: a forward was answered before the question referencing it). A lone
message must run unchanged, only delayed by the window; a message arriving
after the window gets its own run. The pending package must be cancellable
by /stop's pre-launch path.
"""

import asyncio
import sys
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import handlers, i18n, reply  # noqa: E402
from pocket_agent.access import author_label  # noqa: E402
from pocket_agent.backends import AgentResult  # noqa: E402
from pocket_agent.sessions import UserState  # noqa: E402

SM = SimpleNamespace

# The window under test (handlers.MESSAGE_BUFFER_WINDOW_SECONDS is read at
# call time, so patching it keeps the tests fast without touching the code
# constant's value).
WINDOW = 0.05


def _msg(mid, chat_id=99, text="hi"):
    return SM(id=mid, text=text, caption=None,
              photo=None, video=None, video_note=None, audio=None, voice=None,
              document=None, animation=None, sticker=None, poll=None,
              location=None, venue=None, contact=None,
              chat=SM(id=chat_id), from_user=SM(id=1), outgoing=False,
              reply_to_message=None,
              date=datetime(2027, 1, 1, 3, 8, 41))


def _header(n, message):
    """The block header the merge would render for message #n."""
    return i18n.t("prompt.message_header", n=n,
                   author=author_label(message),
                   time=handlers._message_time(message))


class TestMergePackage(unittest.TestCase):
    def test_two_messages_merge_to_blocks_in_arrival_order(self):
        m1 = _msg(1, text="Что означает это?")
        m2 = _msg(2, text="🛑")
        package = [(m1, "Что означает это?", None, "", False),
                   (m2, "🛑", None, "", False)]
        merged = handlers._merge_package(package)
        self.assertEqual(merged, f"{_header(1, m1)}\nЧто означает это?"
                                 f"\n\n{_header(2, m2)}\n🛑")
        self.assertLess(merged.index("Что означает это?"), merged.index("🛑"))

    def test_single_message_prompt_unchanged(self):
        m1 = _msg(1, text="Что означает это?")
        package = [(m1, "Что означает это?", None, "", False)]
        self.assertEqual(handlers._merge_package(package), "Что означает это?")

    def test_message_time_renders_hh_mm_ss(self):
        self.assertRegex(handlers._message_time(_msg(1)), r"^\d{2}:\d{2}:\d{2}$")


class TestBufferedRun(unittest.TestCase):
    """End-to-end through on_all_message: the window must turn a package into
    ONE run with ONE indicator, and leave a lone message unchanged."""

    def setUp(self):
        handlers._chat_buffers.clear()
        handlers._chat_locks.clear()
        handlers._chat_run_depth.clear()
        handlers._chat_run_tasks.clear()
        reply._SEEN_INCOMING.clear()

    def _launch_and_wait(self, messages, gaps=None):
        """Dispatch the messages (optionally with pauses between them), let
        the windows close and the runs finish. Returns (prompts, busy_mock)."""
        prompts = []
        busy_mock = AsyncMock(return_value=SM(chat=SM(id=99), id=7))

        async def fake_run(prompt, **kw):
            prompts.append(prompt)
            return AgentResult(text="ok", session_id="s")

        with TemporaryDirectory() as d:
            st = UserState(user_id=1, project_root=d)
            with patch.object(handlers, "MESSAGE_BUFFER_WINDOW_SECONDS", WINDOW), \
                 patch.object(handlers, "store") as store_mock, \
                 patch.object(handlers, "_allowed", return_value=True), \
                 patch.object(handlers, "_is_sandbox_message", return_value=False), \
                 patch.object(handlers, "run_agent", fake_run), \
                 patch.object(handlers, "_send_busy_indicator", busy_mock), \
                 patch.object(handlers, "_send_with_retry", AsyncMock()), \
                 patch.object(handlers, "_send_split", AsyncMock()), \
                 patch.object(handlers, "_send_result_attachments", AsyncMock()):
                store_mock.get.return_value = st

                async def scenario():
                    for i, m in enumerate(messages):
                        await handlers.on_all_message(None, m)
                        if gaps and i < len(gaps):
                            await asyncio.sleep(gaps[i])
                    await asyncio.sleep(WINDOW * 12)

                asyncio.run(scenario())
        return prompts, busy_mock

    def test_two_messages_in_window_one_run_one_indicator(self):
        m1 = _msg(1, text="Что означает это?")
        m2 = _msg(2, text="🛑")
        prompts, busy_mock = self._launch_and_wait([m1, m2])
        self.assertEqual(len(prompts), 1)
        p = prompts[0]
        # Both messages in ONE prompt, in arrival order, each in its block.
        self.assertIn(_header(1, m1), p)
        self.assertIn(_header(2, m2), p)
        self.assertLess(p.index(_header(1, m1)), p.index(_header(2, m2)))
        self.assertIn(m1.text, p)
        self.assertIn(m2.text, p)
        # ONE indicator for the whole package, and it says "thinking".
        self.assertEqual(busy_mock.call_count, 1)
        self.assertEqual(busy_mock.call_args.args[1], i18n.t("handlers.busy"))

    def test_lone_message_runs_unchanged(self):
        m1 = _msg(1, text="Что означает это?")
        prompts, busy_mock = self._launch_and_wait([m1])
        self.assertEqual(len(prompts), 1)
        self.assertIn(m1.text, prompts[0])
        self.assertNotIn(_header(1, m1), prompts[0])
        self.assertEqual(busy_mock.call_count, 1)

    def test_message_after_window_gets_own_run(self):
        m1 = _msg(1, text="первое сообщение")
        m2 = _msg(2, text="второе сообщение")
        # The 0.3 s gap is far beyond the 0.05 s window: two packages.
        prompts, busy_mock = self._launch_and_wait([m1, m2], gaps=[0.3])
        self.assertEqual(len(prompts), 2)
        self.assertIn(m1.text, prompts[0])
        self.assertNotIn(m2.text, prompts[0])
        self.assertNotIn(_header(1, m1), prompts[0])
        self.assertIn(m2.text, prompts[1])
        self.assertNotIn(m1.text, prompts[1])
        self.assertNotIn(_header(2, m2), prompts[1])
        # Sequential runs: each indicator is an honest "thinking".
        self.assertEqual(busy_mock.call_count, 2)
        for c in busy_mock.call_args_list:
            self.assertEqual(c.args[1], i18n.t("handlers.busy"))


class TestPendingPackageStop(unittest.TestCase):
    """The flush task lives in _chat_run_tasks, so /stop's pre-launch race
    path (which cancels pending tasks instead of reporting "idle") can drop a
    package that has not launched yet."""

    def setUp(self):
        handlers._chat_buffers.clear()
        handlers._chat_run_tasks.clear()

    def test_cancelling_the_flush_task_drops_the_package(self):
        m = _msg(1, text="текст")

        async def scenario():
            handlers._enqueue_for_window(None, "99", m, "текст",
                                         UserState(user_id=1), "/p", False)
            self.assertEqual(len(handlers._chat_buffers.get("99", [])), 1)
            # Let the flush task start (it suspends on its window sleep), so
            # cancelling it lands the CancelledError INSIDE the task — like a
            # real /stop arriving during the window.
            await asyncio.sleep(0)
            tasks = handlers._chat_run_tasks.get("99", [])
            self.assertEqual(len(tasks), 1)  # the pending flush is cancellable
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # The package was dropped, not run; the registry is clean.
            self.assertNotIn("99", handlers._chat_buffers)
            self.assertEqual([t for t in handlers._chat_run_tasks.get("99", [])
                              if not t.done()], [])

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()