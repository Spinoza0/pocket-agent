"""Unit tests for backends.py: building the launch command and parsing output
for each agent backend (claude and opencode)."""

import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import config  # noqa: E402
from pocket_agent.backends import (  # noqa: E402
    _opencode_latest_session,
    _system_prompt,
    build_command,
    parse_output,
)


class TestSystemPrompt(unittest.TestCase):
    """The quoted-reply rule is always merged into the system prompt."""

    def test_quote_context_rule_present(self):
        with patch.object(config, "AGENT_SYSTEM_PROMPT", ""), \
             patch.object(config, "AGENT_GENDER", ""):
            sp = _system_prompt()
        self.assertIn("Quoted reply context", sp)

    def test_quote_context_rule_survives_custom_attachment_prompt(self):
        # ATTACHMENT_SYSTEM_PROMPT is overridable; the quote rule is a separate
        # part and must survive the override (owner rule, 2026-12-31).
        with patch.object(config, "AGENT_SYSTEM_PROMPT", ""), \
             patch.object(config, "ATTACHMENT_SYSTEM_PROMPT", "custom only"), \
             patch.object(config, "AGENT_GENDER", ""):
            sp = _system_prompt()
        self.assertIn("Quoted reply context", sp)
        self.assertIn("custom only", sp)

    def test_forwarded_rule_present(self):
        # The forwarded-message rule (original author vs forwarder) is part of
        # the same always-on system prompt part.
        with patch.object(config, "AGENT_SYSTEM_PROMPT", ""), \
             patch.object(config, "AGENT_GENDER", ""):
            sp = _system_prompt()
        self.assertIn("Forwarded messages", sp)
        self.assertIn("original:", sp)

    def test_question_about_context_rule_present(self):
        # A question ABOUT quoted/forwarded content gets an answer first,
        # execution only after explicit confirmation (owner rule, 2026-12-31).
        with patch.object(config, "AGENT_SYSTEM_PROMPT", ""), \
             patch.object(config, "AGENT_GENDER", ""):
            sp = _system_prompt()
        self.assertIn("Questions about context", sp)
        self.assertIn("explicit confirmation", sp)


class TestHumanResult(unittest.TestCase):
    """Parsing Claude's stream-json output into a human-readable result."""

    def setUp(self):
        # Pin the backend: the real config.env on this machine may select
        # opencode, but this class tests the claude parse path.
        self._backend = patch.object(config, "AGENT_BACKEND", "claude")
        self._backend.start()

    def tearDown(self):
        self._backend.stop()

    def test_empty_input(self):
        res = parse_output([])
        self.assertEqual(res.text, "")
        self.assertEqual(res.exit_code, 0)

    def test_collects_assistant_text(self):
        lines = [
            '{"type":"system","subtype":"init","session_id":"s1"}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Hello"}]}}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":" world"}]}}',
            '{"type":"result","result":"Hello world","session_id":"s1","is_error":0}',
        ]
        res = parse_output(lines)
        self.assertEqual(res.text, "Hello\n\n world")
        self.assertEqual(res.session_id, "s1")
        self.assertEqual(res.exit_code, 0)

    def test_tracks_tool_use_names(self):
        lines = [
            '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash"}]}}',
            '{"type":"result","result":"","is_error":0}',
        ]
        res = parse_output(lines)
        self.assertIn("Bash", res.tools)

    def test_users_and_non_text_blocks_ignored(self):
        lines = [
            '{"type":"user","message":{"content":[{"type":"text","text":"not shown"}]}}',
            '{"type":"assistant","message":{"content":[{"type":"thinking","thinking":"x"}]}}',
            '{"type":"result","result":"final","is_error":0}',
        ]
        res = parse_output(lines)
        # "not shown" (user tool_result) and "x" (thinking) are not added.
        self.assertEqual(res.text, "final")

    def test_error_result_sets_exit_code_and_falls_back(self):
        lines = [
            '{"type":"result","is_error":1}',
        ]
        res = parse_output(lines)
        self.assertEqual(res.exit_code, 1)

    def test_non_json_lines_skipped(self):
        res = parse_output(["not json", "also not json", '{"type":"result","result":"ok"', "junk"])
        # The "result":"ok" line is malformed (unclosed) so it is skipped too.
        self.assertEqual(res.text, "")


class TestBuildCommand(unittest.TestCase):
    """Building the argv for Claude."""

    def setUp(self):
        # Pin the backend and its settings: the real config.env on this machine
        # may select opencode or carry its own prompts/args.
        self._patches = [
            patch.object(config, "AGENT_BACKEND", "claude"),
            patch.object(config, "AGENT_COMMAND", "claude"),
            patch.object(config, "AGENT_SYSTEM_PROMPT", ""),
            patch.object(config, "ATTACHMENT_SYSTEM_PROMPT", ""),
            patch.object(config, "LONG_TASK_SYSTEM_PROMPT", ""),
            patch.object(config, "QUOTE_CONTEXT_SYSTEM_PROMPT", ""),
            patch.object(config, "AGENT_GENDER", ""),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def test_basic_command(self):
        cmd = build_command("test prompt", Path("/tmp"), None)
        self.assertEqual(cmd[0], config.AGENT_COMMAND)
        self.assertIn("--print", cmd)
        self.assertIn("test prompt", cmd)
        self.assertIn("--output-format", cmd)
        self.assertIn("stream-json", cmd)
        self.assertIn("--permission-mode", cmd)
        self.assertIn(config.AGENT_PERMISSION_MODE, cmd)

    def test_resume_with_id(self):
        cmd = build_command("prompt", Path("/tmp"), resume_session_id="abc-123")
        idx = cmd.index("--resume")
        self.assertEqual(cmd[idx + 1], "abc-123")

    def test_no_resume_without_id(self):
        cmd = build_command("prompt", Path("/tmp"))
        self.assertNotIn("--resume", cmd)

    def test_command_args_appended_when_configured(self):
        cmd = build_command("prompt", Path("/tmp"), None)
        extra = shlex.split(config.COMMAND_ARGS)
        if extra:
            for arg in extra:
                self.assertIn(arg, cmd)

    def test_system_prompt_added_when_set(self):
        cmd = build_command("prompt", Path("/tmp"), None)
        if (config.AGENT_SYSTEM_PROMPT or config.ATTACHMENT_SYSTEM_PROMPT
                or config.LONG_TASK_SYSTEM_PROMPT or config.AGENT_GENDER):
            # All system prompts are merged into ONE append flag — the CLI keeps
            # only the last --append-system-prompt and drops the earlier ones.
            self.assertEqual(cmd.count("--append-system-prompt"), 1)
            joined = cmd[cmd.index("--append-system-prompt") + 1]
            if config.AGENT_SYSTEM_PROMPT:
                self.assertIn(config.AGENT_SYSTEM_PROMPT, joined)
            if config.ATTACHMENT_SYSTEM_PROMPT:
                self.assertIn(config.ATTACHMENT_SYSTEM_PROMPT, joined)
            if config.LONG_TASK_SYSTEM_PROMPT:
                self.assertIn(config.LONG_TASK_SYSTEM_PROMPT, joined)
        else:
            self.assertNotIn("--append-system-prompt", cmd)

    def test_command_args_override(self):
        # command_args overrides the base set (model switch): passed instead of
        # config.COMMAND_ARGS.
        alt = "--provider openai-compatible --model other"
        cmd = build_command("prompt", Path("/tmp"), None, command_args=alt)
        self.assertIn("--provider", cmd)
        self.assertIn("other", cmd)

    def test_command_args_default_is_base(self):
        # Without an argument — the base config.COMMAND_ARGS are used.
        cmd = build_command("prompt", Path("/tmp"), None)
        for a in shlex.split(config.COMMAND_ARGS):
            self.assertIn(a, cmd)


class TestOpencodeBuildCommand(unittest.TestCase):
    """Building the argv for `opencode run` (AGENT_BACKEND=opencode)."""

    def setUp(self):
        from unittest.mock import patch
        self._patches = [
            patch.object(config, "AGENT_BACKEND", "opencode"),
            patch.object(config, "AGENT_COMMAND", "opencode"),
            patch.object(config, "AGENT_SYSTEM_PROMPT", ""),
            patch.object(config, "ATTACHMENT_SYSTEM_PROMPT", ""),
            patch.object(config, "LONG_TASK_SYSTEM_PROMPT", ""),
            patch.object(config, "QUOTE_CONTEXT_SYSTEM_PROMPT", ""),
            patch.object(config, "AGENT_GENDER", ""),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def test_basic_command(self):
        cmd = build_command("test prompt", Path("/tmp"))
        self.assertEqual(cmd[0], "opencode")
        self.assertIn("run", cmd)
        self.assertIn("--format", cmd)
        self.assertIn("json", cmd)
        self.assertIn("--auto", cmd)
        self.assertIn("test prompt", cmd)

    def test_resume_with_session_id(self):
        cmd = build_command("prompt", Path("/tmp"), resume_session_id="ses_1")
        idx = cmd.index("--session")
        self.assertEqual(cmd[idx + 1], "ses_1")

    def test_no_session_flag_without_id(self):
        cmd = build_command("prompt", Path("/tmp"))
        self.assertNotIn("--session", cmd)

    def test_files_passed_via_file_flag(self):
        # Only images ride --file; audio goes to the prompt note instead
        # (the model takes text and images only — see the attachment rule in
        # backends.py).
        cmd = build_command("look", Path("/tmp"), image_paths=[Path("a.png"), Path("b.mp3")])
        self.assertEqual(cmd.count("--file"), 1)
        idx = cmd.index("--file")
        self.assertEqual(cmd[idx + 1], "a.png")
        self.assertIn("b.mp3", cmd[-1])

    def test_empty_prompt_with_files_has_no_positional(self):
        # An empty message is allowed when files are attached — no extra argv.
        cmd = build_command("", Path("/tmp"), image_paths=[Path("a.png")])
        self.assertIn("--file", cmd)
        self.assertEqual(cmd[-1], "a.png")

    def test_system_prompt_prepended_to_prompt(self):
        # opencode run has no system-prompt flag — the system parts travel as a
        # prefix of the user prompt.
        with patch.object(config, "AGENT_SYSTEM_PROMPT", "SP"):
            cmd = build_command("do it", Path("/tmp"))
        self.assertTrue(cmd[-1].startswith("SP\n\n"))
        self.assertTrue(cmd[-1].endswith("do it"))

    def test_command_args_override(self):
        cmd = build_command("prompt", Path("/tmp"), None,
                            command_args="-m provider/model")
        self.assertIn("-m", cmd)
        self.assertIn("provider/model", cmd)


class TestOpencodeOversizedFiles(unittest.TestCase):
    """`opencode run --file` rejects files larger than 10 MiB outright
    (exit 1, "Cannot attach ... file larger than 10 MiB"), killing the whole
    run. Such files must be excluded from --file and named in the prompt
    text instead (issue seen 2026-12-31: quoted videos >10 MiB)."""

    def setUp(self):
        self._patches = [
            patch.object(config, "AGENT_BACKEND", "opencode"),
            patch.object(config, "AGENT_COMMAND", "opencode"),
            patch.object(config, "AGENT_SYSTEM_PROMPT", ""),
            patch.object(config, "ATTACHMENT_SYSTEM_PROMPT", ""),
            patch.object(config, "LONG_TASK_SYSTEM_PROMPT", ""),
            patch.object(config, "QUOTE_CONTEXT_SYSTEM_PROMPT", ""),
            patch.object(config, "AGENT_GENDER", ""),
        ]
        for p in self._patches:
            p.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _file(self, name: str, size: int) -> Path:
        p = Path(self._tmp.name) / name
        p.touch()
        os.truncate(p, size)  # sparse — st_size is what the build command sees
        return p

    def test_oversized_file_not_passed_via_file_flag(self):
        big = self._file("big.jpg", 11 * 1024 * 1024)
        cmd = build_command("look", Path("/tmp"), image_paths=[big])
        self.assertNotIn("--file", cmd)
        # The file is named in the prompt with its size; no processing recipes
        # (platform-specific — the agent works them out itself).
        text = cmd[-1]
        self.assertIn(str(big), text)
        self.assertIn("11.0 MiB", text)
        self.assertIn("read them yourself", text)
        self.assertNotIn("ffmpeg", text)

    def test_undersized_file_still_passed_via_file_flag(self):
        small = self._file("small.png", 512 * 1024)
        cmd = build_command("look", Path("/tmp"), image_paths=[small])
        self.assertEqual(cmd.count("--file"), 1)
        self.assertEqual(cmd[cmd.index("--file") + 1], str(small))

    def test_exactly_10mib_is_still_passed(self):
        # opencode rejects only files LARGER than 10 MiB — the boundary passes.
        edge = self._file("edge.jpg", 10 * 1024 * 1024)
        cmd = build_command("x", Path("/tmp"), image_paths=[edge])
        self.assertIn("--file", cmd)

    def test_mixed_sizes_only_small_files_get_the_flag(self):
        big = self._file("big.mp4", 25 * 1024 * 1024)
        small = self._file("small.png", 1024)
        cmd = build_command("look", Path("/tmp"), image_paths=[big, small])
        self.assertEqual(cmd.count("--file"), 1)
        self.assertEqual(cmd[cmd.index("--file") + 1], str(small))
        self.assertIn(str(big), cmd[-1])

    def test_oversized_file_with_empty_prompt(self):
        # No caption — the note itself becomes the prompt: the agent still
        # gets the file named, instead of the run dying on --file.
        big = self._file("big.mp4", 11 * 1024 * 1024)
        cmd = build_command("", Path("/tmp"), image_paths=[big])
        self.assertNotIn("--file", cmd)
        self.assertIn(str(big), cmd[-1])
        # A video is excluded by TYPE (not only by size) — the note names it
        # even though it would also fail the size check.
        self.assertIn("NOT passed as files", cmd[-1])

    def test_missing_file_still_passed_via_file_flag(self):
        # stat fails (no such file) — keep the old behavior: pass --file and
        # let opencode complain about the file itself.
        ghost = Path(self._tmp.name) / "ghost.jpg"
        cmd = build_command("x", Path("/tmp"), image_paths=[ghost])
        self.assertEqual(cmd.count("--file"), 1)
        self.assertEqual(cmd[cmd.index("--file") + 1], str(ghost))


class TestOpencodeAttachmentCategories(unittest.TestCase):
    """Only images go as `--file`. The model takes text and images only; for
    every other attachment type opencode either injects an ERROR into the
    agent context (`ERROR: Cannot read <f> (this model does not support X
    input). Inform the user.` — verified 2027-01-01 for video/audio/pdf, the
    model config declares capabilities.input = ["text","image"]) or silently
    drops the file (zip: the agent saw no attachment at all). Those files must
    be excluded from --file and named in the prompt with a processing hint."""

    def setUp(self):
        self._patches = [
            patch.object(config, "AGENT_BACKEND", "opencode"),
            patch.object(config, "AGENT_COMMAND", "opencode"),
            patch.object(config, "AGENT_SYSTEM_PROMPT", ""),
            patch.object(config, "ATTACHMENT_SYSTEM_PROMPT", ""),
            patch.object(config, "LONG_TASK_SYSTEM_PROMPT", ""),
            patch.object(config, "QUOTE_CONTEXT_SYSTEM_PROMPT", ""),
            patch.object(config, "AGENT_GENDER", ""),
        ]
        for p in self._patches:
            p.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _file(self, name: str) -> Path:
        p = Path(self._tmp.name) / name
        p.touch()
        return p

    def test_video_not_passed_as_file(self):
        v = self._file("clip.mp4")
        cmd = build_command("look", Path("/tmp"), image_paths=[v])
        self.assertNotIn("--file", cmd)
        text = cmd[-1]
        self.assertIn(str(v), text)
        self.assertIn("NOT passed as files", text)
        # The processing METHOD is deliberately absent — platform-specific.
        self.assertNotIn("ffmpeg", text)

    def test_every_video_extension_excluded(self):
        for ext in (".mov", ".mkv", ".webm", ".avi", ".3gp", ".m4v"):
            v = self._file(f"v{ext}")
            cmd = build_command("look", Path("/tmp"), image_paths=[v])
            self.assertNotIn("--file", cmd, f"{ext} leaked into --file")
            self.assertIn(str(v), cmd[-1])

    def test_audio_not_passed_as_file(self):
        a = self._file("voice.ogg")
        cmd = build_command("look", Path("/tmp"), image_paths=[a])
        self.assertNotIn("--file", cmd)
        text = cmd[-1]
        self.assertIn(str(a), text)
        self.assertIn("NOT passed as files", text)
        self.assertNotIn("STT", text)  # no platform-specific recipes

    def test_every_audio_extension_noted(self):
        for ext in (".opus", ".mp3", ".wav", ".m4a", ".flac", ".aac"):
            a = self._file(f"a{ext}")
            cmd = build_command("look", Path("/tmp"), image_paths=[a])
            self.assertNotIn("--file", cmd, f"{ext} leaked into --file")
            self.assertIn(str(a), cmd[-1])

    def test_every_image_extension_passed_case_insensitive(self):
        # jpg/jpeg are the SAME format under two extensions (owner rule);
        # matching must be extension- and case-insensitive.
        for name in ("a.jpg", "b.jpeg", "C.PNG", "d.webp", "e.gif", "f.bmp", "g.JPG"):
            p = self._file(name)
            cmd = build_command("look", Path("/tmp"), image_paths=[p])
            self.assertEqual(cmd.count("--file"), 1, f"{name} did not get --file")
            self.assertEqual(cmd[cmd.index("--file") + 1], str(p))

    def test_mixed_categories_split_correctly(self):
        jpg = self._file("i.jpg")
        mp4 = self._file("v.mp4")
        ogg = self._file("a.ogg")
        pdf = self._file("d.pdf")
        cmd = build_command("look", Path("/tmp"), image_paths=[jpg, mp4, ogg, pdf])
        self.assertEqual(cmd.count("--file"), 1)
        self.assertEqual(cmd[cmd.index("--file") + 1], str(jpg))
        text = cmd[-1]
        for f in (mp4, ogg, pdf):
            self.assertIn(str(f), text)

    def test_unknown_extension_goes_to_note(self):
        b = self._file("data.bin")
        cmd = build_command("look", Path("/tmp"), image_paths=[b])
        self.assertNotIn("--file", cmd)
        self.assertIn(str(b), cmd[-1])


class TestClaudeAttachmentNotes(unittest.TestCase):
    """The same rule for claude: only images get @links (the model sees them);
    every other attachment goes as a prompt-text note with a processing hint —
    the model cannot see/hear video or audio either, and @-mentions of those
    made the agent report errors or answer without processing (verified
    2027-01-01)."""

    def setUp(self):
        self._patches = [
            patch.object(config, "AGENT_BACKEND", "claude"),
            patch.object(config, "AGENT_COMMAND", "claude"),
            patch.object(config, "AGENT_SYSTEM_PROMPT", ""),
            patch.object(config, "ATTACHMENT_SYSTEM_PROMPT", ""),
            patch.object(config, "LONG_TASK_SYSTEM_PROMPT", ""),
            patch.object(config, "QUOTE_CONTEXT_SYSTEM_PROMPT", ""),
            patch.object(config, "AGENT_GENDER", ""),
        ]
        for p in self._patches:
            p.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _file(self, name: str) -> Path:
        p = Path(self._tmp.name) / name
        p.touch()
        return p

    def _prompt(self, cmd: list[str]) -> str:
        return cmd[cmd.index("--print") + 1]

    def test_image_goes_as_at_mention(self):
        p = self._file("i.jpg")
        cmd = build_command("look", Path("/tmp"), image_paths=[p])
        self.assertIn(f"@{p}", self._prompt(cmd))

    def test_jpeg_case_insensitive_at_mention(self):
        p = self._file("x.JPEG")
        cmd = build_command("look", Path("/tmp"), image_paths=[p])
        self.assertIn(f"@{p}", self._prompt(cmd))

    def test_video_goes_as_note_not_mention(self):
        v = self._file("v.mp4")
        cmd = build_command("look", Path("/tmp"), image_paths=[v])
        prompt = self._prompt(cmd)
        self.assertNotIn(f"@{v}", prompt)
        self.assertIn(str(v), prompt)
        self.assertIn("NOT passed as files", prompt)

    def test_mixed_only_images_mentioned(self):
        jpg = self._file("i.jpg")
        mp4 = self._file("v.mp4")
        mp3 = self._file("t.mp3")
        cmd = build_command("look", Path("/tmp"), image_paths=[jpg, mp4, mp3])
        prompt = self._prompt(cmd)
        self.assertIn(f"@{jpg}", prompt)
        self.assertNotIn(f"@{mp4}", prompt)
        self.assertNotIn(f"@{mp3}", prompt)
        self.assertIn(str(mp4), prompt)
        self.assertIn(str(mp3), prompt)


class TestOpencodeParse(unittest.TestCase):
    """Parsing the `--format json` event stream."""

    def setUp(self):
        from unittest.mock import patch
        self._p = patch.object(config, "AGENT_BACKEND", "opencode")
        self._p.start()

    def tearDown(self):
        self._p.stop()

    def test_collects_text_and_session_id(self):
        lines = [
            '{"type":"step_start","sessionID":"ses_1","part":{"type":"step-start"}}',
            '{"type":"text","sessionID":"ses_1","part":{"type":"text","text":"Hello"}}',
            '{"type":"step_finish","sessionID":"ses_1","part":{"type":"step-finish","reason":"stop"}}',
        ]
        res = parse_output(lines)
        self.assertEqual(res.text, "Hello")
        self.assertEqual(res.session_id, "ses_1")
        self.assertEqual(res.exit_code, 0)

    def test_tool_parts_tracked(self):
        lines = [
            '{"type":"tool","sessionID":"ses_1","part":{"type":"tool","tool":"bash"}}',
        ]
        res = parse_output(lines)
        self.assertIn("bash", res.tools)

    def test_non_json_skipped(self):
        res = parse_output(["not json", '{"type":"text","sessionID":"s","part":{"type":"text","text":"ok"}}', "junk"])
        self.assertEqual(res.text, "ok")
        self.assertEqual(res.session_id, "s")

    def test_empty_input(self):
        res = parse_output([])
        self.assertEqual(res.text, "")
        self.assertEqual(res.session_id, "")

    def test_error_event_message_becomes_text(self):
        # opencode reports fatal launch errors as a top-level event, NOT
        # inside a "part" — the message must surface as the answer text,
        # otherwise the user only gets "(empty response)".
        lines = [
            '{"type":"error","error":{"type":"unknown","message":"Cannot attach a directory, special file, or file larger than 10 MiB: /tmp/proj/big.mp4"}}',
        ]
        res = parse_output(lines)
        self.assertIn("larger than 10 MiB", res.text)
        self.assertIn("/tmp/proj/big.mp4", res.text)

    def test_error_event_alongside_normal_text(self):
        lines = [
            '{"type":"text","sessionID":"ses_1","part":{"type":"text","text":"Hello"}}',
            '{"type":"error","error":{"type":"unknown","message":"boom"}}',
        ]
        res = parse_output(lines)
        self.assertIn("Hello", res.text)
        self.assertIn("boom", res.text)

    def test_error_event_without_message_yields_empty_text(self):
        lines = ['{"type":"error","error":{"type":"unknown"}}']
        res = parse_output(lines)
        self.assertEqual(res.text, "")


class TestOpencodeLatestSession(unittest.TestCase):
    """_opencode_latest_session reads `session list` output (the /clear fallback)."""

    def setUp(self):
        from unittest.mock import patch
        self._p = patch.object(config, "AGENT_BACKEND", "opencode")
        self._p.start()

    def tearDown(self):
        self._p.stop()

    def _fake_run(self, stdout="[]", returncode=0, side_effect=None):
        from unittest.mock import patch, MagicMock
        proc = MagicMock()
        proc.returncode = returncode
        proc.stdout = stdout
        if side_effect:
            return patch("pocket_agent.backends.subprocess.run", side_effect=side_effect)
        return patch("pocket_agent.backends.subprocess.run", return_value=proc)

    def test_returns_newest_id(self):
        stdout = '[{"id":"ses_new","title":"t"},{"id":"ses_old"}]'
        with self._fake_run(stdout=stdout):
            self.assertEqual(_opencode_latest_session(Path("/tmp")), "ses_new")

    def test_no_sessions_none(self):
        with self._fake_run(stdout="[]"):
            self.assertIsNone(_opencode_latest_session(Path("/tmp")))

    def test_command_failure_none(self):
        with self._fake_run(stdout="", returncode=1):
            self.assertIsNone(_opencode_latest_session(Path("/tmp")))

    def test_spawn_error_none(self):
        with self._fake_run(side_effect=OSError("no opencode")):
            self.assertIsNone(_opencode_latest_session(Path("/tmp")))

    def test_uses_session_list_command(self):
        with self._fake_run(stdout="[]") as mocked:
            with patch.object(config, "AGENT_COMMAND", "opencode"):
                _opencode_latest_session(Path("/tmp"))
        argv = mocked.call_args[0][0]
        self.assertEqual(argv, ["opencode", "session", "list", "--format", "json", "-n", "1"])


class TestHandleClear(unittest.TestCase):
    """/clear: claude resets its own context (None); opencode deletes the session."""

    def test_claude_returns_none(self):
        from pocket_agent.backends import handle_clear
        with patch.object(config, "AGENT_BACKEND", "claude"):
            self.assertIsNone(handle_clear("/clear", Path("/tmp")))

    def test_opencode_clears_and_returns_empty(self):
        from unittest.mock import patch, MagicMock
        from pocket_agent.backends import handle_clear
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = '[{"id":"ses_1"}]'
        with patch.object(config, "AGENT_BACKEND", "opencode"), \
             patch.object(config, "AGENT_COMMAND", "opencode"), \
             patch("pocket_agent.backends.subprocess.run", return_value=proc) as mocked:
            res = handle_clear("/clear", Path("/tmp"))
        self.assertEqual(res.text, "")
        argv = mocked.call_args[0][0]
        self.assertEqual(argv, ["opencode", "session", "delete", "ses_1"])

    def test_opencode_clear_deletes_the_given_chat_session(self):
        from unittest.mock import patch, MagicMock
        from pocket_agent.backends import handle_clear
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = ""
        with patch.object(config, "AGENT_BACKEND", "opencode"), \
             patch.object(config, "AGENT_COMMAND", "opencode"), \
             patch("pocket_agent.backends.subprocess.run", return_value=proc) as mocked:
            res = handle_clear("/clear", Path("/tmp"), resume_session_id="ses_given")
        self.assertEqual(res.text, "")
        argv = mocked.call_args[0][0]
        self.assertEqual(argv, ["opencode", "session", "delete", "ses_given"])

    def test_opencode_other_prompt_returns_none(self):
        from pocket_agent.backends import handle_clear
        with patch.object(config, "AGENT_BACKEND", "opencode"):
            self.assertIsNone(handle_clear("do something", Path("/tmp")))


class TestClearProjectSessions(unittest.TestCase):
    """/clear all: clear_project_sessions deletes ONLY the bot's sessions."""

    @staticmethod
    def _proc(stdout="[]", returncode=0):
        from unittest.mock import MagicMock
        p = MagicMock()
        p.returncode = returncode
        p.stdout = stdout
        return p

    def test_opencode_deletes_only_bot_sessions(self):
        # The project holds 3 sessions; the bot stored 2 of them (+ one stale
        # id that is not in the project). The TUI session must survive.
        from pocket_agent.backends import clear_project_sessions
        stdout = '[{"id":"ses_a"},{"id":"ses_tui"},{"id":"ses_b"}]'
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if "list" in cmd:
                return self._proc(stdout=stdout)
            return self._proc()

        with patch.object(config, "AGENT_BACKEND", "opencode"), \
             patch.object(config, "AGENT_COMMAND", "opencode"), \
             patch("pocket_agent.backends.subprocess.run", side_effect=fake_run):
            deleted, errors = clear_project_sessions(
                Path("/tmp/proj"), {"ses_a", "ses_b", "ses_x"})
        self.assertEqual(deleted, {"ses_a", "ses_b"})
        self.assertEqual(errors, [])
        deletes = [c for c in calls if "delete" in c]
        self.assertEqual(len(deletes), 2)
        joined = " ".join(map(str, deletes))
        self.assertNotIn("ses_tui", joined)
        self.assertNotIn("ses_x", joined)

    def test_opencode_empty_bot_sids_makes_no_calls(self):
        from pocket_agent.backends import clear_project_sessions
        with patch.object(config, "AGENT_BACKEND", "opencode"), \
             patch.object(config, "AGENT_COMMAND", "opencode"), \
             patch("pocket_agent.backends.subprocess.run") as mocked:
            deleted, errors = clear_project_sessions(Path("/tmp/proj"), set())
        self.assertEqual(deleted, set())
        self.assertEqual(errors, [])
        mocked.assert_not_called()

    def test_opencode_delete_failure_is_recorded_not_raised(self):
        from pocket_agent.backends import clear_project_sessions

        def fake_run(cmd, **kw):
            if "list" in cmd:
                return self._proc(stdout='[{"id":"ses_a"}]')
            return self._proc(returncode=1)

        with patch.object(config, "AGENT_BACKEND", "opencode"), \
             patch.object(config, "AGENT_COMMAND", "opencode"), \
             patch("pocket_agent.backends.subprocess.run", side_effect=fake_run):
            deleted, errors = clear_project_sessions(
                Path("/tmp/proj"), {"ses_a"})
        self.assertEqual(deleted, set())
        self.assertTrue(errors)

    def test_claude_deletes_only_the_matching_transcript(self):
        import tempfile
        from pocket_agent.backends import clear_project_sessions, _claude_session_file
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "proj"
            with patch.object(Path, "home", return_value=Path(tmp)), \
                 patch.object(config, "AGENT_BACKEND", "claude"), \
                 patch.object(config, "DELETE_MODE", "permanent"):
                bot_file = _claude_session_file(cwd, "ses_a")
                tui_file = _claude_session_file(cwd, "ses_tui")
                bot_file.parent.mkdir(parents=True, exist_ok=True)
                bot_file.write_text("x")
                tui_file.write_text("x")
                deleted, errors = clear_project_sessions(
                    cwd, {"ses_a", "ses_missing"})
            self.assertEqual(deleted, {"ses_a"})
            self.assertEqual(errors, [])
            self.assertFalse(bot_file.exists())
            self.assertTrue(tui_file.exists())

    def test_unknown_backend_is_a_noop(self):
        from pocket_agent.backends import clear_project_sessions
        with patch.object(config, "AGENT_BACKEND", "codex"), \
             patch("pocket_agent.backends.subprocess.run") as mocked:
            deleted, errors = clear_project_sessions(
                Path("/tmp/proj"), {"ses_a"})
        self.assertEqual(deleted, set())
        self.assertEqual(errors, [])
        mocked.assert_not_called()


if __name__ == "__main__":
    unittest.main()