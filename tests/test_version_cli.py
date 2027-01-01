"""`python -m pocket_agent --version` must print the version and exit —
without importing the heavy client stack and without touching the startup
lock (2027-01-01: the flag was not parsed, so it started a full bot that
raced the service instance for the lock)."""

import subprocess
import sys
import unittest
from pathlib import Path

from pocket_agent.version import BOT_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestVersionFlag(unittest.TestCase):
    def test_version_flag_prints_and_exits(self):
        proc = subprocess.run(
            [sys.executable, "-m", "pocket_agent", "--version"],
            capture_output=True, text=True, timeout=30, cwd=str(REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), BOT_VERSION)


if __name__ == "__main__":
    unittest.main()
