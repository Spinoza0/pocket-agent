"""Tests for the setup script (issue #4): pure functions without interactive input."""

import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pocket_agent.setup import (BOT_LANG_CHOICES, DEFAULT_CHOICES, GROUPS,
                                SECRET_KEYS, _ask, _render_lines,
                                _render_secrets_lines, _reserved_collision,
                                _sanitize, _strip_inline_comment)


class TestSecretsSplit(unittest.TestCase):
    """Secret keys are rendered into secrets.env, not into config.env."""

    def test_render_lines_skips_secrets(self):
        text = "\n".join(_render_lines({}))
        for key in SECRET_KEYS:
            self.assertNotIn(f"\n{key}=", text)

    def test_render_secrets_lines_has_all_secrets(self):
        values = {"API_ID": "1", "API_HASH": "h", "PHONE": "+1", "PROXY": ""}
        text = "\n".join(_render_secrets_lines(values))
        self.assertIn("API_ID=1", text)
        self.assertIn("API_HASH=h", text)
        self.assertIn("PHONE=+1", text)
        self.assertIn("PROXY=", text)

    def test_load_existing_secrets_override(self):
        from pocket_agent import setup
        d = Path(tempfile.mkdtemp())
        cfg = d / "config.env"
        sec = d / "secrets.env"
        cfg.write_text("API_ID=1\nALLOWED_USERS=5\n", encoding="utf-8")
        sec.write_text("API_ID=9\n", encoding="utf-8")
        with mock.patch.object(setup, "_CFG_PATH", cfg), \
             mock.patch.object(setup, "_SECRETS_PATH", sec):
            vals = setup._load_existing()
        self.assertEqual(vals["API_ID"], "9")
        self.assertEqual(vals["ALLOWED_USERS"], "5")

    def test_write_secrets_mode_600(self):
        from pocket_agent import setup
        d = Path(tempfile.mkdtemp())
        p = d / "secrets.env"
        with mock.patch("builtins.print"):
            setup._write(p, {"API_ID": "1"},
                         renderer=setup._render_secrets_lines, mode=0o600)
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)


class TestGroupRequired(unittest.TestCase):
    """Mandatory parameters are marked required=True."""

    def test_projects_root_required(self):
        required_keys = {k for g in GROUPS for k, req, _d, _h in g[1] if req}
        self.assertIn("PROJECTS_ROOT", required_keys)

    def test_required_keys_present(self):
        for key in ("API_ID", "API_HASH", "PHONE", "ALLOWED_USERS", "PROJECTS_ROOT"):
            self.assertIn(key, {k for g in GROUPS for k, _r, _d, _h in g[1]})


class TestBotLangChoice(unittest.TestCase):
    """BOT_LANG is asked in GROUPS so the language can be chosen at setup."""

    def test_bot_lang_in_groups(self):
        group_keys = {k for g in GROUPS for k, _r, _d, _h in g[1]}
        self.assertIn("BOT_LANG", group_keys)

    def test_ask_validates_choices(self):
        with mock.patch("builtins.input", side_effect=["zz", "ru"]):
            self.assertEqual(_ask("BOT_LANG", "desc", "", "en", True, choices=["en", "ru"]), "ru")

    def test_ask_keeps_current_on_enter(self):
        with mock.patch("builtins.input", return_value=""):
            self.assertEqual(_ask("BOT_LANG", "desc", "en", "en", True, choices=["en", "ru"]), "en")

    def test_choices_match_available(self):
        self.assertIn("en", BOT_LANG_CHOICES)


class TestBehaviorFlags(unittest.TestCase):
    """The "hidden" runtime flags are now asked at setup (KEEP_AWAKE etc.)."""

    def test_flags_in_groups(self):
        group_keys = {k for g in GROUPS for k, _r, _d, _h in g[1]}
        for key in ("KEEP_AWAKE", "AUTO_DELETE_ATTACH", "DELETE_MODE", "AGENT_PERMISSION_MODE"):
            self.assertIn(key, group_keys)

    def test_every_choice_setting_has_choices(self):
        for key, choices in DEFAULT_CHOICES.items():
            self.assertGreater(len(choices), 0)

    def test_bool_choice_validates(self):
        # invalid bool value is rejected, then "true" accepted
        with mock.patch("builtins.input", side_effect=["maybe", "true"]):
            self.assertEqual(
                _ask("KEEP_AWAKE", "desc", "", "false", False, choices=["true", "false"]),
                "true",
            )


class TestStripInlineComment(unittest.TestCase):
    def test_no_comment(self):
        self.assertEqual(_strip_inline_comment("12345"), "12345")

    def test_inline_comment(self):
        self.assertEqual(_strip_inline_comment("5 # attempts"), "5")

    def test_comment_inside_quotes_kept(self):
        self.assertEqual(_strip_inline_comment('"a # b"'), '"a # b"')

    def test_quoted_then_comment(self):
        self.assertEqual(_strip_inline_comment('"something" # tail'), '"something"')


class TestSanitize(unittest.TestCase):
    def test_plain_value(self):
        self.assertEqual(_sanitize("claude"), "claude")

    def test_value_with_spaces_quoted(self):
        self.assertEqual(_sanitize("--provider openai"), '"--provider openai"')

    def test_value_with_hash_quoted(self):
        self.assertEqual(_sanitize("a#b"), '"a#b"')

    def test_empty_kept_empty(self):
        self.assertEqual(_sanitize(""), "")


class TestReservedCollision(unittest.TestCase):
    """SANDBOX_COMMAND must not shadow a reserved bot command (issue #35)."""

    def test_plain_reserved_collides(self):
        self.assertTrue(_reserved_collision("/status"))

    def test_at_prefix_collides(self):
        self.assertTrue(_reserved_collision("@status"))

    def test_at_slash_collides(self):
        self.assertTrue(_reserved_collision("@/status"))

    def test_case_insensitive_collides(self):
        self.assertTrue(_reserved_collision("STATUS"))

    def test_default_helpbot_ok(self):
        self.assertFalse(_reserved_collision("@helpbot"))

    def test_custom_trigger_ok(self):
        self.assertFalse(_reserved_collision("@mytool"))

    def test_empty_ok(self):
        self.assertFalse(_reserved_collision(""))


class TestSecretInputHidden(unittest.TestCase):
    """Secret keys are typed without echo and their current value is masked."""

    def test_secret_uses_getpass_and_masks_current(self):
        from pocket_agent import setup
        prompts = []

        def fake_getpass(prompt):
            prompts.append(prompt)
            return "secret123"

        with mock.patch.object(setup.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(setup.getpass, "getpass", fake_getpass):
            val = setup._ask("API_HASH", "h", "oldhash", "", True)
        self.assertEqual(val, "secret123")
        self.assertTrue(prompts)
        self.assertIn("••••", prompts[0])
        self.assertNotIn("oldhash", prompts[0])

    def test_secret_enter_keeps_current(self):
        from pocket_agent import setup
        with mock.patch.object(setup.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(setup.getpass, "getpass", lambda prompt: ""):
            val = setup._ask("API_HASH", "h", "oldhash", "", True)
        self.assertEqual(val, "oldhash")

    def test_non_secret_uses_input(self):
        from pocket_agent import setup
        with mock.patch.object(setup.sys.stdin, "isatty", return_value=True), \
             mock.patch("builtins.input", return_value="x"):
            val = setup._ask("BOT_LANG", "h", "", "en", True)
        self.assertEqual(val, "x")


if __name__ == "__main__":
    unittest.main()