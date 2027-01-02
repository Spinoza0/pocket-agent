"""Unit tests for the incoming-message dedup register (redelivery guard).

Telegram may redeliver the same update after a reconnect; mark_seen must
report the duplicate so on_all_message skips it, and the TTL prune must keep
the register small.
"""

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import handlers, reply  # noqa: E402


SM = SimpleNamespace


def _msg(mid, chat_id=99, text="hi"):
    return SM(id=mid, text=text, caption=None,
              photo=None, video=None, video_note=None, audio=None, voice=None,
              document=None, animation=None, sticker=None, poll=None,
              location=None, venue=None, contact=None,
              chat=SM(id=chat_id),
              from_user=SM(id=1), outgoing=False, reply_to_message_id=None)


class TestMarkSeen(unittest.TestCase):
    def setUp(self):
        reply._SEEN_INCOMING.clear()

    def test_first_sight_then_duplicate(self):
        m = _msg(42)
        self.assertFalse(reply.mark_seen(m))
        self.assertTrue(reply.mark_seen(m))  # redelivery

    def test_same_id_different_chat(self):
        self.assertFalse(reply.mark_seen(_msg(42, chat_id=1)))
        self.assertFalse(reply.mark_seen(_msg(42, chat_id=2)))

    def test_missing_id_or_chat_not_marked(self):
        self.assertFalse(reply.mark_seen(SM(id=None, chat=SM(id=1))))
        self.assertFalse(reply.mark_seen(SM(id=1, chat=None)))
        self.assertEqual(len(reply._SEEN_INCOMING), 0)

    def test_ttl_prune(self):
        reply.mark_seen(_msg(7))
        # Key shape: (client_namespace, chat_id, message_id) — 0 = no _client.
        reply._SEEN_INCOMING[(0, 99, 7)] = time.time() - reply._SENT_TTL - 10
        reply.mark_seen(_msg(8))  # this triggers the prune
        self.assertNotIn((0, 99, 7), reply._SEEN_INCOMING)
        self.assertIn((0, 99, 8), reply._SEEN_INCOMING)


class TestDuplicateSkipped(unittest.TestCase):
    """on_all_message must process a redelivered message only once."""

    def setUp(self):
        reply._SEEN_INCOMING.clear()

    def test_second_delivery_not_dispatched(self):
        on_chat = AsyncMock()
        m = _msg(42, text="о чем это?")
        with patch.object(handlers, "is_bot_message", return_value=False), \
             patch.object(handlers, "_author", return_value=1), \
             patch.object(handlers, "_allowed", return_value=True), \
             patch.object(handlers, "_is_allowed_user", return_value=True), \
             patch.object(handlers, "_is_sandbox_message", return_value=False), \
             patch.object(handlers, "on_chat", on_chat):
            asyncio.run(handlers.on_all_message(None, m))
            asyncio.run(handlers.on_all_message(None, m))  # redelivery
        on_chat.assert_called_once()


if __name__ == "__main__":
    unittest.main()
