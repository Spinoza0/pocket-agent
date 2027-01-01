"""Tests for the common attachment handler (_handle_attachment) and routing."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import handlers  # noqa: E402
from pocket_agent import i18n  # noqa: E402
from pocket_agent.backends import AgentResult  # noqa: E402


def _msg(caption=None, photo=None, audio=None, voice=None, video=None,
         video_note=None, document=None, animation=None, sticker=None):
    m = SimpleNamespace(
        caption=caption,
        photo=photo, audio=audio, voice=voice, video=video,
        video_note=video_note, document=document, animation=animation, sticker=sticker,
        from_user=SimpleNamespace(id=1),
        chat=SimpleNamespace(id=99),
    )
    m.download = AsyncMock(return_value="/tmp/dummy")
    m.unlink = lambda *a, **k: None
    return m


def _st():
    st = MagicMock()
    st.get_active_root.return_value = "/tmp/proj"
    return st


def _run_finished(coro):
    """Run a coroutine and drain the background task it may start."""
    return asyncio.run(coro)


class TestRunAndReplyMarkersOnly(unittest.TestCase):
    """A markers-only answer must send the files ALONE — no empty text message."""

    def _run(self, result_text):
        st = MagicMock()
        st.get_active_root.return_value = "/tmp/proj"
        st.chat_sessions = {}
        run_mock = AsyncMock(return_value=AgentResult(text=result_text, session_id="s"))
        split_mock = AsyncMock(return_value=None)
        attach_mock = AsyncMock(return_value=None)
        with patch.object(handlers, "run_agent", run_mock), \
             patch.object(handlers, "_reply",
                          AsyncMock(return_value=SimpleNamespace(
                              chat=SimpleNamespace(id=99), id=7))), \
             patch.object(handlers, "_send_split", split_mock), \
             patch.object(handlers, "_send_result_attachments", attach_mock), \
             patch.object(handlers, "store"):
            msg = SimpleNamespace(
                id=1, chat=SimpleNamespace(id=99),
                from_user=SimpleNamespace(id=1),
                reply_to_message=None, text="hi", caption=None)
            asyncio.run(handlers._run_and_reply(
                SimpleNamespace(delete_messages=AsyncMock()), msg, st, "hi", []))
        return split_mock, attach_mock

    def test_markers_only_sends_files_alone(self):
        split_mock, attach_mock = self._run("[FILE: a.png]")
        split_mock.assert_not_awaited()
        attach_mock.assert_awaited_once()
        self.assertEqual(attach_mock.call_args.args[2], ["a.png"])

    def test_text_with_markers_sends_both(self):
        split_mock, attach_mock = self._run("Done. [FILE: a.png]")
        split_mock.assert_awaited_once()
        self.assertEqual(split_mock.call_args.args[1], "Done.")
        attach_mock.assert_awaited_once()
        self.assertEqual(attach_mock.call_args.args[2], ["a.png"])

    def test_truly_empty_still_reports(self):
        split_mock, attach_mock = self._run("")
        split_mock.assert_awaited_once()
        self.assertIn("empty", split_mock.call_args.args[1].lower())
        attach_mock.assert_awaited_once()
        self.assertEqual(attach_mock.call_args.args[2], [])


class TestHandleAttachment(unittest.TestCase):
    def setUp(self):
        self._author = patch.object(handlers, "_author", return_value=1)
        self._author.start()
        self.addCleanup(self._author.stop)
        self._store = patch.object(handlers, "store")
        self.store = self._store.start()
        self.store.get.return_value = _st()
        self.addCleanup(self._store.stop)
        self._reply = patch.object(handlers, "_reply", AsyncMock(return_value=None))
        self.reply = self._reply.start()
        self.addCleanup(self._reply.stop)
        self._sniff = patch.object(handlers, "_sniff_image_ext", return_value=".png")
        self._sniff.start()
        self.addCleanup(self._sniff.stop)
        self._bg = patch.object(handlers, "_start_bg", lambda coro: coro)
        self._bg.start()
        self.addCleanup(self._bg.stop)
        self._run = patch.object(handlers, "_run_and_reply", AsyncMock(return_value=None))
        self.run_mock = self._run.start()
        self.addCleanup(self._run.stop)
        self._cmd = patch.object(handlers, "on_command", AsyncMock(return_value=None))
        self.cmd = self._cmd.start()
        self.addCleanup(self._cmd.stop)

    def test_no_project_replies_select(self):
        with patch.object(handlers, "store") as st_mock:
            st_mock.get.return_value = None
            asyncio.run(handlers._handle_attachment(None, _msg(), "photo", ".jpg"))
            self.reply.assert_called_once()

    def test_caption_command_routes_to_on_command(self):
        msg = _msg(caption="/status")
        asyncio.run(handlers._handle_attachment(None, msg, "photo", ".jpg"))
        self.cmd.assert_called_once()
        # The command runs immediately — no window, no indicator, no download.
        self.reply.assert_not_called()
        self.run_mock.assert_not_called()

    def test_attachment_joins_buffer_not_a_run(self):
        # The attachment now waits in the fixed window like any other message
        # (owner spec extended 2027-01-01): the download and the run happen
        # at flush time, not here.
        handlers._chat_buffers.clear()
        msg = _msg(caption="describe this")
        asyncio.run(handlers._handle_attachment(
            None, msg, "фото", ".jpg", sniff_ext=True))
        pkg = handlers._chat_buffers.get("99")
        self.assertEqual(len(pkg), 1)
        self.assertEqual(pkg[0][1], "describe this")
        self.assertEqual(pkg[0][5], ("фото", ".jpg", True))
        self.assertIs(pkg[0][2], self.store.get.return_value)
        self.run_mock.assert_not_called()

        # No caption — the block goes with an EMPTY prompt (the agent sees
        # the @file itself); the attachment spec rides along the same way.
        handlers._chat_buffers.clear()
        asyncio.run(handlers._handle_attachment(None, _msg(), "фото", ".jpg"))
        self.assertEqual(handlers._chat_buffers.get("99")[0][1], "")
        self.assertEqual(handlers._chat_buffers.get("99")[0][5],
                         ("фото", ".jpg", False))


class TestFlushAttachment(unittest.TestCase):
    """The buffered-package flush sends the "working" indicator BEFORE the
    downloads and hands it to the run; every pre-launch failure path removes
    the indicator and drops the depth bump."""

    def setUp(self):
        handlers._chat_buffers.clear()
        handlers._chat_run_depth.clear()
        handlers._chat_locks.clear()
        self.client = SimpleNamespace(delete_messages=AsyncMock())
        self.busy_msg = SimpleNamespace(chat=SimpleNamespace(id=99), id=7)
        self.st = MagicMock()
        self.st.get_active_root.return_value = "/tmp/proj"

    def _package(self, text="", sniff_ext=False):
        msg = SimpleNamespace(id=1, chat=SimpleNamespace(id=99))
        return [(msg, text, self.st, "/tmp/proj", False,
                 ("фото", ".jpg", sniff_ext))]

    def _flush(self, package, download=None):
        dl = download if download is not None else AsyncMock(return_value=None)
        handlers._chat_buffers["99"] = package
        with patch.object(handlers, "_send_busy_indicator",
                          AsyncMock(return_value=self.busy_msg)) as busy_mock, \
             patch.object(handlers, "download_media_with_retry", dl), \
             patch.object(handlers, "_sniff_image_ext",
                          MagicMock(return_value=".png")), \
             patch.object(handlers, "_run_and_reply", AsyncMock()) as run_mock, \
             patch.object(handlers, "_start_bg", lambda coro: coro), \
             patch.object(handlers, "_reply", AsyncMock()) as reply_mock:
            asyncio.run(handlers._flush_chat_buffer(self.client, "99", False))
        return busy_mock, run_mock, reply_mock

    def test_indicator_sent_before_download(self):
        order = []

        async def _dl(client, message, path):
            order.append("download")
            return None

        async def _busy(message, text):
            order.append("busy")
            return self.busy_msg

        handlers._chat_buffers["99"] = self._package("x")
        with patch.object(handlers, "_send_busy_indicator", _busy), \
             patch.object(handlers, "download_media_with_retry", _dl), \
             patch.object(handlers, "_sniff_image_ext",
                          MagicMock(return_value=".png")), \
             patch.object(handlers, "_run_and_reply", AsyncMock()), \
             patch.object(handlers, "_start_bg", lambda coro: coro), \
             patch.object(handlers, "_reply", AsyncMock()):
            asyncio.run(handlers._flush_chat_buffer(self.client, "99", False))
        self.assertEqual(order, ["busy", "download"])

    def test_success_hands_the_indicator_to_run(self):
        busy_mock, run_mock, reply_mock = self._flush(self._package("x"))
        run_mock.assert_called_once()
        self.assertIs(run_mock.call_args.kwargs["busy"], self.busy_msg)
        # The run owns the indicator now — the flush must not delete it.
        self.client.delete_messages.assert_not_awaited()
        self.assertEqual(busy_mock.call_count, 1)

    def test_download_failure_reports_and_cleans_up(self):
        _busy, run_mock, reply_mock = self._flush(
            self._package(""), download=AsyncMock(return_value="ERR"))
        run_mock.assert_not_called()
        self.client.delete_messages.assert_awaited_once_with(99, 7)
        self.assertNotIn("99", handlers._chat_run_depth)
        self.assertTrue(any("ERR" in (c.args[1] or "")
                            for c in reply_mock.call_args_list))

    def test_download_exception_cleans_up(self):
        with self.assertRaises(RuntimeError):
            self._flush(self._package("x"),
                        download=AsyncMock(side_effect=RuntimeError("net down")))
        self.client.delete_messages.assert_awaited_once_with(99, 7)
        self.assertNotIn("99", handlers._chat_run_depth)

    def test_sniff_renames_to_real_ext(self):
        # The real content-based sniff must rename the downloaded file, so
        # the agent sees the right type via @path.
        async def _dl(client, message, path):
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")
            return None

        handlers._chat_buffers["99"] = self._package("x", sniff_ext=True)
        with patch.object(handlers, "_send_busy_indicator",
                          AsyncMock(return_value=self.busy_msg)), \
             patch.object(handlers, "download_media_with_retry", _dl), \
             patch.object(handlers, "_run_and_reply", AsyncMock()) as run_mock, \
             patch.object(handlers, "_start_bg", lambda coro: coro), \
             patch.object(handlers, "_reply", AsyncMock()):
            asyncio.run(handlers._flush_chat_buffer(self.client, "99", False))
        # image_paths is the 5th positional arg of _run_and_reply.
        path = Path(run_mock.call_args.args[4][0])
        self.assertEqual(path.suffix, ".png")


class TestBusyIndicatorOrder(unittest.TestCase):
    """The "working" indicator must go out BEFORE collect_reply_context
    downloads the quoted files — a large quoted video used to leave the user
    waiting with no feedback (issue seen 2026-12-31)."""

    def _run(self, collect_error=None):
        order = []
        msg = SimpleNamespace(
            id=1, chat=SimpleNamespace(id=99),
            from_user=SimpleNamespace(id=1),
            reply_to_message=SimpleNamespace(id=5),
            text="hi", caption=None)
        busy_msg = SimpleNamespace(chat=SimpleNamespace(id=99), id=7)

        async def _reply(m, t):
            order.append("busy")
            return busy_msg

        async def _collect(m, project):
            order.append("collect")
            if collect_error is not None:
                raise collect_error
            return SimpleNamespace(text_block="", image_paths=[])

        st = MagicMock()
        st.project_root = "/tmp/proj"
        st.chat_sessions = {}
        client = SimpleNamespace(delete_messages=AsyncMock())
        err = None
        with patch.object(handlers, "_reply", _reply), \
             patch.object(handlers, "collect_reply_context", _collect), \
             patch.object(handlers, "run_agent",
                          AsyncMock(return_value=AgentResult(text="ok", session_id="s"))), \
             patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            try:
                asyncio.run(handlers._run_and_reply(client, msg, st, "hi", []))
            except Exception as e:
                err = e
        return order, client, err

    def test_busy_sent_before_quote_download(self):
        order, client, err = self._run()
        self.assertIsNone(err)
        self.assertEqual(order, ["busy", "collect"])
        # The indicator is cleaned up after the answer.
        client.delete_messages.assert_awaited_once_with(99, 7)

    def test_quote_download_failure_removes_indicator(self):
        order, client, err = self._run(collect_error=RuntimeError("quote down"))
        self.assertIsInstance(err, RuntimeError)
        # The indicator went out first, the quote download failed — and the
        # indicator was still removed.
        self.assertEqual(order, ["busy", "collect"])
        client.delete_messages.assert_awaited_once_with(99, 7)

    def test_pre_sent_indicator_is_not_sent_twice(self):
        # _handle_attachment already sent the indicator — _run_and_reply must
        # reuse it, not send a second one; cleanup still happens.
        msg = SimpleNamespace(
            id=1, chat=SimpleNamespace(id=99),
            from_user=SimpleNamespace(id=1),
            reply_to_message=None, text="hi", caption=None)
        reply_mock = AsyncMock(return_value=SimpleNamespace(
            chat=SimpleNamespace(id=99), id=7))
        busy_msg = SimpleNamespace(chat=SimpleNamespace(id=99), id=7)
        st = MagicMock()
        st.project_root = "/tmp/proj"
        st.chat_sessions = {}
        client = SimpleNamespace(delete_messages=AsyncMock())
        with patch.object(handlers, "_reply", reply_mock), \
             patch.object(handlers, "run_agent",
                          AsyncMock(return_value=AgentResult(text="ok", session_id="s"))), \
             patch.object(handlers, "_send_split", AsyncMock(return_value=None)), \
             patch.object(handlers, "_send_result_attachments", AsyncMock()), \
             patch.object(handlers, "store"):
            asyncio.run(handlers._run_and_reply(
                client, msg, st, "hi", [], busy=busy_msg))
        reply_mock.assert_not_awaited()
        client.delete_messages.assert_awaited_once_with(99, 7)


class TestRouting(unittest.TestCase):
    """Each on_* handler must early-return when its attachment field is absent."""

    def test_on_photo_none_returns(self):
        with patch.object(handlers, "_handle_attachment", AsyncMock()) as h:
            asyncio.run(handlers.on_photo(None, _msg()))
            h.assert_not_called()

    def test_on_audio_none_returns(self):
        with patch.object(handlers, "_handle_attachment", AsyncMock()) as h:
            asyncio.run(handlers.on_audio(None, _msg()))
            h.assert_not_called()

    def test_on_video_none_returns(self):
        with patch.object(handlers, "_handle_attachment", AsyncMock()) as h:
            asyncio.run(handlers.on_video(None, _msg()))
            h.assert_not_called()

    def test_on_video_note_none_returns(self):
        with patch.object(handlers, "_handle_attachment", AsyncMock()) as h:
            asyncio.run(handlers.on_video_note(None, _msg()))
            h.assert_not_called()

    def test_on_document_none_returns(self):
        with patch.object(handlers, "_handle_attachment", AsyncMock()) as h:
            asyncio.run(handlers.on_document(None, _msg()))
            h.assert_not_called()

    def test_on_sticker_none_returns(self):
        with patch.object(handlers, "_handle_attachment", AsyncMock()) as h:
            asyncio.run(handlers.on_sticker(None, _msg()))
            h.assert_not_called()

    def test_on_photo_present_dispatches(self):
        msg = _msg(photo=SimpleNamespace())
        with patch.object(handlers, "_handle_attachment", AsyncMock()) as h:
            asyncio.run(handlers.on_photo(None, msg))
            h.assert_called_once()


if __name__ == "__main__":
    unittest.main()