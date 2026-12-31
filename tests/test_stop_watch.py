"""Tests for /stop, /watch, the live /status snapshot, the two queue bugs,
and the 0.27.1 refinements:

- stale resume: a message queued behind a running one must continue the
  session the previous run just created (read AFTER the per-chat lock);
- revival guard: a run in flight must not write back a session that
  /switch, /new or /clear all forgot while it was running (generation
  counter — bumped BEFORE the store prune so deleted sessions are guarded);
- /stop races: a task starting but not yet registered is cancelled, not
  "idle"; a process that already exited leaves the run unmarked so its
  clean answer is delivered; /stop during a model-retry pause breaks the
  loop instead of launching the next attempt.

Also: describe_event (live status parsing of both agents' stream lines),
fmt_dur, proc_alive, the /stop inline-keyboard question, the callback
handler and _stop_and_report (soft stop with a process, cancel without one).
"""

import asyncio
import sys
import tempfile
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

    def _cq(self, data, user_id=777):
        msg = _FakeMsg()
        return SM(data=data, from_user=SM(id=user_id), message=msg,
                   answer=AsyncMock())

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
        with patch.object(commands, "get_run", return_value=run), \
             patch.object(commands, "proc_alive", return_value=True):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
            self.bg.assert_called_once()
            # Execute the background coroutine for real: soft-stop the run,
            # cancel the queue, report nothing (the run's own path reports).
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

        with patch.object(commands, "proc_alive", return_value=True):
            run = asyncio.run(scenario())
        self.assertTrue(run.stop_requested)
        self.assertTrue(run.stopped)
        self.stop_proc.assert_awaited_once_with(12345, config.STOP_GRACE_SECONDS)
        queued.cancel.assert_called_once()
        # The running task itself is NOT cancelled — the process was signalled.
        run.task.cancel.assert_not_called()

    def test_process_already_gone_leaves_run_unmarked(self):
        # /stop landed right after the agent finished: the run must NOT be
        # marked stopped, so its clean answer is delivered normally.
        async def scenario():
            run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
            run.pid = 12345
            process._chat_runs["1"] = run
            await commands._stop_and_report("1", "current", None)
            return run

        with patch.object(commands, "proc_alive", return_value=False):
            run = asyncio.run(scenario())
        self.assertTrue(run.stop_requested)
        self.assertFalse(run.stopped)
        self.stop_proc.assert_not_awaited()
        self.reply.assert_not_called()

    def test_scope_all_still_cancels_queue_when_process_gone(self):
        queued = MagicMock()
        queued.done.return_value = False

        async def scenario():
            run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
            run.pid = 12345
            process._chat_runs["1"] = run
            process._chat_run_tasks["1"] = [run.task, queued]
            await commands._stop_and_report("1", "all", None)
            return run

        with patch.object(commands, "proc_alive", return_value=False):
            run = asyncio.run(scenario())
        self.assertFalse(run.stopped)
        queued.cancel.assert_called_once()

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


class TestProcAlive(unittest.TestCase):
    def test_alive_and_dead(self):
        import os
        self.assertTrue(process.proc_alive(os.getpid()))
        self.assertFalse(process.proc_alive(999999999))


class TestStopStartupRace(_CmdBase):
    """/stop landing in the millisecond window between task start and run
    registration: the starting task must be cancelled, not "nothing running"."""

    def test_pending_task_is_cancelled_not_idle(self):
        fake_task = MagicMock()
        fake_task.done.return_value = False
        process._chat_run_tasks["1"] = [fake_task]
        with patch.object(commands, "get_run", return_value=None):
            self._run_command("/stop")
        fake_task.cancel.assert_called_once()
        text = self.reply.call_args.args[1]
        prefix = i18n.t("cmd.stop_done").split("{secs}")[0]
        self.assertTrue(text.startswith(prefix))

    def test_done_task_does_not_trigger_cancel(self):
        fake_task = MagicMock()
        fake_task.done.return_value = True
        process._chat_run_tasks["1"] = [fake_task]
        with patch.object(commands, "get_run", return_value=None):
            self._run_command("/stop")
        fake_task.cancel.assert_not_called()
        self.assertEqual(self.reply.call_args.args[1], i18n.t("cmd.stop_idle"))


class TestResultPathAfterStop(unittest.TestCase):
    """The /stop outcome decision in _run_and_reply's result path (0.27.1):
    a run whose process already exited cleanly delivers its answer; a run
    that was interrupted reports the stop; /stop during a retry pause breaks
    the loop instead of launching the next attempt."""

    def setUp(self):
        _clear_registries()
        self.addCleanup(_clear_registries)
        self.client = SM(delete_messages=AsyncMock())
        self.msg = SM(chat=SM(id=99), from_user=SM(id=1),
                      reply_to_message=None, text="hi", caption=None)

    def _run(self, result, preset_run, run_agent=None, set_stop=False):
        calls = {"split": [], "report": [], "attach": []}

        async def fake_split(message, text, cwd=None, **kw):
            calls["split"].append(text)

        async def fake_report(message, text, **kw):
            calls["report"].append(text)

        async def fake_attach(client, message, paths, project):
            calls["attach"].append(paths)

        async def default_agent(*args, **kwargs):
            if set_stop:
                # /stop landed right after the agent finished — the flag is
                # raised when the result is already in hand.
                preset_run.stop_requested = True
            return result

        st = UserState(user_id=1)
        with patch.object(handlers, "register_run", return_value=preset_run), \
             patch.object(handlers, "run_agent", run_agent or default_agent), \
             patch.object(handlers, "_reply",
                          AsyncMock(return_value=SM(chat=SM(id=99), id=7))), \
             patch.object(handlers, "_send_split", fake_split), \
             patch.object(handlers, "_send_with_retry", fake_report), \
             patch.object(handlers, "_send_result_attachments", fake_attach), \
             patch.object(handlers, "store"):
            asyncio.run(handlers._run_and_reply(
                self.client, self.msg, st, "hi", [], cwd="/tmp", sandbox=False))
        return calls

    def test_clean_answer_delivered_despite_stop(self):
        # /stop landed right after the agent finished: answer + attachments go
        # out, no stop report.
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        calls = self._run(AgentResult(text="42", session_id="s1", exit_code=0),
                           run, set_stop=True)
        self.assertEqual(calls["split"], ["42"])
        self.assertEqual(calls["report"], [])
        self.assertEqual(len(calls["attach"]), 1)

    def test_interrupted_run_reports_stop(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        run.stopped = True  # the process was alive and got interrupted
        calls = self._run(AgentResult(text="some noise...", exit_code=1),
                           run, set_stop=True)
        self.assertEqual(calls["split"], [])
        self.assertEqual(len(calls["report"]), 1)
        prefix = i18n.t("cmd.stop_done").split("{secs}")[0]
        self.assertTrue(calls["report"][0].startswith(prefix))
        self.assertEqual(calls["attach"], [])

    def test_normal_run_unaffected(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        calls = self._run(AgentResult(text="ok", session_id="s1"), run)
        self.assertEqual(calls["split"], ["ok"])
        self.assertEqual(calls["report"], [])
        self.assertEqual(len(calls["attach"]), 1)

    def test_stop_during_retry_breaks_the_loop(self):
        # Attempt 1 fails as "model unavailable"; /stop is pressed during the
        # backoff pause — attempt 2 must NOT launch, the stop is reported.
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        n = {"calls": 0}

        async def flaky_agent(*args, **kwargs):
            n["calls"] += 1
            run.stop_requested = True
            return AgentResult(text="API Error: 502", exit_code=1)

        with patch.object(config, "RETRY_LIMIT", 3), \
             patch.object(asyncio, "sleep", AsyncMock()):
            calls = self._run(None, run, run_agent=flaky_agent)
        self.assertEqual(n["calls"], 1)
        prefix = i18n.t("cmd.stop_done").split("{secs}")[0]
        self.assertTrue(calls["report"][0].startswith(prefix))


class TestStopAskCallback(_CmdBase):
    """The stop button on the working indicator (`stopask:<chat_key>`):
    same flow as /stop — stop now, or ask on a non-empty queue."""

    def test_stopask_empty_queue_stops_now(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        cq = self._cq("stopask:1")
        with patch.object(commands, "get_run", return_value=run):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
        cq.answer.assert_awaited_once()
        self.assertFalse(cq.answer.call_args.kwargs.get("show_alert", False))
        self.bg.assert_called_once()
        self.bg.call_args.args[0].close()
        # The indicator message is edited into the confirmation.
        self.assertEqual(cq.message.edit_text.await_count, 1)
        self.assertIn(i18n.t("cmd.stop_confirm"),
                      cq.message.edit_text.call_args.args[0])

    def test_stopask_queue_present_asks_on_the_spot(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        process._chat_run_tasks["1"] = [run.task, MagicMock()]  # one queued
        cq = self._cq("stopask:1")
        with patch.object(commands, "get_run", return_value=run):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
        cq.answer.assert_awaited_once()
        self.bg.assert_not_called()
        self.assertIn(i18n.t("cmd.stop_ask"),
                      cq.message.edit_text.call_args.args[0])
        kb = cq.message.edit_text.call_args.kwargs.get("reply_markup")
        self.assertIsNotNone(kb)
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertEqual(data, ["stopcur:1", "stopall:1"])

    def test_stopask_stale_run_reported(self):
        cq = self._cq("stopask:1")
        with patch.object(commands, "get_run", return_value=None):
            asyncio.run(commands.on_callback_query(SimpleNamespace(), cq))
        self.assertTrue(cq.answer.call_args.kwargs.get("show_alert"))
        self.assertEqual(cq.message.edit_text.await_count, 1)
        self.bg.assert_not_called()


class TestIndicatorStopButton(unittest.TestCase):
    """The working indicator message carries the stop button."""

    def setUp(self):
        _clear_registries()
        self.addCleanup(_clear_registries)

    def test_working_indicator_carries_the_stop_button(self):
        run = ChatRun(task=MagicMock(), started_at=time.monotonic(), gen=0)
        reply_mock = AsyncMock(return_value=SM(chat=SM(id=99), id=7))

        async def fake_agent(*a, **k):
            return AgentResult(text="ok", session_id="s1")

        msg = SM(chat=SM(id=99), from_user=SM(id=1),
                  reply_to_message=None, text="hi", caption=None)
        st = UserState(user_id=1)
        with patch.object(handlers, "register_run", return_value=run), \
             patch.object(handlers, "run_agent", fake_agent), \
             patch.object(handlers, "_reply", reply_mock), \
             patch.object(handlers, "_send_split", AsyncMock()), \
             patch.object(handlers, "_send_with_retry", AsyncMock()), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            asyncio.run(handlers._run_and_reply(
                SM(delete_messages=AsyncMock()), msg, st, "hi", [],
                cwd="/tmp", sandbox=False))
        kb = None
        for c in reply_mock.call_args_list:
            if c.kwargs.get("reply_markup") is not None:
                kb = c.kwargs["reply_markup"]
        self.assertIsNotNone(kb)
        self.assertEqual(kb.inline_keyboard[0][0].text, i18n.t("cmd.stop_button"))
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertEqual(data, ["stopask:99"])


class TestClearAllBumpOrder(unittest.TestCase):
    """/clear all must bump every chat's generation BEFORE pruning the store,
    so chats whose session is being deleted are guarded too (0.27.1)."""

    def test_generations_bumped_before_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "p1").mkdir()
            st = MagicMock()
            st.get_active_root.return_value = str(root / "p1")
            st.active_name.return_value = "p1"
            st.chat_sessions = {"1": "ses_a"}
            store_mock = MagicMock()
            store_mock.get_or_init.return_value = st
            store_mock.get.return_value = st
            store_mock.all_chat_session_ids.return_value = {"ses_a"}
            store_mock.list_projects.return_value = [root / "p1"]
            store_mock.all_chat_session_keys.return_value = {"1"}
            gen_before = process.current_run_gen("1")
            gen_at_prune = {}

            def prune(deleted):
                for k in list(st.chat_sessions):
                    gen_at_prune[k] = process.current_run_gen(k)
                st.chat_sessions.clear()
                return 1

            store_mock.prune_chat_sessions.side_effect = prune
            with patch.object(commands, "store", store_mock), \
                 patch.object(commands, "_reply", AsyncMock(return_value=None)), \
                 patch.object(commands.backends, "clear_project_sessions",
                              side_effect=lambda p, sids: ({"ses_a"}, [])), \
                 patch.object(commands, "_delete_all_attachments",
                              return_value=(set(), 0, 0, [], [])), \
                 patch.object(commands.config, "PROJECTS_ROOT", root), \
                 patch.object(commands.config, "SANDBOX_ROOT", root), \
                 patch.object(commands.config, "DELETE_MODE", "permanent"):
                asyncio.run(commands.on_command(
                    SimpleNamespace(), _FakeMsg("/clear all"), "/clear all"))
            self.assertIn("1", gen_at_prune)
            self.assertGreater(gen_at_prune["1"], gen_before)


if __name__ == "__main__":
    unittest.main()