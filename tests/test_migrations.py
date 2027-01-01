"""Unit tests for config.env migrations (pocket_agent/migrations.py)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pocket_agent.migrations as mig  # noqa: E402


class TestMigrations(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.env_file = self.dir / "config.env"

    def _write(self, text):
        self.env_file.write_text(text, encoding="utf-8")

    def _read(self):
        return self.env_file.read_text(encoding="utf-8")

    def test_renames_mt_proxy_to_proxy(self):
        self._write("API_ID=1\nMT_PROXY=tg://proxy?server=x&secret=00\n")
        mig.run_migrations(self.env_file)
        sec = (self.dir / "secrets.env").read_text(encoding="utf-8")
        self.assertIn("PROXY=tg://proxy?server=x&secret=00", sec)
        self.assertNotIn("MT_PROXY", sec)

    def test_noop_when_no_legacy_key(self):
        self._write("ALLOWED_USERS=5\n")
        mig.run_migrations(self.env_file)
        self.assertEqual(self._read(), "ALLOWED_USERS=5\n")

    def test_runs_once(self):
        self._write("MT_PROXY=tg://proxy?server=x&secret=00\n")
        mig.run_migrations(self.env_file)
        first = self._read()
        mig.run_migrations(self.env_file)
        second = self._read()
        self.assertEqual(first, second)

    def test_missing_file_is_noop(self):
        missing = self.dir / "nope.env"
        mig.run_migrations(missing)
        self.assertFalse(missing.exists())

    def test_promote_env_legacy(self):
        with mock.patch.dict(os.environ, {"MT_PROXY": "tg://proxy?server=x&secret=00"},
                             clear=False):
            os.environ.pop("PROXY", None)
            mig.promote_env_legacy()
            self.assertEqual(os.getenv("PROXY"), "tg://proxy?server=x&secret=00")
            self.assertNotIn("MT_PROXY", os.environ)


class TestSecretsMigration(unittest.TestCase):
    """The secret keys move from config.env into secrets.env (mode 600)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.env_file = self.dir / "config.env"
        self.secrets_file = self.dir / "secrets.env"

    def test_moves_secret_keys_out(self):
        self.env_file.write_text(
            "API_ID=1\nAPI_HASH=abc\nPHONE=+1\n"
            "PROXY=tg://proxy?server=x&secret=00\nALLOWED_USERS=5\n",
            encoding="utf-8")
        mig.run_migrations(self.env_file)
        cfg = self.env_file.read_text(encoding="utf-8")
        sec = self.secrets_file.read_text(encoding="utf-8")
        self.assertNotIn("API_ID=", cfg)
        self.assertNotIn("PROXY=", cfg)
        self.assertIn("ALLOWED_USERS=5", cfg)
        for line in ("API_ID=1", "API_HASH=abc", "PHONE=+1",
                     "PROXY=tg://proxy?server=x&secret=00"):
            self.assertIn(line, sec)
        self.assertEqual(self.secrets_file.stat().st_mode & 0o777, 0o600)

    def test_idempotent(self):
        self.env_file.write_text("API_ID=1\nALLOWED_USERS=5\n", encoding="utf-8")
        mig.run_migrations(self.env_file)
        first_cfg = self.env_file.read_text(encoding="utf-8")
        first_sec = self.secrets_file.read_text(encoding="utf-8")
        mig.run_migrations(self.env_file)
        self.assertEqual(first_cfg, self.env_file.read_text(encoding="utf-8"))
        self.assertEqual(first_sec, self.secrets_file.read_text(encoding="utf-8"))

    def test_existing_secrets_env_wins(self):
        self.env_file.write_text("API_ID=1\n", encoding="utf-8")
        self.secrets_file.write_text("API_ID=9\n", encoding="utf-8")
        mig.run_migrations(self.env_file)
        sec = self.secrets_file.read_text(encoding="utf-8")
        self.assertIn("API_ID=9", sec)
        self.assertNotIn("API_ID=1", sec)
        self.assertNotIn("API_ID=", self.env_file.read_text(encoding="utf-8"))

    def test_no_secret_keys_noop(self):
        self.env_file.write_text("ALLOWED_USERS=5\nPROJECTS_ROOT=/tmp/x\n",
                                 encoding="utf-8")
        mig.run_migrations(self.env_file)
        self.assertIn("ALLOWED_USERS=5", self.env_file.read_text(encoding="utf-8"))
        self.assertFalse(self.secrets_file.exists())

    def test_legacy_mt_proxy_moved_as_proxy(self):
        self.env_file.write_text("MT_PROXY=tg://proxy?server=x&secret=00\n",
                                 encoding="utf-8")
        mig.run_migrations(self.env_file)
        sec = self.secrets_file.read_text(encoding="utf-8")
        self.assertIn("PROXY=tg://proxy?server=x&secret=00", sec)
        self.assertNotIn("PROXY=", self.env_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()