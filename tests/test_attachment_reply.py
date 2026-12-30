"""Tests for sending result attachments back and the marker parsing (issue: attachments in replies)."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from pocket_agent.reply import _attachment_kind, _probe_video_note, _send_attachment
from pocket_agent.runner import extract_file_markers
from pocket_agent.handlers import _resolve_attachment_path


class TestExtractFileMarkers(unittest.TestCase):
    def test_no_markers(self):
        self.assertEqual(extract_file_markers("just text"), ([], "just text"))

    def test_single_marker(self):
        paths, text = extract_file_markers("Done.\n[FILE: img.png]")
        self.assertEqual(paths, ["img.png"])
        self.assertEqual(text, "Done.")

    def test_multiple_markers(self):
        paths, text = extract_file_markers(
            "[FILE: a.png]\ntext\n[FILE: .pocket_agent_attach/b.mp4]"
        )
        self.assertEqual(paths, ["a.png", ".pocket_agent_attach/b.mp4"])
        self.assertNotIn("[FILE:", text)
        self.assertIn("text", text)

    def test_marker_with_spaces_and_path(self):
        paths, text = extract_file_markers("result: [FILE: .pocket_agent_attach/out.png]")
        self.assertEqual(paths, [".pocket_agent_attach/out.png"])
        self.assertEqual(text, "result:")

    def test_empty_text(self):
        self.assertEqual(extract_file_markers(""), ([], ""))

    def test_marker_keeps_surrounding_text(self):
        paths, text = extract_file_markers("Here it is [FILE: x.png] thanks")
        self.assertEqual(paths, ["x.png"])
        self.assertIn("Here it is", text)
        self.assertIn("thanks", text)


class TestAttachmentKind(unittest.TestCase):
    def test_image(self):
        self.assertEqual(_attachment_kind("a.png"), "photo")
        self.assertEqual(_attachment_kind("a.JPG"), "photo")

    def test_video(self):
        self.assertEqual(_attachment_kind("a.mp4"), "video")
        self.assertEqual(_attachment_kind("a.mov"), "video")

    def test_audio(self):
        self.assertEqual(_attachment_kind("a.mp3"), "audio")
        self.assertEqual(_attachment_kind("a.m4a"), "audio")

    def test_voice(self):
        self.assertEqual(_attachment_kind("a.ogg"), "voice")
        self.assertEqual(_attachment_kind("a.opus"), "voice")

    def test_document_fallback(self):
        self.assertEqual(_attachment_kind("a.pdf"), "document")
        self.assertEqual(_attachment_kind("a.zip"), "document")
        self.assertEqual(_attachment_kind("a.txt"), "document")
        self.assertEqual(_attachment_kind("no_ext"), "document")


class TestSendAttachment(unittest.TestCase):
    def _message(self):
        msg = mock.Mock()
        msg.chat.id = 123
        return msg

    def _run(self, coro):
        import asyncio
        return asyncio.run(coro)

    def test_photo_method(self):
        client = mock.AsyncMock()
        path = Path("/tmp/a.png")
        self.assertIsNone(self._run(_send_attachment(client, self._message(), path)))
        client.send_photo.assert_awaited_once_with(123, str(path), caption="🤖")

    def test_video_method(self):
        client = mock.AsyncMock()
        path = Path("/tmp/a.mp4")
        self.assertIsNone(self._run(_send_attachment(client, self._message(), path)))
        client.send_video.assert_awaited_once_with(123, str(path), caption="🤖")

    def test_audio_method(self):
        client = mock.AsyncMock()
        path = Path("/tmp/a.mp3")
        self.assertIsNone(self._run(_send_attachment(client, self._message(), path)))
        client.send_audio.assert_awaited_once_with(123, str(path), caption="🤖")

    def test_voice_method(self):
        client = mock.AsyncMock()
        path = Path("/tmp/a.ogg")
        self.assertIsNone(self._run(_send_attachment(client, self._message(), path)))
        client.send_voice.assert_awaited_once_with(123, str(path), caption="🤖")
        client.send_audio.assert_not_awaited()
        client.send_document.assert_not_awaited()

    def test_document_method(self):
        client = mock.AsyncMock()
        path = Path("/tmp/a.pdf")
        self.assertIsNone(self._run(_send_attachment(client, self._message(), path)))
        client.send_document.assert_awaited_once_with(123, str(path), caption="🤖")

    def test_failure_returns_error_string(self):
        # When every retry fails _run_with_retry returns None -> an error string.
        client = mock.AsyncMock()
        path = Path("/tmp/a.png")
        with mock.patch("pocket_agent.reply._run_with_retry", new=mock.AsyncMock(return_value=None)):
            err = self._run(_send_attachment(client, self._message(), path))
        self.assertIsInstance(err, str)
        self.assertTrue(err)

    def test_failure_logs_real_reason(self):
        # The exact Telegram/API reason (currently swallowed into a generic error)
        # must be logged so a rejected file is diagnosable.
        import pocket_agent.reply as rp
        client = mock.AsyncMock()
        client.send_voice = mock.AsyncMock(side_effect=RuntimeError("VOICE_MESSAGE_TOO_BIG"))
        path = Path("/tmp/a.ogg")
        with mock.patch.object(rp.config, "MESSAGE_RETRY_LIMIT", 1):
            with self.assertLogs("pocket_agent", level="WARNING") as cm:
                err = self._run(_send_attachment(client, self._message(), path))
        self.assertIsInstance(err, str)
        self.assertTrue(any("VOICE_MESSAGE_TOO_BIG" in m for m in cm.output))


def _ffprobe_json(width: int, height: int, duration: str) -> str:
    import json
    return json.dumps({
        "streams": [{"width": width, "height": height}],
        "format": {"duration": duration},
    })


class TestVideoNote(unittest.TestCase):
    """Sending a square short mp4 as a Telegram video note (round video)."""

    def _run(self, coro):
        import asyncio
        return asyncio.run(coro)

    def _message(self):
        msg = mock.Mock()
        msg.chat.id = 123
        return msg

    def _probe_with(self, width, height, duration, size=1024):
        with TemporaryDirectory() as d:
            p = Path(d) / "a.mp4"
            p.write_bytes(b"x" * size)
            fake = mock.Mock(stdout=_ffprobe_json(width, height, duration))
            with mock.patch("pocket_agent.reply.subprocess.run", return_value=fake):
                return _probe_video_note(p)

    def test_square_short_is_compatible(self):
        self.assertEqual(self._probe_with(512, 512, "12.0"), (True, 12, 512))

    def test_boundary_60s_ok(self):
        self.assertEqual(self._probe_with(512, 512, "60.0"), (True, 60, 512))

    def test_not_square(self):
        self.assertEqual(self._probe_with(640, 480, "12.0"), (False, 0, 0))

    def test_too_long(self):
        self.assertEqual(self._probe_with(512, 512, "90.0"), (False, 0, 0))

    def test_too_big_skips_ffprobe(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "a.mp4"
            p.write_bytes(b"x" * (11 * 1024 * 1024))
            run = mock.Mock()
            with mock.patch("pocket_agent.reply.subprocess.run", run):
                self.assertEqual(_probe_video_note(p), (False, 0, 0))
            run.assert_not_called()

    def test_no_ffprobe_degrades_to_video(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "a.mp4"
            p.write_bytes(b"x" * 1024)
            with mock.patch("pocket_agent.reply.subprocess.run",
                             side_effect=FileNotFoundError):
                self.assertEqual(_probe_video_note(p), (False, 0, 0))

    def test_missing_file_degrades_to_video(self):
        self.assertEqual(
            _probe_video_note(Path("/tmp/definitely-missing-video-note.mp4")),
            (False, 0, 0))

    def test_square_mp4_sent_as_video_note(self):
        client = mock.AsyncMock()
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(True, 12, 512)):
            err = self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        self.assertIsNone(err)
        client.send_video_note.assert_awaited_once_with(123, "/tmp/a.mp4",
                                                        duration=12, length=512)
        client.send_video.assert_not_awaited()

    def test_non_square_stays_regular_video(self):
        client = mock.AsyncMock()
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(False, 0, 0)):
            self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        client.send_video.assert_awaited_once_with(123, "/tmp/a.mp4", caption="🤖")
        client.send_video_note.assert_not_awaited()

    def test_video_note_failure_falls_back_to_video(self):
        client = mock.AsyncMock()
        client.send_video_note = mock.AsyncMock(side_effect=RuntimeError("FILE_PART_MISSING"))
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(True, 12, 512)):
            with self.assertLogs("pocket_agent", level="WARNING") as cm:
                err = self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        # The fallback video send succeeded — no error string for the user.
        self.assertIsNone(err)
        client.send_video.assert_awaited_once_with(123, "/tmp/a.mp4", caption="🤖")
        self.assertTrue(any("FILE_PART_MISSING" in m for m in cm.output))


class TestResolveAttachmentPath(unittest.TestCase):
    def test_relative_resolves_inside(self):
        with TemporaryDirectory() as d:
            project = Path(d)
            self.assertEqual(
                _resolve_attachment_path(project, "img.png"),
                (project / "img.png").resolve(),
            )

    def test_attach_subfolder(self):
        with TemporaryDirectory() as d:
            project = Path(d)
            self.assertEqual(
                _resolve_attachment_path(project, ".pocket_agent_attach/a.png"),
                (project / ".pocket_agent_attach" / "a.png").resolve(),
            )

    def test_absolute_rejected(self):
        with TemporaryDirectory() as d:
            project = Path(d)
            self.assertIsNone(_resolve_attachment_path(project, "/etc/passwd"))

    def test_parent_escape_rejected(self):
        with TemporaryDirectory() as d:
            project = Path(d)
            self.assertIsNone(_resolve_attachment_path(project, "../outside.txt"))

    def test_empty_rejected(self):
        with TemporaryDirectory() as d:
            self.assertIsNone(_resolve_attachment_path(Path(d), ""))


if __name__ == "__main__":
    unittest.main()