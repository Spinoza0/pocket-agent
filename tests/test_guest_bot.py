"""Unit tests for the guest-mode bot handler (Bot API 10.0 @mention summon).

on_guest_message must: gate by ALLOWED_USERS (chat is NOT restricted — that is
the point of guest mode), strip the "@botname" trigger, run the agent once per
(chat, user) pair, save the session under the guest key, deliver one
answer_guest_query card, and fall back to a DM when the guest window expired.
"""

import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import config  # noqa: E402
from pocket_agent import handlers  # noqa: E402
from pocket_agent.sessions import guest_session_key  # noqa: E402

USER_ID = 111
CHAT_ID = -100999
GUEST_KEY = f"guest:{CHAT_ID}:{USER_ID}"


def _msg(text="@testbot приведи пример", reply_to=None, uid=USER_ID, mid=1):
    return SimpleNamespace(
        id=mid,
        text=text,
        caption=None,
        from_user=SimpleNamespace(id=uid, first_name="Ivan", username=None),
        reply_to_message=reply_to,
        chat=SimpleNamespace(id=CHAT_ID),
        guest_query_id="42",
    )


def _client():
    return SimpleNamespace(
        answer_guest_query=AsyncMock(),
        send_message=AsyncMock(),
    )


def _answer_text(client):
    """Extract the delivered text from the answer_guest_query call."""
    _, result = client.answer_guest_query.call_args[0]
    return result.input_message_content.message_text


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.project = Path(self.tmp.name)
        self.st = SimpleNamespace(
            project_root=str(self.project),
            chat_sessions={},
        )
        self.client = _client()

        self.patches = [
            mock.patch.object(config, "ALLOWED_USERS", {USER_ID}),
            mock.patch.object(handlers, "is_bot_message", lambda m: False),
            mock.patch.object(handlers, "mark_seen", lambda m: False),
            mock.patch.object(handlers, "_with_author_block",
                              lambda prompt, message: prompt),
            mock.patch.object(handlers, "set_active_cwd", lambda p: None),
            mock.patch.object(handlers, "store",
                              SimpleNamespace(get_or_init=lambda uid: self.st,
                                              update=lambda st: None)),
            mock.patch.object(handlers, "collect_reply_context",
                              AsyncMock(return_value=SimpleNamespace(
                                  text_block="", image_paths=[]))),
            mock.patch.object(handlers, "run_agent",
                              AsyncMock(return_value=SimpleNamespace(
                                  text="ответ агента", session_id="ses_test",
                                  exit_code=0))),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_handler(self, msg):
        asyncio.run(handlers.on_guest_message(self.client, msg))


class TestAccessGate(_Base):
    """Access is by USER only — a foreign chat member is ignored silently."""

    def test_disallowed_user_ignored(self):
        with mock.patch.object(config, "ALLOWED_USERS", {222}):
            self.run_handler(_msg())
        self.client.answer_guest_query.assert_not_called()
        handlers.run_agent.assert_not_called()

    def test_allowed_user_proceeds(self):
        self.run_handler(_msg())
        handlers.run_agent.assert_called_once()


class TestQueryHandling(_Base):
    def test_mention_prefix_stripped(self):
        self.run_handler(_msg(text="@testbot приведи пример"))
        prompt = handlers.run_agent.call_args[0][0]
        self.assertEqual(prompt, "приведи пример")

    def test_empty_query_gets_need_text_card(self):
        self.run_handler(_msg(text="@testbot"))
        handlers.run_agent.assert_not_called()
        self.client.answer_guest_query.assert_called_once()
        # A hint card goes out — text must be non-empty in any locale.
        self.assertTrue(_answer_text(self.client).strip())

    def test_reply_without_text_still_runs(self):
        quote = _msg(text="исходное сообщение", mid=2)
        self.run_handler(_msg(text="@testbot", reply_to=quote))
        handlers.run_agent.assert_called_once()

    def test_session_saved_under_guest_key(self):
        self.run_handler(_msg())
        self.assertEqual(self.st.chat_sessions.get(GUEST_KEY), "ses_test")

    def test_session_key_isolated_per_user(self):
        with mock.patch.object(config, "ALLOWED_USERS", {USER_ID, 333}):
            self.run_handler(_msg(text="@testbot вопрос", uid=333))
        other_key = guest_session_key(CHAT_ID, 333)
        self.assertIn(other_key, self.st.chat_sessions)
        self.assertNotIn(GUEST_KEY, self.st.chat_sessions)

    def test_resume_uses_pair_session(self):
        self.st.chat_sessions[GUEST_KEY] = "ses_old"
        self.run_handler(_msg())
        self.assertEqual(
            handlers.run_agent.call_args[1]["resume_session_id"], "ses_old")


class TestDelivery(_Base):
    def test_answer_card_carries_agent_text(self):
        self.run_handler(_msg())
        self.client.answer_guest_query.assert_called_once()
        self.assertEqual(_answer_text(self.client), "ответ агента")

    def test_guest_query_id_passed(self):
        self.run_handler(_msg())
        qid, _ = self.client.answer_guest_query.call_args[0]
        self.assertEqual(qid, "42")

    def test_dm_fallback_when_guest_window_expired(self):
        self.client.answer_guest_query.side_effect = \
            Exception("QUERY_EXPIRED")
        self.run_handler(_msg())
        self.client.send_message.assert_called_once_with(USER_ID,
                                                              "ответ агента")

    def test_run_error_still_delivers(self):
        handlers.run_agent.return_value = SimpleNamespace(
            text="API Error: 502", session_id="", exit_code=1)
        self.run_handler(_msg())
        self.client.answer_guest_query.assert_called_once()


if __name__ == "__main__":
    unittest.main()