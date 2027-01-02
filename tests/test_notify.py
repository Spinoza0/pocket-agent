"""Tests for the DM notifications (notify.py) and the _send_split return.

Pure logic: body assembly, recipient resolution, chunking, error handling,
file delivery to the requester. The full handler wiring (fire-once in the
finally block) is integration-level — manual.
"""

import asyncio
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pocket_agent import notify
from pocket_agent.reply import _MSG_LIMIT

REQUESTER_ID = 555


def _message(chat_id=-1001234567890, title="Test chat",
             from_user_id=REQUESTER_ID):
    chat = SimpleNamespace(id=chat_id, title=title)
    from_user = SimpleNamespace(id=from_user_id) if from_user_id else None
    return SimpleNamespace(chat=chat, from_user=from_user)


def _sent(msg_id=42):
    return SimpleNamespace(id=msg_id)


class TestBuildBody(unittest.TestCase):
    def test_header_and_text(self):
        body = notify.build_body(_message(), "Ответ агента")
        self.assertIn("🔔", body)
        self.assertIn("Test chat", body)
        self.assertIn("Ответ агента", body)

    def test_link_only_for_supergroup(self):
        body = notify.build_body(_message(chat_id=-1001234567890), "x", sent=_sent(77))
        self.assertIn("https://t.me/c/1234567890/77", body)
        # A regular group (no -100 prefix) gets no link — t.me/c needs -100 ids.
        body2 = notify.build_body(_message(chat_id=-1234567890), "x", sent=_sent(77))
        self.assertNotIn("t.me/c", body2)

    def test_no_link_without_sent_message(self):
        body = notify.build_body(_message(), "x", sent=None)
        self.assertNotIn("t.me/c", body)

    def test_attachments_listed_by_name(self):
        body = notify.build_body(_message(), "Готово.", ["sub/report.pdf", "a.mp4"])
        self.assertIn("report.pdf, a.mp4", body)

    def test_empty_text_skipped(self):
        # A whitespace-only answer must not produce an empty paragraph —
        # the body is exactly header + attachments.
        body = notify.build_body(_message(), "   ", ["x.png"])
        parts = body.split("\n\n")
        self.assertEqual(len(parts), 2)
        self.assertIn("🔔", parts[0])
        self.assertIn("📎", parts[1])

    def test_chat_label_fallback_to_id(self):
        m = SimpleNamespace(chat=SimpleNamespace(id=999, title=None, first_name=None),
                             from_user=SimpleNamespace(id=1))
        body = notify.build_body(m, "x")
        self.assertIn("999", body)


class TestNotifyRun(unittest.TestCase):
    def setUp(self):
        self.client = mock.AsyncMock()
        notify.set_client(self.client)
        notify._PEER_WARNED_USERS.clear()
        self.addCleanup(notify.set_client, None)

    def test_sends_to_the_requester(self):
        asyncio.run(notify.notify_run(_message(), "Привет", [], _sent(5)))
        self.client.send_message.assert_awaited_once()
        args = self.client.send_message.await_args.args
        self.assertEqual(args[0], REQUESTER_ID)
        self.assertIn("Привет", args[1])
        self.assertIn("https://t.me/c/1234567890/5", args[1])

    def test_each_message_notifies_its_own_author(self):
        asyncio.run(notify.notify_run(_message(from_user_id=111), "a"))
        asyncio.run(notify.notify_run(_message(from_user_id=222), "b"))
        ids = [c.args[0] for c in self.client.send_message.await_args_list]
        self.assertEqual(ids, [111, 222])

    def test_no_author_no_send(self):
        # A message without a visible author (e.g. a channel post) — no one to
        # notify; must not raise.
        asyncio.run(notify.notify_run(_message(from_user_id=None), "x"))
        self.client.send_message.assert_not_awaited()

    def test_long_text_split_into_chunks(self):
        long_text = "слово " * 1500  # ~9000 chars > the 4000-char limit
        asyncio.run(notify.notify_run(_message(), long_text, [], _sent(5)))
        chunks = [c.args[1] for c in self.client.send_message.await_args_list]
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), _MSG_LIMIT)

    def test_no_client_no_send(self):
        # No notification client started (NOTIFY_BOT_TOKEN empty) — silent skip.
        notify.set_client(None)
        asyncio.run(notify.notify_run(_message(), "x"))
        self.client.send_message.assert_not_awaited()

    def test_peer_invalid_warned_once_per_user(self):
        self.client.send_message.side_effect = RuntimeError(
            "[400 PEER_ID_INVALID] - The peer ID is invalid.")
        err = io.StringIO()
        with redirect_stderr(err):
            # Same user twice — one hint only.
            asyncio.run(notify.notify_run(_message(from_user_id=111), "x"))
            asyncio.run(notify.notify_run(_message(from_user_id=111), "y"))
            self.assertEqual(err.getvalue().count("/start"), 1)
            # A different user without /start — their own hint.
            asyncio.run(notify.notify_run(_message(from_user_id=222), "x"))
            self.assertEqual(err.getvalue().count("/start"), 2)

    def test_generic_error_swallowed_and_logged(self):
        self.client.send_message.side_effect = RuntimeError("500 INTERDC_X_CALL_ERROR")
        with self.assertLogs("pocket_agent", level="WARNING") as cm:
            asyncio.run(notify.notify_run(_message(), "x"))  # must not raise
        self.assertTrue(any("INTERDC_X_CALL_ERROR" in m for m in cm.output))

    def test_hang_bounded_by_timeout(self):
        async def slow(*a, **kw):
            await asyncio.sleep(30)
        self.client.send_message.side_effect = slow
        with mock.patch.object(notify, "_NOTIFY_TIMEOUT", 0.2), \
             self.assertLogs("pocket_agent", level="WARNING"):
            asyncio.run(notify.notify_run(_message(), "x"))  # must not raise

    def test_files_delivered_to_the_requester(self):
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-png")
            tmp = f.name
        self.addCleanup(os.unlink, tmp)
        with mock.patch.object(notify, "_send_attachment",
                               mock.AsyncMock()) as sa:
            asyncio.run(notify.notify_run(_message(), "Готово.", [tmp]))
        sa.assert_awaited_once()
        args, kwargs = sa.await_args.args, sa.await_args.kwargs
        self.assertEqual(args[2], tmp)            # the file itself
        self.assertEqual(kwargs.get("chat_id"), REQUESTER_ID)  # into the DM

    def test_missing_file_skipped(self):
        # A marker path that resolves to nothing must not be sent — and must
        # not break the notification either.
        with mock.patch.object(notify, "_send_attachment",
                               mock.AsyncMock()) as sa:
            asyncio.run(notify.notify_run(
                _message(), "Готово.", ["/nonexistent/no_such_file.png"]))
        sa.assert_not_awaited()

    def test_file_send_failure_does_not_break_run(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF fake")
            tmp = f.name
        self.addCleanup(os.unlink, tmp)
        with mock.patch.object(notify, "_send_attachment",
                               side_effect=RuntimeError("upload exploded")), \
             self.assertLogs("pocket_agent", level="WARNING"):
            asyncio.run(notify.notify_run(_message(), "Готово.", [tmp]))
            # The text notification still went out despite the file failure.
        self.client.send_message.assert_awaited()

    def test_peer_invalid_skips_files(self):
        # If the DM is unreachable (no /start), the uploads would fail too —
        # skip them instead of burning N retries per file.
        self.client.send_message.side_effect = RuntimeError(
            "[400 PEER_ID_INVALID] - The peer ID is invalid.")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"x")
            tmp = f.name
        self.addCleanup(os.unlink, tmp)
        with mock.patch.object(notify, "_send_attachment",
                               mock.AsyncMock()) as sa, redirect_stderr(io.StringIO()):
            asyncio.run(notify.notify_run(_message(), "x", [tmp]))
        sa.assert_not_awaited()


class TestExistingAttachmentPaths(unittest.TestCase):
    """handlers._existing_attachment_paths — resolve + filter for the DM send."""

    def test_keeps_existing_drops_missing_and_escapes(self):
        from pocket_agent.handlers import _existing_attachment_paths
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d) / "project"
            proj.mkdir()
            (proj / "ok.png").write_bytes(b"x")
            got = _existing_attachment_paths(proj, [
                "ok.png",                    # exists → kept
                "gone.png",                 # missing → dropped
                "../outside.txt",           # escapes the dir → dropped
            ])
        self.assertEqual(got, [str(proj / "ok.png")])


class TestSendSplitReturn(unittest.TestCase):
    """_send_split must return the first sent message (the notification link target)."""

    def test_returns_first_sent(self):
        import pocket_agent.reply as rp
        # >2 chunks: join long lines so the split yields several messages.
        text = "\n".join(["строка текста"] * 600)
        sent1, sent2, sent3 = (SimpleNamespace(id=1),
                               SimpleNamespace(id=2), SimpleNamespace(id=3))
        with mock.patch.object(rp, "_send_with_retry",
                               side_effect=[sent1, sent2, sent3]) as wr:
            first = asyncio.run(rp._send_split(_message(), text))
        self.assertEqual(first, sent1)
        self.assertGreater(wr.call_count, 1)

    def test_returns_none_when_all_fail(self):
        import pocket_agent.reply as rp
        with mock.patch.object(rp, "_send_with_retry", return_value=None):
            first = asyncio.run(rp._send_split(_message(), "текст"))
        self.assertIsNone(first)


if __name__ == "__main__":
    unittest.main()