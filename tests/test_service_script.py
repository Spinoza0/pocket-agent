"""Unit tests for the pocket-agent-service bash script (static checks).

The script's runtime behaviour (install/uninstall/delegates) is lifecycle code
verified manually; here we check what a unit test can: the script ships
executable, every locale key it prints exists in BOTH language files (a missing
ru key would silently fall back to en in the console), and the service
delegation it promises is actually there for BOTH OSes: systemd+journald on
Linux, launchd+log file on macOS.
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

    def test_os_dispatch(self):
        """The OS is detected with `uname -s`; the same commands work on both."""
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("uname -s", text)
        self.assertIn('"Darwin"', text)

    def test_linux_branch_systemd_journald(self):
        """Linux: control through systemctl --user, logs through journalctl --user
        — no nohup/pid-file machinery left."""
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("systemctl --user", text)
        self.assertIn("journalctl --user", text)
        self.assertIn("$HOME/.config/systemd/user", text)
        self.assertNotIn("nohup", text)

    def test_macos_branch_launchd(self):
        """macOS: launchd LaunchAgent (auto-start at login, restart on failure),
        logs in ~/Library/Logs — the same command interface as systemd."""
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("launchctl", text)
        self.assertIn("Library/LaunchAgents", text)
        self.assertIn("bootstrap", text)
        self.assertIn("kickstart", text)
        self.assertIn("RunAtLoad", text)
        self.assertIn("KeepAlive", text)
        self.assertIn("Library/Logs", text)


if __name__ == "__main__":
    unittest.main()