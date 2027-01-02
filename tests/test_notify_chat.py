"""Tests for the notify-bot DM input channel (v1.1.0, owner spec 2027-01-02).

The notification bot's private chat is a second input channel for the agent.
What is unit-tested here (pure logic):

- session keys are namespaced per channel — the notify chat id equals the
  user id (== the Saved Messages key), so without the ":notify" suffix the
  two channels would share one conversation;
- on_notify_message gates: private chats only, the bot's own messages out,
  allowed users only, attachments get a hint instead of a run;
- the notify context is set during the dispatch and restored afterwards;
- runs originating in the notify DM skip the 🔔 DM notification (the answer
  already lands in the chat the requester is reading);
- the redelivery guard and the anti-loop register (reply.py) are namespaced
  by receiving client — a notify-DM message can no longer collide with a
  userbot message that happens to share the same (chat_id, message_id).

The live registration on the notify client (client.py) is integration-level.
"""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import handlers, notify, reply, sessions  # noqa: E402
from pocket_agent.backends import AgentResult  # noqa: E402
from pyrogram.enums import ChatType  # noqa: E402


def _msg(chat_type=ChatType.PRIVATE, outgoing=False, attach=False):
    m = SimpleNamespace(
        id=5,
        chat=SimpleNamespace(id=42, type=chat_type),
        from_user=SimpleNamespace(id=7),
        outgoing=outgoing,
        reply_to_message=None,
        text="привет",
        caption=None,
    )
    if attach:
        m.photo = SimpleNamespace(file_id="f")
    return m


class TestNotifySessionKeys(unittest.TestCase):
    def test_default_keys_unchanged(self):
        self.assertEqual(sessions.session_key(42), "42")
        self.assertEqual(sessions.session_key(42, sandbox=True), "42:sandbox")

    def test_notify_context_suffixes(self):
        sessions.set_notify_context(True)
        self.addCleanup(sessions.set_notify_context, False)
        self.assertTrue(sessions.in_notify_context())
        self.assertEqual(sessions.session_key(42), "42:notify")
        self.assertEqual(sessions.session_key(42, sandbox=True), "42:notify:sandbox")

    def test_context_reset_restores_plain_key(self):
        sessions.set_notify_context(True)
        sessions.set_notify_context(False)
        self.assertFalse(sessions.in_notify_context())
        self.assertEqual(sessions.session_key(42), "42")


class TestOnNotifyMessageGates(unittest.TestCase):
    def setUp(self):
        self._allowed = patch.object(handlers, "_is_allowed_user", return_value=True)
        self._allowed.start()
        self.addCleanup(self._allowed.stop)
        self._on_all = patch.object(handlers, "on_all_message", AsyncMock())
        self.on_all = self._on_all.start()
        self.addCleanup(self._on_all.stop)
        self._reply = patch.object(handlers, "_reply", AsyncMock())
        self.reply_mock = self._reply.start()
        self.addCleanup(self._reply.stop)

    def test_group_chat_ignored(self):
        asyncio.run(handlers.on_notify_message(MagicMock(), _msg(chat_type=ChatType.GROUP)))
        self.on_all.assert_not_awaited()

    def test_string_chat_type_is_not_enough(self):
        # Regression: kurigram's Chat.type is an ENUM — a message carrying the
        # bare string "private" (the old buggy comparison) must be rejected,
        # not silently processed as a private chat.
        asyncio.run(handlers.on_notify_message(
            MagicMock(), _msg(chat_type="private")))
        self.on_all.assert_not_awaited()

    def test_bot_chat_type_accepted(self):
        # A private chat whose peer parses as ChatType.BOT is still private.
        asyncio.run(handlers.on_notify_message(
            MagicMock(), _msg(chat_type=ChatType.BOT)))
        self.on_all.assert_awaited_once()

    def test_bot_own_message_ignored(self):
        asyncio.run(handlers.on_notify_message(MagicMock(), _msg(outgoing=True)))
        self.on_all.assert_not_awaited()

    def test_stranger_ignored_silently(self):
        with patch.object(handlers, "_is_allowed_user", return_value=False):
            asyncio.run(handlers.on_notify_message(MagicMock(), _msg()))
        self.on_all.assert_not_awaited()
        self.reply_mock.assert_not_awaited()

    def test_attachment_routes_to_the_regular_pipeline(self):
        # Owner reversed the text-only decision (2027-01-02): an attachment
        # in the notify DM goes through the full regular pipeline — no hint,
        # no special gate; on_all_message classifies and buffers it.
        asyncio.run(handlers.on_notify_message(MagicMock(), _msg(attach=True)))
        self.on_all.assert_awaited_once()
        self.assertFalse(self.on_all.call_args.kwargs.get("chat_check", True))
        self.reply_mock.assert_not_awaited()

    def test_allowed_text_routes_without_chat_check(self):
        asyncio.run(handlers.on_notify_message(MagicMock(), _msg()))
        self.on_all.assert_awaited_once()
        self.assertFalse(self.on_all.call_args.kwargs.get("chat_check", True))

    def test_notify_context_set_during_and_restored_after(self):
        seen = {}

        async def _spy(client, message, chat_check=True):
            seen["during"] = sessions.in_notify_context()

        with patch.object(handlers, "on_all_message", side_effect=_spy):
            asyncio.run(handlers.on_notify_message(MagicMock(), _msg()))
        self.assertTrue(seen["during"])
        self.assertFalse(sessions.in_notify_context())


class TestNotifySkipForNotifyRuns(unittest.TestCase):
    """A run that originated in the notify DM gets no 🔔 DM notification."""

    def _run(self, notify_ctx: bool):
        st = MagicMock()
        st.project_root = "/tmp/proj"
        st.chat_sessions = {}
        handlers._chat_locks.clear()
        with patch.object(handlers, "run_agent",
                           AsyncMock(return_value=AgentResult(text="Done", session_id="s"))), \
             patch.object(handlers, "_reply",
                           AsyncMock(return_value=SimpleNamespace(
                               chat=SimpleNamespace(id=42), id=9))), \
             patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"), \
             patch.object(notify, "notify_run", AsyncMock()) as nr:
            msg = _msg()
            sessions.set_notify_context(notify_ctx)
            try:
                asyncio.run(handlers._run_and_reply(
                    SimpleNamespace(delete_messages=AsyncMock()), msg, st, "привет", []))
            finally:
                sessions.set_notify_context(False)
        return nr

    def test_notify_run_skipped_in_notify_context(self):
        self._run(True).assert_not_awaited()

    def test_notify_run_sent_in_regular_context(self):
        self._run(False).assert_awaited_once()


class TestSeenRegisterNamespaced(unittest.TestCase):
    """reply._msg_key namespaces the registers by the receiving client."""

    def setUp(self):
        reply._SEEN_INCOMING.clear()
        reply._BOT_SENT.clear()

    def _pair(self):
        a = SimpleNamespace(id=5, chat=SimpleNamespace(id=42), _client=object())
        b = SimpleNamespace(id=5, chat=SimpleNamespace(id=42), _client=object())
        return a, b

    def test_same_ids_different_clients_no_redelivery_collision(self):
        a, b = self._pair()
        self.assertFalse(reply.mark_seen(a))
        self.assertFalse(reply.mark_seen(b))  # other client → genuine message
        self.assertTrue(reply.mark_seen(a))   # same client → redelivery
        self.assertTrue(reply.mark_seen(b))

    def test_sent_register_per_client(self):
        a, b = self._pair()
        reply.register_sent(a)
        self.assertTrue(reply.is_bot_message(a))
        self.assertFalse(reply.is_bot_message(b))


if __name__ == "__main__":
    unittest.main()
