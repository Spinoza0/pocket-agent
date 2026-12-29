"""Unit tests for per-chat agent sessions.

Each chat must continue only its own conversation: the session id is stored in
the user state under the chat id (UserState.chat_sessions); a chat without a
stored session starts a new one, later messages in the same chat resume it,
another chat gets its own session, and /clear forgets the chat's session.
"""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import handlers  # noqa: E402
from pocket_agent.backends import AgentResult  # noqa: E402
from pocket_agent.sessions import UserState  # noqa: E402


SM = SimpleNamespace


def _msg(chat_id):
    return SM(chat=SM(id=chat_id), from_user=SM(id=1),
              reply_to_message=None, text="hi", caption=None)


class TestUserStateChatSessions(unittest.TestCase):
    def test_roundtrip(self):
        st = UserState(user_id=1, chat_sessions={"99": "sess-a"})
        self.assertEqual(UserState.from_dict(st.to_dict()).chat_sessions,
                         {"99": "sess-a"})

    def test_missing_key_defaults_empty(self):
        self.assertEqual(UserState.from_dict({"user_id": 1}).chat_sessions, {})


class TestPerChatSessionRouting(unittest.TestCase):
    def _run(self, st, chat_id, prompt="hi", session_id=None):
        if session_id is None:
            session_id = "sess-" + str(chat_id)
        run_mock = AsyncMock(return_value=AgentResult(text="ok", session_id=session_id))
        with patch.object(handlers, "run_agent", run_mock), \
             patch.object(handlers, "_reply",
                          AsyncMock(return_value=SM(chat=SM(id=chat_id), id=7))), \
             patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            asyncio.run(handlers._run_and_reply(
                SM(delete_messages=AsyncMock()), _msg(chat_id), st, prompt, []))
        return run_mock

    def test_first_request_starts_new_session_then_saves_it(self):
        st = UserState(user_id=1)
        run = self._run(st, 99)
        self.assertIsNone(run.call_args.kwargs["resume_session_id"])
        self.assertEqual(st.chat_sessions, {"99": "sess-99"})

    def test_same_chat_resumes_its_session(self):
        st = UserState(user_id=1, chat_sessions={"99": "sess-99"})
        run = self._run(st, 99)
        self.assertEqual(run.call_args.kwargs["resume_session_id"], "sess-99")

    def test_other_chat_starts_new_session(self):
        st = UserState(user_id=1, chat_sessions={"99": "sess-99"})
        run = self._run(st, 100)
        self.assertIsNone(run.call_args.kwargs["resume_session_id"])
        self.assertEqual(st.chat_sessions, {"99": "sess-99", "100": "sess-100"})

    def test_clear_forgets_chat_session(self):
        st = UserState(user_id=1, chat_sessions={"99": "sess-99"})
        self._run(st, 99, prompt="/clear", session_id="")
        self.assertEqual(st.chat_sessions, {})


class TestAttachmentPromptRule(unittest.TestCase):
    def test_prompt_forbids_remarking_older_files(self):
        from pocket_agent import config
        self.assertIn("CURRENT message", config.ATTACHMENT_SYSTEM_PROMPT)

    def test_prompt_requires_minimal_narration(self):
        from pocket_agent import config
        self.assertIn("Answer style", config.ATTACHMENT_SYSTEM_PROMPT)
        self.assertIn("at most one short sentence", config.ATTACHMENT_SYSTEM_PROMPT)

    def test_prompt_requires_telegram_formatting(self):
        # Output travels as plain text (reply.py sends without parse_mode):
        # the built-in prompt must carry the table/section formatting rule.
        from pocket_agent import config
        self.assertIn("Telegram formatting", config.ATTACHMENT_SYSTEM_PROMPT)
        self.assertIn("row-based", config.ATTACHMENT_SYSTEM_PROMPT)

    def test_prompt_requires_code_formatting(self):
        # Code convention for plain-text Telegram: short commands in single
        # backticks, multi-line code in a ```-fenced block (both literal).
        from pocket_agent import config
        self.assertIn("single backticks", config.ATTACHMENT_SYSTEM_PROMPT)
        self.assertIn("```-fenced block", config.ATTACHMENT_SYSTEM_PROMPT)
        self.assertIn("no monospace rendering", config.ATTACHMENT_SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
