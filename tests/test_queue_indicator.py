"""Tests for the honest queue indicator (owner spec, 2027-01-01).

Incident 01.01.2027 03:08:41: two messages arrived in one second; both got
"Думаю..." because the indicator text was chosen by `lock.locked()` — an
instant BEFORE `lock.acquire()`, so both saw a free lock. The fix: a per-chat
run counter bumped synchronously BEFORE the indicator send (no await between
bump and read — the check cannot race) and dropped on every exit path.
depth > 1 → "⏳ В очереди", depth 1 → "Думаю...".
"""

import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import handlers, i18n  # noqa: E402
from pocket_agent.backends import AgentResult  # noqa: E402
from pocket_agent.sessions import UserState  # noqa: E402

SM = SimpleNamespace


def _msg(chat_id, text="hi"):
    return SM(id=chat_id, chat=SM(id=chat_id), from_user=SM(id=1),
              text=text, caption=None, reply_to_message=None)


class TestDepthCounter(unittest.TestCase):
    def setUp(self):
        handlers._chat_run_depth.clear()

    def test_bump_increments(self):
        self.assertEqual(handlers._depth_bump("99"), 1)
        self.assertEqual(handlers._depth_bump("99"), 2)
        self.assertEqual(handlers._depth_bump("99"), 3)

    def test_drop_decrements_and_pops_at_zero(self):
        handlers._depth_bump("99")
        handlers._depth_bump("99")
        handlers._depth_drop("99")
        self.assertEqual(handlers._chat_run_depth["99"], 1)
        handlers._depth_drop("99")
        self.assertNotIn("99", handlers._chat_run_depth)

    def test_drop_never_goes_negative(self):
        handlers._depth_drop("99")  # nothing was bumped
        self.assertNotIn("99", handlers._chat_run_depth)

    def test_chats_are_independent(self):
        handlers._depth_bump("99")
        handlers._depth_bump("100")
        self.assertEqual(handlers._chat_run_depth["99"], 1)
        self.assertEqual(handlers._chat_run_depth["100"], 1)

    def test_busy_text_choice(self):
        self.assertEqual(handlers._busy_text(1), i18n.t("handlers.busy"))
        self.assertEqual(handlers._busy_text(2), i18n.t("handlers.queued"))


class TestQueueIndicatorRace(unittest.TestCase):
    """The incident reproduction (01.01.2027 03:08:41): the indicator text
    must be chosen BEFORE the run reaches the lock — and a second message
    arriving while the FIRST message's indicator is still in flight must see
    the queue. With the old `lock.locked()` check both messages saw a free
    lock (neither had acquired yet) and both got "Думаю..."."""

    def setUp(self):
        handlers._chat_run_depth.clear()
        handlers._chat_locks.clear()

    def _run_concurrent(self, chat_id):
        st = UserState(user_id=1)
        sent = []

        async def slow_send(message, text):
            # Simulates the ~1 s network trip of the indicator: the second
            # message must decide its text while the first is still sending.
            await asyncio.sleep(0.1)
            sent.append(text)
            return SM(chat=SM(id=message.chat.id), id=7)

        async def scenario():
            with TemporaryDirectory() as d, \
                 patch.object(handlers, "run_agent",
                              AsyncMock(return_value=AgentResult(
                                  text="ok", session_id="s1"))), \
                 patch.object(handlers, "_send_busy_indicator", slow_send), \
                 patch.object(handlers, "_send_split", AsyncMock()), \
                 patch.object(handlers, "_send_result_attachments", AsyncMock()), \
                 patch.object(handlers, "store"):
                client = SM(delete_messages=AsyncMock())
                m1 = _msg(chat_id, "Что означает это?")
                m2 = _msg(chat_id, "🛑")
                t1 = asyncio.create_task(handlers._run_and_reply(
                    client, m1, st, "Что означает это?", [], cwd=d))
                await asyncio.sleep(0.02)  # t1 is inside its indicator send
                t2 = asyncio.create_task(handlers._run_and_reply(
                    client, m2, st, "🛑", [], cwd=d))
                await asyncio.gather(t1, t2)

        asyncio.run(scenario())
        return sent

    def test_second_run_gets_queued_text(self):
        texts = self._run_concurrent(5186717773)
        self.assertEqual(len(texts), 2)
        # The first message thinks, the second one is queued — in order.
        self.assertEqual(texts[0], i18n.t("handlers.busy"))
        self.assertEqual(texts[1], i18n.t("handlers.queued"))

    def test_depth_returns_to_zero_after_both_runs(self):
        self._run_concurrent(5186717774)
        self.assertNotIn("5186717774", handlers._chat_run_depth)


class TestAttachmentQueueDrop(unittest.TestCase):
    """The buffered-package flush bumps the depth counter before its
    indicator; a pre-launch failure must drop the bump and report the error
    (the run's finally owns the drop only once the run takes over)."""

    def setUp(self):
        handlers._chat_run_depth.clear()
        handlers._chat_locks.clear()
        handlers._chat_buffers.clear()

    def _flush_attachment(self, chat_id, download_result):
        st = UserState(user_id=1, project_root="/tmp/proj")
        msg = _msg(chat_id, "")
        handlers._chat_buffers[str(chat_id)] = [
            (msg, "", st, "/tmp/proj", False, ("фото", ".jpg", False))]
        replies = []

        async def _reply(m, t):
            replies.append(t)
            return SM(chat=SM(id=chat_id), id=5)

        with patch.object(handlers, "download_media_with_retry",
                          AsyncMock(return_value=download_result)), \
             patch.object(handlers, "_reply", _reply), \
             patch.object(handlers, "_run_and_reply", AsyncMock()) as run_mock:
            client = SM(delete_messages=AsyncMock())
            asyncio.run(handlers._flush_chat_buffer(
                client, str(chat_id), False))
        return replies, run_mock

    def test_download_failure_drops_depth_and_reports(self):
        replies, run_mock = self._flush_attachment(5186717776, "ERR")
        self.assertNotIn("5186717776", handlers._chat_run_depth)
        self.assertTrue(any("ERR" in (t or "") for t in replies))
        run_mock.assert_not_called()

    def test_download_failure_indicator_was_busy(self):
        # The indicator text follows the same counter: with an empty chat it
        # must be "Думаю..." (the package is the only active run).
        replies, _ = self._flush_attachment(5186717777, "ERR")
        self.assertEqual(replies[0], i18n.t("handlers.busy"))
        self.assertIn(i18n.t("handlers.download_fail", kind="фото", e="ERR"),
                      replies)


if __name__ == "__main__":
    unittest.main()