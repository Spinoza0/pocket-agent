"""Tests for /stop, /watch, the live /status snapshot, and the two queue bugs:

- stale resume: a message queued behind a running one must continue the
  session the previous run just created (read AFTER the per-chat lock);
- revival guard: a run in flight must not write back a session that
  /switch, /new or /clear all forgot while it was running (generation counter).

Also: describe_event (live status parsing of both agents' stream lines),
fmt_dur, the /stop inline-keyboard question, the callback handler and
_stop_and_report (soft stop with a process, cancel without one).
"""

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import commands, config, handlers, i18n, process  # noqa: E402
from pocket_agent.backends import AgentResult, describe_event  # noqa: E402
from pocket_agent.process import ChatRun, fmt_dur  # noqa: E402
from pocket_agent.sessions import UserState  # noqa: E402

SM = SimpleNamespace


def _clear_registries():
    process._chat_runs.clear()
    process._chat_run_tasks.clear()
    process._chat_run_gen.clear()
    handlers._chat_locks.clear()


class TestDescribeEvent(unittest.TestCase):
    def test_claude_tool_use(self):
        line = ('{"type":"assistant","message":{"content":'
                '[{"type":"tool_use","name":"Bash"}]}}')
        self.assertEqual(describe_event(line), {"kind": "tool", "name": "Bash"})

    def test_claude_init_session(self):
        line = '{"type":"system","subtype":"init","session_id":"abc123"}'
        self.assertEqual(describe_event(line),
                         {"kind": "init", "session_id": "abc123"})

    def test_claude_result(self):
        self.assertEqual(describe_event('{"type":"result"}'), {"kind": "result"})

    def test_opencode_tool_part(self):
        line = '{"sessionID":"s1","part":{"type":"tool","tool":"Read"}}'
        self.assertEqual(describe_event(line), {"kind": "tool", "name": "Read"})

    def test_opencode_session_only(self):
        line = '{"sessionID":"s1","part":{"type":"text","text":"hi"}}'
        self.assertEqual(describe_event(line), {"kind": "init", "session_id": "s1"})

    def test_garbage_is_none(self):
        self.assertIsNone(describe_event("not json"))
        self.assertIsNone(describe_event("[1,2,3]"))
        self.assertIsNone(describe_event('{"foo":"bar"}'))
        self.assertIsNone(describe_event(""))


class TestFmtDur(unittest.TestCase):
    def test_minutes_seconds(self):
        self.assertEqual(fmt_dur(75), "1:15")
        self.assertEqual(fmt_dur(0), "0:00")
        self.assertEqual(fmt_dur(3661), "61:01")

    def test_negative_clamps_to_zero(self):
        self.assertEqual(fmt_dur(-5), "0:00")


class TestReservedCommands(unittest.TestCase):
    def test_stop_and_watch_reserved(self):
        self.assertIn("stop", commands.RESERVED_COMMANDS)
        self.assertIn("watch", commands.RESERVED_COMMANDS)


class _FakeMsg:
    def __init__(self, text="", chat_id=1, user_id=777):
        self.text = text
        self.chat = SM(id=chat_id)
        self.id = 10
        self.reply_text = AsyncMock()
        self.from_user = SM(id=user_id)
        self.edit_text = AsyncMock()
        self.delete = AsyncMock()


class _CmdBase(unittest.TestCase):
    """Common patches for on_command / callback tests."""

    def setUp(self):
        _clear_registries()
        self.addCleanup(_clear_registries)
        self._store = patch.object(commands, "store")
        self.store = self._store.start()
        self.addCleanup(self._store.stop)
        self._reply = patch.object(commands, "_reply",
                                    AsyncMock(return_value=SM(chat=SM(id=1), id=7)))
        self.reply = self._reply.start()
        self.addCleanup(self._reply.stop)
        self._bg = patch.object(commands, "_start_bg", MagicMock())
        self.bg = self._bg.start()
        self.addCleanup(self._bg.stop)
        self._stop_proc = patch.object(commands, "stop_run_process",
                                        AsyncMock(return_value=True))
        self.stop_proc = self._stop_proc.start()
        self.addCleanup(self._stop_proc.stop)
        self._allowed = patch.object(commands.config, "ALLOWED_USERS", {777})
        self._allowed.start()
        self.addCleanup(self._allowed.stop)

    def _st(self):
        st = MagicMock()
        st.get_active_root.return_value = "/root/p1"
        st.active_name.return_value = "p1"
        st.chat_sessions = {}
        return st

    def _run_command(self, text, sandbox=False):
        st = self._st()
        self.store.get_or_init.return_value = st
        self.store.get.return_value = st
        root = "/sroot" if sandbox else "/root"
        with patch.object(commands.config, "PROJECTS_ROOT", Path(root)), \
             patch.object(commands.config, "SANDBOX_ROOT", Path("/sroot")):
            asyncio.run(commands.on_command(SimpleNamespace(), _FakeMsg(text), text,
                                             sandbox=sandbox))
        return st


class TestStopCommand(_CmdBase):
    def test_no_run_says_idle(self):
        with patch.object(commands, "get_run", return_value=None):
            self._run_command("/stop")
        self.reply.assert_called_once()
        self.assertEqual(self.reply.call_args.args[1], i18n.t("cmd.stop_idle"))
        self.bg.assert_not_called()

    def test_single_run_stops_immediately(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        process._chat_run_tasks["1"] = [run.task]
        with patch.object(commands, "get_run", return_value=run):
            self._run_command("/stop")
        self.assertEqual(self.reply.call_args.args[1], i18n.t("cmd.stop_confirm"))
        self.bg.assert_called_once()
        self.bg.call_args.args[0].close()

    def test_queue_present_asks_with_buttons(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        process._chat_run_tasks["1"] = [run.task, MagicMock(), MagicMock()]
        with patch.object(commands, "get_run", return_value=run):
            self._run_command("/stop")
        self.assertEqual(self.reply.call_args.args[1], i18n.t("cmd.stop_ask"))
        kb = self.reply.call_args.kwargs.get("reply_markup")
        self.assertIsNotNone(kb)
        self.bg.assert_not_called()

    def test_stop_in_sandbox_context_uses_sandbox_key(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        process._chat_run_tasks["1:sandbox"] = [run.task]
        with patch.object(commands, "get_run",
                          return_value=run) as gmock:
            self._run_command("/stop", sandbox=True)
        gmock.assert_called_once_with("1:sandbox")
        self.bg.call_args.args[0].close()


class TestWatchCommand(_CmdBase):
    def test_no_run_says_idle(self):
        with patch.object(commands, "get_run", return_value=None):
            self._run_command("/watch")
        self.assertEqual(self.reply.call_args.args[1], i18n.t("cmd.watch_idle"))
        self.bg.assert_not_called()

    def test_watch_on_starts_heartbeat(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0,
                       project="p1")
        with patch.object(commands, "get_run", return_value=run):
            self._run_command("/watch")
        self.assertTrue(run.watching)
        self.assertIsNotNone(run.watch_msg)
        self.bg.assert_called_once()
        self.bg.call_args.args[0].close()

    def test_watch_toggle_off_deletes_message(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0,
                       project="p1", watching=True)
        wm = _FakeMsg()
        run.watch_msg = wm
        with patch.object(commands, "get_run", return_value=run):
            self._run_command("/watch")
        self.assertFalse(run.watching)
        wm.delete.assert_awaited_once()
        self.assertEqual(self.reply.call_args.args[1], i18n.t("cmd.watch_off"))


class TestCallbackQuery(_CmdBase):
    def _cq(self, data, user_id=777):
        msg = _FakeMsg()
        return SM(data=data, from_user=SM(id=user_id), message=msg,
                   answer=AsyncMock())

    def test_stale_run_reported(self):
        cq = self._cq("stopcur:1")
        with patch.object(commands, "get_run", return_value=None):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
        cq.answer.assert_awaited_once()
        self.assertTrue(cq.answer.call_args.kwargs.get("show_alert"))
        cq.message.edit_text.assert_awaited_once()
        self.bg.assert_not_called()

    def test_stopcur_launches_current_scope(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        cq = self._cq("stopcur:1")
        with patch.object(commands, "get_run", return_value=run):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
        cq.answer.assert_awaited_once()
        self.bg.assert_called_once()
        # The question message is edited into the confirmation.
        self.assertEqual(cq.message.edit_text.await_count, 1)
        # The background coroutine is mocked, not run — close it to silence
        # the "never awaited" warning.
        self.bg.call_args.args[0].close()

    def test_stopall_scope_reaches_stop_and_report(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        run.pid = 12345
        process._chat_runs["1"] = run
        cq = self._cq("stopall:1")
        with patch.object(commands, "get_run", return_value=run):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
        self.bg.assert_called_once()
        # Execute the background coroutine for real: soft-stop the run, cancel
        # the queue, report nothing (the run's own path reports).
        coro = self.bg.call_args.args[0]
        asyncio.run(coro)
        self.assertTrue(run.stopped)
        self.stop_proc.assert_awaited_once_with(12345, config.STOP_GRACE_SECONDS)

    def test_disallowed_user_ignored(self):
        cq = self._cq("stopcur:1", user_id=999)
        with patch.object(commands, "get_run", return_value=None):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
        cq.answer.assert_not_called()
        self.bg.assert_not_called()


class TestStopAndReport(unittest.TestCase):
    def setUp(self):
        _clear_registries()
        self.addCleanup(_clear_registries)
        self._reply = patch.object(commands, "_reply", AsyncMock())
        self.reply = self._reply.start()
        self.addCleanup(self._reply.stop)
        self._stop_proc = patch.object(commands, "stop_run_process",
                                        AsyncMock(return_value=True))
        self.stop_proc = self._stop_proc.start()
        self.addCleanup(self._stop_proc.stop)

    def test_with_process_soft_stops_and_cancels_queue(self):
        queued = MagicMock()
        queued.done.return_value = False

        async def scenario():
            run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
            run.pid = 12345
            process._chat_runs["1"] = run
            process._chat_run_tasks["1"] = [run.task, queued]
            await commands._stop_and_report("1", "all", None)
            return run

        run = asyncio.run(scenario())
        self.stop_proc.assert_awaited_once_with(12345, config.STOP_GRACE_SECONDS)
        queued.cancel.assert_called_once()
        # The running task itself is NOT cancelled — the process was signalled.
        run.task.cancel.assert_not_called()

    def test_without_process_cancels_and_reports(self):
        async def scenario():
            async def blocker():
                await asyncio.sleep(60)
            task = asyncio.ensure_future(blocker())
            run = ChatRun(task=task, started_at=time.monotonic(), gen=0)
            process._chat_runs["1"] = run
            process._chat_run_tasks["1"] = [task]
            origin = _FakeMsg()
            await commands._stop_and_report("1", "current", origin)
            return task
        task = asyncio.run(scenario())
        self.assertTrue(task.cancelled())
        self.reply.assert_called_once()
        # The report carries the duration — check the locale prefix before the
        # {secs} placeholder (the exact seconds depend on test timing).
        prefix = i18n.t("cmd.stop_done").split("{secs}")[0]
        self.assertTrue(self.reply.call_args.args[1].startswith(prefix))

    def test_stale_run_reports_to_origin(self):
        origin = _FakeMsg()
        asyncio.run(commands._stop_and_report("1", "current", origin))
        self.reply.assert_called_once()
        self.assertEqual(self.reply.call_args.args[1], i18n.t("cmd.stop_stale"))


def _run_two_messages(st, ev, calls, chat_id=99):
    """Run two _run_and_reply calls of one chat in sequence: the first blocks
    on `ev` inside run_agent, the second queues behind the lock. Returns when
    both finish. `calls` collects the resume_session_id each run received."""
    msg = SM(chat=SM(id=chat_id), from_user=SM(id=1),
              reply_to_message=None, text="hi", caption=None)
    client = SM(delete_messages=AsyncMock())

    async def fake_run_agent(prompt, cwd=None, resume_session_id=None,
                             image_paths=None, proc_registry=None,
                             command_args=None, on_spawn=None, on_event=None):
        calls.append(resume_session_id)
        await ev.wait()
        return AgentResult(text="ok", session_id="sess-A")

    async def scenario():
        with patch.object(handlers, "run_agent", fake_run_agent), \
             patch.object(handlers, "_reply",
                          AsyncMock(return_value=SM(chat=SM(id=chat_id), id=7))), \
             patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            ta = handlers._launch_run(client, msg, st, "hi", [],
                                       cwd="/tmp", sandbox=False)
            await asyncio.sleep(0.05)  # the first run holds the lock
            tb = handlers._launch_run(client, msg, st, "hi2", [],
                                       cwd="/tmp", sandbox=False)
            ev.set()
            await asyncio.gather(ta, tb, return_exceptions=True)

    asyncio.run(scenario())


class TestStaleResumeFix(unittest.TestCase):
    def setUp(self):
        _clear_registries()
        self.addCleanup(_clear_registries)

    def test_queued_message_resumes_the_previous_run_session(self):
        # New chat, no stored session: both messages queue behind the first
        # run. The second must continue the session the first one created —
        # reading the store only AFTER the lock, not at queue time.
        st = UserState(user_id=1)
        calls = []
        _run_two_messages(st, asyncio.Event(), calls)
        self.assertEqual(calls, [None, "sess-A"])
        self.assertEqual(st.chat_sessions, {"99": "sess-A"})


class TestRevivalGuard(unittest.TestCase):
    def setUp(self):
        _clear_registries()
        self.addCleanup(_clear_registries)

    def test_session_switch_during_run_blocks_writeback(self):
        # /switch forgets the chat's session while a run is in flight; when
        # the run finishes it must NOT write the old session back.
        st = UserState(user_id=1)
        calls = []
        ev = asyncio.Event()

        msg = SM(chat=SM(id=99), from_user=SM(id=1),
                  reply_to_message=None, text="hi", caption=None)
        client = SM(delete_messages=AsyncMock())

        async def fake_run_agent(prompt, cwd=None, resume_session_id=None,
                                 image_paths=None, proc_registry=None,
                                 command_args=None, on_spawn=None, on_event=None):
            calls.append(resume_session_id)
            await ev.wait()
            return AgentResult(text="ok", session_id="sess-old")

        async def scenario():
            with patch.object(handlers, "run_agent", fake_run_agent), \
                 patch.object(handlers, "_reply",
                              AsyncMock(return_value=SM(chat=SM(id=99), id=7))), \
                 patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
                 patch.object(handlers, "_send_result_attachments", AsyncMock()), \
                 patch.object(handlers, "store"):
                ta = handlers._launch_run(client, msg, st, "hi", [],
                                           cwd="/tmp", sandbox=False)
                await asyncio.sleep(0.05)
                process.bump_run_gen("99")  # /switch happens now
                ev.set()
                await asyncio.gather(ta, return_exceptions=True)

        asyncio.run(scenario())
        self.assertEqual(st.chat_sessions, {})

    def test_no_bump_means_writeback_happens(self):
        # Control: without a bump the same run stores its session.
        st = UserState(user_id=1)
        calls = []
        _run_two_messages(st, asyncio.Event(), calls)
        self.assertEqual(st.chat_sessions, {"99": "sess-A"})


class TestStatusSnapshot(_CmdBase):
    def test_status_shows_the_live_run(self):
        run = ChatRun(task=MagicMock(),
                       started_at=time.monotonic() - 75,
                       gen=0, project="p1",
                       last_event="Bash", session_id="s1")
        with patch.object(commands, "get_run", return_value=run):
            self._run_command("/status")
        text = self.reply.call_args.args[1]
        expected = i18n.t("cmd.status_run", dur="1:15", event="Bash", sid="s1")
        self.assertIn(expected, text)

    def test_status_without_run_has_no_snapshot(self):
        with patch.object(commands, "get_run", return_value=None):
            self._run_command("/status")
        text = self.reply.call_args.args[1]
        # The snapshot line carries the "running" label; without a run there
        # is no such line. Compare against the rendered line with sentinel
        # values — a real snapshot would carry real durations/ids.
        self.assertNotIn(i18n.t("cmd.status_run", dur="1:15", event="x",
                                 sid="y"), text)


class TestLaunchRunTracking(unittest.TestCase):
    def test_task_tracked_and_removed_on_done(self):
        _clear_registries()
        self.addCleanup(_clear_registries)
        msg = SM(chat=SM(id=99), from_user=SM(id=1),
                  reply_to_message=None, text="hi", caption=None)
        fake_task = MagicMock()
        captured = {}

        def fake_start_bg(coro):
            captured["coro"] = coro
            return fake_task

        with patch.object(handlers, "_start_bg", fake_start_bg):
            task = handlers._launch_run(
                SM(delete_messages=AsyncMock()), msg, MagicMock(),
                "hi", [], cwd="/tmp", sandbox=False)
        self.assertEqual(process._chat_run_tasks["99"], [fake_task])
        self.assertIs(task, fake_task)
        captured["coro"].close()
        # The done callback removes the task from the list.
        fake_task.add_done_callback.assert_called_once()
        fake_task.add_done_callback.call_args.args[0](fake_task)
        self.assertEqual(process._chat_run_tasks["99"], [])


if __name__ == "__main__":
    unittest.main()