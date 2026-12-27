"""Unit tests for the pocket-agent-service bash script (static checks).

The script's runtime behaviour (install/uninstall/delegates) is lifecycle code
verified manually; here we check what a unit test can: the script ships
executable, every locale key it prints exists in BOTH language files (a missing
ru key would silently fall back to en in the console), and the systemd/journald
delegation it promises is actually there.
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
        for sub in ("install", "uninstall", "start", "stop", "restart", "status", "logs"):
            self.assertRegex(text, rf"{sub}\)", f"subcommand {sub!r} not dispatched")

    def test_delegates_to_systemd_and_journald(self):
        """The whole redesign: control goes through systemctl --user and the
        logs through journalctl --user — no nohup/pid-file machinery left."""
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("systemctl --user", text)
        self.assertIn("journalctl --user", text)
        self.assertNotIn("nohup", text)


if __name__ == "__main__":
    unittest.main()