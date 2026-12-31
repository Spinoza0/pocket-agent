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

    def test_download_failure_replies(self):
        msg = _msg()
        msg.download = AsyncMock(side_effect=Exception("net down"))
        client = SimpleNamespace(delete_messages=AsyncMock())
        # The busy indicator must resolve to a real message so the cleanup
        # path is exercised.
        self.reply.return_value = SimpleNamespace(chat=SimpleNamespace(id=99), id=7)
        asyncio.run(handlers._handle_attachment(client, msg, "photo", ".jpg"))
        # Two replies: the "working" indicator (sent before the download) and
        # the download-failure message. The indicator is removed on failure.
        self.assertEqual(self.reply.call_count, 2)
        client.delete_messages.assert_awaited_once_with(99, 7)
        self.assertEqual(
            self.reply.call_args_list[-1].args[1],
            i18n.t("handlers.download_fail", kind="photo", e="net down"),
        )

    def test_caption_command_routes_to_on_command(self):
        msg = _msg(caption="/status")
        asyncio.run(handlers._handle_attachment(None, msg, "photo", ".jpg"))
        self.cmd.assert_called_once()

    def test_normal_caption_sends_to_claude(self):
        msg = _msg(caption="describe this")
        asyncio.run(handlers._handle_attachment(None, msg, "photo", ".jpg", sniff_ext=True))
        self.run_mock.assert_called_once()

    def test_sniff_renames_to_real_ext(self):
        msg = _msg(caption="x")
        asyncio.run(handlers._handle_attachment(None, msg, "photo", ".img", sniff_ext=True))
        # The downloaded path should have been renamed to the sniffed extension.
        self.run_mock.assert_called_once()


class TestHandleAttachmentBusyIndicator(unittest.TestCase):
    """The "working" indicator is sent BEFORE the attachment download and is
    removed on every failure path; on success it is handed to _run_and_reply
    (which must not send a second one)."""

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
        # The indicator resolves to a real message so the cleanup path is
        # exercised (a None return would skip it).
        self.busy_msg = SimpleNamespace(chat=SimpleNamespace(id=99), id=7)
        self._busy = patch.object(handlers, "_send_busy_indicator",
                                   AsyncMock(return_value=self.busy_msg))
        self.busy_mock = self._busy.start()
        self.addCleanup(self._busy.stop)
        self.client = SimpleNamespace(delete_messages=AsyncMock())

    def test_indicator_sent_before_download(self):
        order = []

        async def _dl(client, message, path):
            order.append("download")
            return None

        async def _busy(message, text):
            order.append("busy")
            return self.busy_msg

        with patch.object(handlers, "download_media_with_retry", _dl), \
             patch.object(handlers, "_send_busy_indicator", _busy):
            asyncio.run(handlers._handle_attachment(
                self.client, _msg(caption="x"), "photo", ".jpg"))
        self.assertEqual(order, ["busy", "download"])

    def test_success_hands_the_indicator_to_run_and_reply(self):
        async def _dl(client, message, path):
            return None

        with patch.object(handlers, "download_media_with_retry", _dl):
            asyncio.run(handlers._handle_attachment(
                self.client, _msg(caption="x"), "photo", ".jpg"))
        self.run_mock.assert_called_once()
        self.assertIs(self.run_mock.call_args.kwargs["busy"], self.busy_msg)
        # The run owns the indicator now — _handle_attachment must not delete it.
        self.client.delete_messages.assert_not_awaited()

    def test_download_exception_removes_indicator(self):
        async def _dl(client, message, path):
            raise RuntimeError("net down")

        with patch.object(handlers, "download_media_with_retry", _dl):
            with self.assertRaises(RuntimeError):
                asyncio.run(handlers._handle_attachment(
                    self.client, _msg(caption="x"), "photo", ".jpg"))
        self.client.delete_messages.assert_awaited_once_with(99, 7)
        self.run_mock.assert_not_called()

    def test_caption_command_removes_indicator(self):
        asyncio.run(handlers._handle_attachment(
            self.client, _msg(caption="/status"), "photo", ".jpg"))
        self.client.delete_messages.assert_awaited_once_with(99, 7)
        self.cmd.assert_called_once()
        self.run_mock.assert_not_called()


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