"""Unit tests for the pocket-agent-service bash script (static checks).

The script's runtime behaviour (start/stop/status) is lifecycle code verified
manually; here we check what a unit test can: the script ships executable and
every locale key it prints exists in BOTH language files (a missing ru key
would silently fall back to en in the console).
"""

import json
import re
import stat
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = PROJECT_ROOT / "pocket-agent-service"
LOCALE_DIR = PROJECT_ROOT / "pocket_agent" / "locale"


class TestServiceScript(unittest.TestCase):
    def test_script_exists_and_executable(self):
        self.assertTrue(SCRIPT.is_file(), "pocket-agent-service must ship in the repo")
        self.assertTrue(SCRIPT.stat().st_mode & stat.S_IXUSR, "pocket-agent-service must be executable")

    def test_all_lib_msg_keys_exist_in_both_locales(self):
        text = SCRIPT.read_text(encoding="utf-8")
        keys = set(re.findall(r"\blib_msg\s+([A-Za-z0-9_.]+)", text))
        self.assertTrue(keys, "no lib_msg keys found — the regex or the script changed")
        tables = {}
        for lang in ("en", "ru"):
            tables[lang] = json.loads((LOCALE_DIR / f"{lang}.json").read_text(encoding="utf-8"))
        for key in sorted(keys):
            for lang, table in tables.items():
                self.assertIn(key, table, f"key {key!r} missing in {lang}.json")

    def test_subcommands_dispatched(self):
        text = SCRIPT.read_text(encoding="utf-8")
        for sub in ("start", "stop", "restart", "status", "logs"):
            self.assertRegex(text, rf"{sub}\)", f"subcommand {sub!r} not dispatched")

    def test_ready_marker_matches_locale(self):
        """The start-wait greps the bot's client.running message; if the locale
        text changes and the grep does not, `start` would wait forever."""
        text = SCRIPT.read_text(encoding="utf-8")
        m = re.search(r'grep -qE "([^"]+)"', text)
        self.assertIsNotNone(m, "ready-marker grep not found in the script")
        alternatives = m.group(1).split("|")
        for lang in ("en", "ru"):
            table = json.loads((LOCALE_DIR / f"{lang}.json").read_text(encoding="utf-8"))
            running = table["client.running"]
            self.assertTrue(
                any(alt in running for alt in alternatives),
                f"no grep alternative matches client.running in {lang}.json",
            )


if __name__ == "__main__":
    unittest.main()
