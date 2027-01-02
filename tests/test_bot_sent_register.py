"""Unit tests for the bot-sent message register (anti-loop filter).

We check that sent ids are remembered, is_bot_message flags them, and the TTL
prune drops stale keys so the register doesn't grow forever. The register key
is (chat_id, message_id): Telegram message ids are unique per chat, so the same
id in another chat must NOT be treated as the bot's own message.
"""

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import reply  # noqa: E402


SM = SimpleNamespace


def _msg(mid, cid=100):
    return SM(id=mid, chat=SM(id=cid))


class TestSentRegister(unittest.TestCase):
    def setUp(self):
        reply._BOT_SENT.clear()

    def test_register_and_flag(self):
        m = _msg(42)
        reply.register_sent(m)
        self.assertTrue(reply.is_bot_message(m))
        self.assertFalse(reply.is_bot_message(_msg(43)))

    def test_same_id_other_chat_not_flagged(self):
        # The bug this register key fixes: id 42 sent in chat 100 must not
        # swallow an incoming message with the same id 42 in chat 200.
        reply.register_sent(_msg(42, cid=100))
        self.assertTrue(reply.is_bot_message(_msg(42, cid=100)))
        self.assertFalse(reply.is_bot_message(_msg(42, cid=200)))

    def test_no_id_ignored(self):
        reply.register_sent(SM(id=None, chat=SM(id=1)))
        self.assertFalse(reply.is_bot_message(_msg(1)))

    def test_ttl_prune(self):
        m = _msg(7)
        reply.register_sent(m)
        # Age the entry beyond the TTL. Key shape: (client_namespace, chat_id,
        # message_id) — 0 = the message carries no _client (a test double).
        reply._BOT_SENT[(0, 100, 7)] = time.time() - reply._SENT_TTL - 10
        reply.register_sent(_msg(8))  # this triggers the prune
        self.assertNotIn((0, 100, 7), reply._BOT_SENT)
        self.assertIn((0, 100, 8), reply._BOT_SENT)

    def test_fresh_entry_kept(self):
        m = _msg(9)
        reply.register_sent(m)
        reply.register_sent(_msg(10))
        self.assertIn((0, 100, 9), reply._BOT_SENT)


if __name__ == "__main__":
    unittest.main()