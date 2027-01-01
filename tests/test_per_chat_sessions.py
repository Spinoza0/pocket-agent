"""Unit tests for per-chat agent sessions and per-chat run serialization.

Each chat must continue only its own conversation: the session id is stored in
the user state under the chat id (UserState.chat_sessions); a chat without a
stored session starts a new one, later messages in the same chat resume it,
another chat gets its own session, and /clear forgets the chat's session.
Sandbox (@helpbot) runs get a SEPARATE session per chat (key "chat:sandbox").
Two messages in one chat run sequentially (per-chat lock) so parallel runs
cannot resume-merge into a single session.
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
from pocket_agent.sessions import UserState, session_key  # noqa: E402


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


class TestSessionKey(unittest.TestCase):
    def test_regular_key_is_plain_chat_id(self):
        self.assertEqual(session_key(123, False), "123")

    def test_sandbox_key_has_suffix(self):
        self.assertEqual(session_key(123, True), "123:sandbox")

    def test_contexts_never_collide(self):
        self.assertNotEqual(session_key(123, False), session_key(123, True))


class TestPerChatSessionRouting(unittest.TestCase):
    def _run(self, st, chat_id, prompt="hi", session_id=None, sandbox=False):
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
                SM(delete_messages=AsyncMock()), _msg(chat_id), st, prompt, [],
                sandbox=sandbox))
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

    def test_sandbox_run_does_not_resume_regular_session(self):
        # Same chat, sandbox context: the regular conversation must NOT leak
        # into the sandbox run, and the sandbox session is stored separately.
        st = UserState(user_id=1, chat_sessions={"99": "sess-regular"})
        run = self._run(st, 99, sandbox=True)
        self.assertIsNone(run.call_args.kwargs["resume_session_id"])
        self.assertEqual(st.chat_sessions,
                         {"99": "sess-regular", "99:sandbox": "sess-99"})

    def test_regular_run_after_sandbox_keeps_its_session(self):
        st = UserState(user_id=1, chat_sessions={"99": "sess-regular",
                                                 "99:sandbox": "sess-sb"})
        run = self._run(st, 99, sandbox=False)
        self.assertEqual(run.call_args.kwargs["resume_session_id"], "sess-regular")


class TestChatRunLock(unittest.TestCase):
    def setUp(self):
        handlers._chat_locks.clear()

    def test_same_key_same_lock_different_keys_different_locks(self):
        a = handlers._chat_lock("99")
        self.assertIs(handlers._chat_lock("99"), a)
        self.assertIsNot(handlers._chat_lock("100"), a)
        self.assertIsNot(handlers._chat_lock("99:sandbox"), a)

    def test_same_chat_runs_serialize(self):
        # Two messages in one chat must not run in parallel: with the lock the
        # second run starts only after the first finished.
        order = []

        async def slow_run(*args, **kwargs):
            order.append("start")
            await asyncio.sleep(0.02)
            order.append("end")
            return AgentResult(text="ok", session_id="sess-99")

        st = UserState(user_id=1)
        msg = _msg(99)
        client = SM(delete_messages=AsyncMock())
        with patch.object(handlers, "run_agent", slow_run), \
             patch.object(handlers, "_reply",
                          AsyncMock(return_value=SM(chat=SM(id=99), id=7))), \
             patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            async def both():
                await asyncio.gather(
                    handlers._run_and_reply(client, msg, st, "first", []),
                    handlers._run_and_reply(client, msg, st, "second", []))
            asyncio.run(both())
        self.assertEqual(order, ["start", "end", "start", "end"])

    def test_different_chat_runs_stay_parallel(self):
        # Different chats have different locks — they must not block each other.
        order = []

        async def slow_run(*args, **kwargs):
            order.append("start")
            await asyncio.sleep(0.02)
            order.append("end")
            return AgentResult(text="ok", session_id="s")

        st = UserState(user_id=1)
        msg_a, msg_b = _msg(99), _msg(100)
        client = SM(delete_messages=AsyncMock())
        with patch.object(handlers, "run_agent", slow_run), \
             patch.object(handlers, "_reply",
                          AsyncMock(return_value=SM(chat=SM(id=99), id=7))), \
             patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            async def both():
                await asyncio.gather(
                    handlers._run_and_reply(client, msg_a, st, "first", []),
                    handlers._run_and_reply(client, msg_b, st, "second", []))
            asyncio.run(both())
        starts = [i for i, p in enumerate(order) if p == "start"]
        # Both runs started before the first one ended (true parallelism).
        self.assertEqual(len(starts), 2)
        self.assertLess(starts[1], order.index("end"))


class TestQueueIndicator(unittest.TestCase):
    def test_busy_chat_shows_queue_indicator(self):
        # A message arriving while a run of the same chat is active must say
        # "in queue", not "working". The indicator reads the synchronous
        # depth counter, not lock.locked() (owner rule, 2027-01-01: the old
        # check ran before lock.acquire(), so two messages in one second both
        # saw a free lock — issue 01.01.2027 03:08:41).
        from pocket_agent import i18n

        st = UserState(user_id=1)
        replies = []

        async def capture_reply(message, text, **kw):
            replies.append(text)
            return SM(chat=SM(id=99), id=7)

        async def fake_run(*a, **kw):
            return AgentResult(text="ok", session_id="s")

        handlers._chat_locks.clear()
        handlers._chat_run_depth["99"] = 1  # a previous run is still going
        with patch.object(handlers, "run_agent", fake_run), \
             patch.object(handlers, "_reply", capture_reply), \
             patch.object(handlers, "_send_split", AsyncMock()), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            asyncio.run(handlers._run_and_reply(
                SM(delete_messages=AsyncMock()), _msg(99), st, "hi", []))
        self.assertEqual(replies[0], i18n.t("handlers.queued"))
        # The run's own finally dropped its bump — the prior depth is intact.
        self.assertEqual(handlers._chat_run_depth.get("99"), 1)

    def test_idle_chat_shows_working_indicator(self):
        from pocket_agent import i18n

        st = UserState(user_id=1)
        replies = []

        async def capture_reply(message, text, **kw):
            replies.append(text)
            return SM(chat=SM(id=99), id=7)

        async def fake_run(*a, **kw):
            return AgentResult(text="ok", session_id="s")

        handlers._chat_locks.clear()
        handlers._chat_run_depth.clear()
        with patch.object(handlers, "run_agent", fake_run), \
             patch.object(handlers, "_reply", capture_reply), \
             patch.object(handlers, "_send_split", AsyncMock()), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            asyncio.run(handlers._run_and_reply(
                SM(delete_messages=AsyncMock()), _msg(99), st, "hi", []))
        self.assertEqual(replies[0], i18n.t("handlers.busy"))
        # The run left no residue in the counter.
        self.assertNotIn("99", handlers._chat_run_depth)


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
