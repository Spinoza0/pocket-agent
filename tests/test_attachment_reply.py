"""Tests for sending result attachments back and the marker parsing (issue: attachments in replies)."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from pocket_agent.reply import (_attachment_kind, _probe_video_note, _send_attachment,
                                 _transcode_video_note, _video_note_side)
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

    def test_marker_in_code_block_ignored(self):
        # Live false positive: the agent quoted a rule containing a marker
        # example inside a fenced block — the bot tried to send a file for it.
        text = "Правило:\n```\n[FILE: a.png]\n```\nГотово."
        paths, clean = extract_file_markers(text)
        self.assertEqual(paths, [])
        self.assertIn("[FILE: a.png]", clean)

    def test_real_marker_outside_code_block_still_captured(self):
        text = "```\n[FILE: fake.png]\n```\nВот файл:\n[FILE: real.png]"
        paths, clean = extract_file_markers(text)
        self.assertEqual(paths, ["real.png"])
        self.assertIn("[FILE: fake.png]", clean)
        self.assertNotIn("[FILE: real.png]", clean)

    def test_placeholder_paths_not_treated_as_files(self):
        text = "маркер [FILE: ...] и [FILE: <path>] — примеры"
        paths, clean = extract_file_markers(text)
        self.assertEqual(paths, [])
        self.assertEqual(clean, text)

    def test_placeholder_and_real_marker_on_one_line(self):
        text = "(маркер [FILE: ...]), а сам файл [FILE: out.png]"
        paths, clean = extract_file_markers(text)
        self.assertEqual(paths, ["out.png"])
        self.assertIn("[FILE: ...]", clean)
        self.assertNotIn("[FILE: out.png]", clean)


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
        # must be logged so a rejected file is diagnosable. All three sends
        # (voice/audio/document) fail here, so no file reaches Telegram.
        import pocket_agent.reply as rp
        client = mock.AsyncMock()
        client.send_voice = mock.AsyncMock(side_effect=RuntimeError("VOICE_MESSAGE_TOO_BIG"))
        client.send_audio = mock.AsyncMock(side_effect=RuntimeError("VOICE_MESSAGE_TOO_BIG"))
        client.send_document = mock.AsyncMock(side_effect=RuntimeError("VOICE_MESSAGE_TOO_BIG"))
        path = Path("/tmp/a.ogg")
        with mock.patch.object(rp.config, "MESSAGE_RETRY_LIMIT", 1):
            with self.assertLogs("pocket_agent", level="WARNING") as cm:
                err = self._run(_send_attachment(client, self._message(), path))
        self.assertIsInstance(err, str)
        self.assertTrue(any("VOICE_MESSAGE_TOO_BIG" in m for m in cm.output))

    def test_voice_forbidden_falls_back_to_audio(self):
        # Owner's privacy settings can forbid voice messages (400
        # VOICE_MESSAGES_FORBIDDEN — seen 2027-01-02: the notify-DM voice AND
        # document sends were both refused, but the SAME .ogg passed as audio
        # — voice privacy gates the voice message type only). Fallback chain:
        # audio first, document only if that fails too.
        client = mock.AsyncMock()
        client.send_voice = mock.AsyncMock(
            side_effect=RuntimeError("VOICE_MESSAGES_FORBIDDEN"))
        path = Path("/tmp/a.ogg")
        self.assertIsNone(self._run(_send_attachment(client, self._message(), path)))
        client.send_voice.assert_awaited_once()
        client.send_audio.assert_awaited_once_with(
            123, str(path), caption="🤖")
        client.send_document.assert_not_awaited()

    def test_voice_and_audio_fail_falls_back_to_document(self):
        # Last resort: when both voice and audio sends fail, the file still
        # goes out as a plain document — never lost.
        client = mock.AsyncMock()
        client.send_voice = mock.AsyncMock(side_effect=RuntimeError("boom"))
        client.send_audio = mock.AsyncMock(side_effect=RuntimeError("boom"))
        path = Path("/tmp/a.ogg")
        self.assertIsNone(self._run(_send_attachment(client, self._message(), path)))
        client.send_document.assert_awaited_once_with(
            123, str(path), caption="🤖")


def _ffprobe_json(width: int, height: int, duration: str,
                   pix_fmt: str = "yuv420p") -> str:
    import json
    return json.dumps({
        "streams": [{"width": width, "height": height, "pix_fmt": pix_fmt}],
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

    def _probe_with(self, width, height, duration, size=1024, pix_fmt="yuv420p"):
        with TemporaryDirectory() as d:
            p = Path(d) / "a.mp4"
            p.write_bytes(b"x" * size)
            fake = mock.Mock(stdout=_ffprobe_json(width, height, duration, pix_fmt))
            with mock.patch("pocket_agent.reply.subprocess.run", return_value=fake):
                return _probe_video_note(p)

    def test_square_short_is_compatible(self):
        self.assertEqual(self._probe_with(512, 512, "12.0"),
                         (True, 12, 512, "yuv420p"))

    def test_boundary_60s_ok(self):
        self.assertEqual(self._probe_with(512, 512, "60.0"),
                         (True, 60, 512, "yuv420p"))

    def test_not_square(self):
        self.assertEqual(self._probe_with(640, 480, "12.0"), (False, 0, 0, ""))

    def test_too_long(self):
        self.assertEqual(self._probe_with(512, 512, "90.0"), (False, 0, 0, ""))

    def test_pix_fmt_returned(self):
        self.assertEqual(
            self._probe_with(720, 720, "14.0", pix_fmt="yuv444p"),
            (True, 14, 720, "yuv444p"))

    def test_too_big_skips_ffprobe(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "a.mp4"
            p.write_bytes(b"x" * (11 * 1024 * 1024))
            run = mock.Mock()
            with mock.patch("pocket_agent.reply.subprocess.run", run):
                self.assertEqual(_probe_video_note(p), (False, 0, 0, ""))
            run.assert_not_called()

    def test_no_ffprobe_degrades_to_video(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "a.mp4"
            p.write_bytes(b"x" * 1024)
            with mock.patch("pocket_agent.reply.subprocess.run",
                             side_effect=FileNotFoundError):
                self.assertEqual(_probe_video_note(p), (False, 0, 0, ""))

    def test_missing_file_degrades_to_video(self):
        self.assertEqual(
            _probe_video_note(Path("/tmp/definitely-missing-video-note.mp4")),
            (False, 0, 0, ""))

    def test_square_mp4_sent_as_video_note(self):
        client = mock.AsyncMock()
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(True, 12, 512, "yuv420p")):
            err = self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        self.assertIsNone(err)
        client.send_video_note.assert_awaited_once_with(123, "/tmp/a.mp4",
                                                        duration=12, length=512)
        client.send_video.assert_not_awaited()

    def test_non_square_stays_regular_video(self):
        client = mock.AsyncMock()
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(False, 0, 0, "")):
            self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        client.send_video.assert_awaited_once_with(123, "/tmp/a.mp4", caption="🤖")
        client.send_video_note.assert_not_awaited()

    def test_video_note_failure_falls_back_to_video(self):
        client = mock.AsyncMock()
        client.send_video_note = mock.AsyncMock(side_effect=RuntimeError("FILE_PART_MISSING"))
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(True, 12, 512, "yuv420p")):
            with self.assertLogs("pocket_agent", level="WARNING") as cm:
                err = self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        # The fallback video send succeeded — no error string for the user.
        self.assertIsNone(err)
        client.send_video.assert_awaited_once_with(123, "/tmp/a.mp4", caption="🤖")
        self.assertTrue(any("FILE_PART_MISSING" in m for m in cm.output))

    def test_oversized_square_transcoded_to_640(self):
        # 720×720 passes the old probe but Telegram stores it as "unsupported" —
        # the send must re-encode down to 640 px and send the temp file.
        client = mock.AsyncMock()
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(True, 14, 720, "yuv420p")), \
             mock.patch("pocket_agent.reply._transcode_video_note",
                         return_value="/tmp/a_vn640.mp4") as tr:
            err = self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        self.assertIsNone(err)
        tr.assert_called_once_with(Path("/tmp/a.mp4"), 720)
        client.send_video_note.assert_awaited_once_with(123, "/tmp/a_vn640.mp4",
                                                        duration=14, length=640)
        client.send_video.assert_not_awaited()

    def test_transcode_failure_keeps_regular_video(self):
        client = mock.AsyncMock()
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(True, 14, 720, "yuv420p")), \
             mock.patch("pocket_agent.reply._transcode_video_note",
                         return_value=None):
            err = self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        self.assertIsNone(err)
        client.send_video.assert_awaited_once_with(123, "/tmp/a.mp4", caption="🤖")
        client.send_video_note.assert_not_awaited()

    def test_non_yuv420p_transcoded(self):
        client = mock.AsyncMock()
        with mock.patch("pocket_agent.reply._probe_video_note",
                         return_value=(True, 14, 512, "yuv444p")), \
             mock.patch("pocket_agent.reply._transcode_video_note",
                         return_value="/tmp/a_vn512.mp4") as tr:
            err = self._run(_send_attachment(client, self._message(), Path("/tmp/a.mp4")))
        self.assertIsNone(err)
        tr.assert_called_once_with(Path("/tmp/a.mp4"), 512)
        client.send_video_note.assert_awaited_once_with(123, "/tmp/a_vn512.mp4",
                                                        duration=14, length=512)

    def test_transcode_temp_file_removed_after_send(self):
        client = mock.AsyncMock()
        with TemporaryDirectory() as d:
            src = Path(d) / "a.mp4"
            src.write_bytes(b"x" * 1024)
            tmp = Path(d) / "a_vn640.mp4"
            tmp.write_bytes(b"y" * 2048)
            with mock.patch("pocket_agent.reply._probe_video_note",
                             return_value=(True, 14, 720, "yuv420p")), \
                 mock.patch("pocket_agent.reply._transcode_video_note",
                             return_value=str(tmp)):
                err = self._run(_send_attachment(client, self._message(), src))
            self.assertIsNone(err)
            self.assertFalse(tmp.exists())

    def test_transcode_command_scales_and_forces_yuv420p(self):
        with TemporaryDirectory() as d:
            src = Path(d) / "a.mp4"
            src.write_bytes(b"x" * 1024)
            dst = Path(d) / "a_vn640.mp4"
            dst.write_bytes(b"y" * 1024)
            run = mock.Mock()
            with mock.patch("pocket_agent.reply.subprocess.run", run):
                out = _transcode_video_note(src, 720)
        self.assertEqual(out, str(dst))
        cmd = run.call_args[0][0]
        self.assertIn("scale=640:640", cmd)
        self.assertIn("yuv420p", cmd)
        self.assertEqual(cmd[-1], str(dst))

    def test_video_note_side_capped_and_even(self):
        self.assertEqual(_video_note_side(1920), 640)
        self.assertEqual(_video_note_side(721), 640)
        self.assertEqual(_video_note_side(511), 510)
        self.assertEqual(_video_note_side(480), 480)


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