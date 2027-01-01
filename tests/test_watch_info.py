"""Tests for the informative /watch line (2027-01-01, owner spec):
secret masking, opencode-DB enrichment (live tool status + command, agent
progress text, tool counts), time-ordering (the ordinal bug), run scoping,
fail-safe fallback to the plain format, and locale-key parity ru/en."""

import json
import os
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent

from pocket_agent import commands, config, i18n  # noqa: E402

SESSION = "ses_test_watch_info"

RU = json.loads((PROJECT_ROOT / "pocket_agent/locale/ru.json").read_text())
EN = json.loads((PROJECT_ROOT / "pocket_agent/locale/en.json").read_text())

WATCH_KEYS = [
    "cmd.watch_head", "cmd.watch_now_running", "cmd.watch_last_done",
    "cmd.watch_last_done_status", "cmd.watch_status_running",
    "cmd.watch_status_completed", "cmd.watch_status_error",
    "cmd.watch_progress", "cmd.watch_counts",
]

SECRET_CMD = ("curl -s -m 5 -H 'Authorization: Bearer sk-ant-api03-"
              "abcdefgh1234567890' 'https://api.example.com/v1?secret="
              "0123456789abcdef&x=1'")


def _make_db(tmpdir: str, parts: list) -> str:
    """Minimal session_part table; parts = [(type, data_dict, t_ms, ordinal),
    ...]. Ordinal is explicit: it is the part's position inside its own
    message, and the ordering bug was exactly about it not matching time."""
    path = os.path.join(tmpdir, "opencode.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE session_part (message_id TEXT, session_id TEXT, "
               "ordinal INTEGER, type TEXT, data TEXT, time_created INTEGER)")
    for i, (ptype, data, t_ms, ordinal) in enumerate(parts):
        db.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?)",
                   (f"m{i}", SESSION, ordinal, ptype, json.dumps(data), t_ms))
    db.commit()
    db.close()
    return path


def _running_tool(created_s_ago: float = 270.0) -> dict:
    return {
        "type": "tool", "name": "shell",
        "state": {"status": "running", "input": {"command": SECRET_CMD}},
        "time": {"created": time.time() * 1000 - created_s_ago * 1000},
    }


def _text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def _run(session_id: str = SESSION) -> SimpleNamespace:
    return SimpleNamespace(
        started_at=time.monotonic() - 2300,
        project="pocket-agent",
        last_event="shell",
        session_id=session_id,
    )


class TestMaskSecrets(unittest.TestCase):
    def test_sk_key_masked(self):
        out = commands._mask_secrets("key=sk-ant-api03-abcdefgh1234567890 end")
        self.assertIn("sk-***", out)
        self.assertNotIn("abcdefgh1234567890", out)

    def test_bearer_masked(self):
        out = commands._mask_secrets('-H "Authorization: Bearer abc123XYZ" url')
        self.assertIn("Bearer ***", out)
        self.assertNotIn("abc123XYZ", out)

    def test_secret_param_masked(self):
        out = commands._mask_secrets("https://x/y?secret=0123456789abcdef&a=1")
        self.assertIn("?secret=***", out)
        self.assertNotIn("0123456789abcdef", out)

    def test_secret_param_amp_masked(self):
        out = commands._mask_secrets("https://x/y?a=1&secret=0123456789abcdef")
        self.assertIn("&secret=***", out)
        self.assertNotIn("0123456789abcdef", out)

    def test_clean_text_unchanged(self):
        text = "sleep 300; tail -3 /tmp/opencode/classify2.log"
        self.assertEqual(commands._mask_secrets(text), text)

    def test_short_sk_not_masked(self):
        # fewer than 8 chars after sk- — not a key, leave as is
        text = "grep sk-abc file"
        self.assertEqual(commands._mask_secrets(text), text)


class TestOneLine(unittest.TestCase):
    def test_truncates_with_ellipsis(self):
        out = commands._one_line("a" * 150, 100)
        self.assertEqual(len(out), 101)  # 100 chars + ellipsis
        self.assertTrue(out.endswith("…"))

    def test_collapses_whitespace(self):
        out = commands._one_line("line1\n  line2\tline3", 100)
        self.assertEqual(out, "line1 line2 line3")


class TestWatchExtra(unittest.TestCase):
    def test_missing_db_returns_empty(self):
        with mock.patch.object(config, "OPENCODE_DB",
                               "/nonexistent/no-such-opencode.db"):
            self.assertEqual(commands._watch_extra(SESSION), {})

    def test_empty_session_id_returns_empty(self):
        self.assertEqual(commands._watch_extra(""), {})

    def test_parses_tool_and_text_and_counts(self):
        now = time.time() * 1000
        with TemporaryDirectory() as td:
            db = _make_db(td, [
                ("tool", {"type": "tool", "name": "read",
                          "state": {"status": "error"}}, now - 300_000, 0),
                ("text", _text_part("batches done 255/310"), now - 200_000, 1),
                ("tool", _running_tool(60), now - 60_000, 2),
            ])
            with mock.patch.object(config, "OPENCODE_DB", db):
                extra = commands._watch_extra(SESSION)
            self.assertEqual(extra["tool"]["name"], "shell")
            self.assertEqual(extra["text"], "batches done 255/310")
            self.assertEqual(extra["tool_total"], 2)
            self.assertEqual(extra["tool_errors"], 1)

    def test_stale_high_ordinal_loses_to_newer(self):
        # The 2027-01-01 bug: ordinal is the position inside a message, so an
        # old part with a high ordinal shadowed newer ones forever. Time
        # ordering must win regardless of ordinal.
        now = time.time() * 1000
        with TemporaryDirectory() as td:
            db = _make_db(td, [
                ("text", _text_part("старый клип из прошлой задачи"),
                 now - 120_000, 50),   # high ordinal, older time
                ("tool", _running_tool(60), now - 60_000, 1),
                ("text", _text_part("свежий прогресс текущей задачи"),
                 now - 30_000, 1),
            ])
            with mock.patch.object(config, "OPENCODE_DB", db):
                extra = commands._watch_extra(SESSION)
            self.assertEqual(extra["text"], "свежий прогресс текущей задачи")

    def test_scoped_to_current_run(self):
        # Parts from before the run started belong to an earlier task and
        # must not surface.
        now = time.time() * 1000
        since_ms = now - 2_300_000  # run started 2300 s ago (matches _run)
        with TemporaryDirectory() as td:
            db = _make_db(td, [
                ("text", _text_part("результат прошлой задачи"),
                 now - 2_400_000, 0),   # before the run start
                ("tool", _running_tool(60), now - 60_000, 1),
                ("text", _text_part("прогресс текущего прогона"),
                 now - 30_000, 2),
            ])
            with mock.patch.object(config, "OPENCODE_DB", db):
                extra = commands._watch_extra(SESSION, since_ms=since_ms)
            self.assertEqual(extra["text"], "прогресс текущего прогона")
            self.assertEqual(extra["tool_total"], 1)


class TestWatchLine(unittest.TestCase):
    def _line(self, parts, session_id=SESSION):
        with TemporaryDirectory() as td:
            db = _make_db(td, parts)
            with mock.patch.object(config, "OPENCODE_DB", db), \
                    mock.patch.object(i18n, "_loaded", True), \
                    mock.patch.object(i18n, "_TRANSLATIONS", RU), \
                    mock.patch.object(i18n, "_EN", EN):
                return commands._watch_line(_run(session_id))

    def test_running_tool_shows_masked_command_and_progress(self):
        now = time.time() * 1000
        line = self._line([
            ("tool", _running_tool(270), now - 270_000, 0),
            ("text", _text_part("batches done 255/310, 2560 строк"),
             now - 60_000, 1),
        ])
        self.assertTrue(line.startswith("⏳ Выполняется "))
        self.assertIn("Проект: pocket-agent", line)
        self.assertIn("Сейчас: shell", line)
        # The sk- key is masked once and stays visible behind "Bearer" —
        # the Bearer pattern must not double-mask it away.
        self.assertIn("Bearer sk-***", line)
        self.assertNotIn("sk-ant-api03", line)
        self.assertNotIn("0123456789abcdef", line)
        self.assertIn("?secret=***", line)
        self.assertIn("Прогресс агента: batches done 255/310", line)
        self.assertIn("Тулов: 1, ошибок: 0", line)
        self.assertIn(f"Сессия: {SESSION}", line)

    def test_completed_tool_shows_status(self):
        now = time.time() * 1000
        line = self._line([
            ("tool", {"type": "tool", "name": "edit",
                      "state": {"status": "completed",
                                "input": {"file": "/x/y.py"}}},
             now - 60_000, 0),
        ])
        self.assertIn("Последний тул: edit (завершён)", line)

    def test_error_tool_shows_status(self):
        now = time.time() * 1000
        line = self._line([
            ("tool", {"type": "tool", "name": "shell",
                      "state": {"status": "error"}}, now - 60_000, 0),
        ])
        self.assertIn("Последний тул: shell (ошибка)", line)

    def test_fallback_without_session(self):
        run = _run(session_id="")
        with mock.patch.object(i18n, "_loaded", True), \
                mock.patch.object(i18n, "_TRANSLATIONS", RU), \
                mock.patch.object(i18n, "_EN", EN):
            line = commands._watch_line(run)
        self.assertIn("Выполняется", line)
        self.assertIn("(new)", line)
        self.assertNotIn("Сейчас:", line)

    def test_fallback_on_db_error(self):
        run = _run()
        with mock.patch.object(config, "OPENCODE_DB", "/nope.db"), \
                mock.patch.object(i18n, "_loaded", True), \
                mock.patch.object(i18n, "_TRANSLATIONS", RU), \
                mock.patch.object(i18n, "_EN", EN):
            line = commands._watch_line(run)
        self.assertIn("Последний инструмент: shell", line)
        self.assertNotIn("Сейчас:", line)

    def test_stale_clip_never_surfaces(self):
        # End-to-end reproduction of the reported bug: a run that has just
        # started must NOT show a 3.5-hour-old text part from an earlier task
        # even though that part has the highest ordinal in the session.
        now = time.time() * 1000
        line = self._line([
            ("text", _text_part("Короткий беззвучный клип — тизер-GIF"),
             now - 12_600_000, 99),     # 3.5 h ago, highest ordinal
            ("tool", {"type": "tool", "name": "read",
                      "state": {"status": "completed"}}, now - 90_000, 1),
        ])
        self.assertNotIn("клип", line.lower())
        self.assertIn("Последний тул: read (завершён)", line)


class TestLocaleParity(unittest.TestCase):
    def test_watch_keys_present_in_both_locales(self):
        for key in WATCH_KEYS:
            self.assertIn(key, RU, f"{key} missing from ru.json")
            self.assertIn(key, EN, f"{key} missing from en.json")


if __name__ == "__main__":
    unittest.main()
