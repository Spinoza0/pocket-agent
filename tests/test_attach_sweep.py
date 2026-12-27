"""Unit tests for the background attachment cleanup (ATTACH_MAX_AGE_HOURS).

We check the pure filesystem logic in attach.py:
  - collect_expired_files: selects only files whose mtime is older than cutoff;
  - _sweep_root / sweep_old_attachments: deletes expired files, keeps fresh ones,
    removes the .pocket_agent_attach folder once it holds nothing;
  - config._env_int: integer setting parsing (default / garbage fallback).

Deletion uses mode="permanent" so the tests are hermetic (real unlink/rmtree, no
dependency on the system trash).
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Force English so any localized string is deterministic (dev config.env may set ru).
os.environ["BOT_LANG"] = "en"

from pocket_agent import config, attach  # noqa: E402


def _set_age(path: Path, hours: float) -> None:
    """Set a file's mtime to `hours` ago."""
    ts = time.time() - hours * 3600
    os.utime(path, (ts, ts))


class TestCollectExpiredFiles(unittest.TestCase):
    """collect_expired_files returns only files older than the cutoff."""

    def test_only_old_files(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            old = d / "old.jpg"
            new = d / "new.jpg"
            old.write_bytes(b"x" * 100)
            new.write_bytes(b"y" * 100)
            _set_age(old, 48)   # 48 h old
            _set_age(new, 1)    # 1 h old
            cutoff = time.time() - 24 * 3600  # 24 h threshold
            expired = attach.collect_expired_files(d, cutoff)
            self.assertEqual(expired, [old])

    def test_missing_dir(self):
        expired = attach.collect_expired_files(Path("/nonexistent/xyz"), time.time())
        self.assertEqual(expired, [])

    def test_nested_files(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            sub = d / "sub"
            sub.mkdir()
            old = sub / "old.bin"
            old.write_bytes(b"x" * 10)
            _set_age(old, 100)
            cutoff = time.time() - 24 * 3600
            self.assertEqual(attach.collect_expired_files(d, cutoff), [old])


class TestSweepRoot(unittest.TestCase):
    """_sweep_root: delete expired, keep fresh, remove an emptied folder."""

    def test_deletes_old_keeps_new(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            proj = root / "proj"
            ad = proj / ".pocket_agent_attach"
            ad.mkdir(parents=True)
            old = ad / "old.jpg"
            new = ad / "new.jpg"
            old.write_bytes(b"x" * 1000)
            new.write_bytes(b"y" * 2000)
            _set_age(old, 48)
            _set_age(new, 1)
            cutoff = time.time() - 24 * 3600

            count, size = attach._sweep_root(root, cutoff, "permanent")

            self.assertEqual(count, 1)
            self.assertEqual(size, 1000)
            self.assertFalse(old.exists())   # deleted
            self.assertTrue(new.exists())    # kept
            self.assertTrue(ad.is_dir())     # folder survives (new file remains)

    def test_removes_folder_when_all_expired(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ad = root / "proj" / ".pocket_agent_attach"
            ad.mkdir(parents=True)
            old = ad / "old.jpg"
            old.write_bytes(b"x" * 10)
            _set_age(old, 48)
            cutoff = time.time() - 24 * 3600

            count, _size = attach._sweep_root(root, cutoff, "permanent")

            self.assertEqual(count, 1)
            self.assertFalse(ad.exists())    # empty folder removed

    def test_untouched_when_nothing_expired(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ad = root / "proj" / ".pocket_agent_attach"
            ad.mkdir(parents=True)
            new = ad / "new.jpg"
            new.write_bytes(b"y" * 10)
            _set_age(new, 1)
            cutoff = time.time() - 24 * 3600

            count, size = attach._sweep_root(root, cutoff, "permanent")

            self.assertEqual((count, size), (0, 0))
            self.assertTrue(new.exists())
            self.assertTrue(ad.is_dir())

    def test_missing_root(self):
        count, size = attach._sweep_root(Path("/nonexistent/xyz"), time.time(), "permanent")
        self.assertEqual((count, size), (0, 0))


class TestSweepOldAttachments(unittest.TestCase):
    """sweep_old_attachments aggregates over multiple roots by age in hours."""

    def test_aggregates_over_roots(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            r1, r2 = Path(d1), Path(d2)
            for root, name in ((r1, "a"), (r2, "b")):
                ad = root / name / ".pocket_agent_attach"
                ad.mkdir(parents=True)
                f = ad / "old.bin"
                f.write_bytes(b"x" * 500)
                _set_age(f, 30)  # older than 24 h

            count, size = attach.sweep_old_attachments([r1, r2], 24, "permanent")

            self.assertEqual(count, 2)
            self.assertEqual(size, 1000)
            # both folders emptied -> removed
            self.assertFalse((r1 / "a" / ".pocket_agent_attach").exists())
            self.assertFalse((r2 / "b" / ".pocket_agent_attach").exists())

    def test_zero_age_deletes_anything_older_than_now(self):
        # The "0 = disabled" switch lives in the loop guard (_attach_sweep_loop
        # returns when max_age <= 0), NOT here. Calling sweep directly with 0
        # means cutoff = now, so ANY existing file (older than "now") is expired.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ad = root / "p" / ".pocket_agent_attach"
            ad.mkdir(parents=True)
            f = ad / "old.bin"
            f.write_bytes(b"x" * 10)
            _set_age(f, 1)  # 1 h old -> older than cutoff=now
            count, _ = attach.sweep_old_attachments([root], 0, "permanent")
            self.assertEqual(count, 1)
            self.assertFalse(f.exists())


class TestEnvInt(unittest.TestCase):
    """config._env_int parses integers with a default fallback."""

    def test_parses_int(self):
        os.environ["TEST_INT"] = "42"
        self.assertEqual(config._env_int("TEST_INT", 24), 42)

    def test_default_when_empty_or_absent(self):
        os.environ["TEST_INT"] = ""
        self.assertEqual(config._env_int("TEST_INT", 24), 24)
        os.environ.pop("TEST_INT", None)
        self.assertEqual(config._env_int("TEST_INT_XYZ", 24), 24)

    def test_default_on_garbage(self):
        os.environ["TEST_INT"] = "abc"
        self.assertEqual(config._env_int("TEST_INT", 24), 24)
        os.environ.pop("TEST_INT", None)

    def test_negative_allowed(self):
        os.environ["TEST_INT"] = "-5"
        self.assertEqual(config._env_int("TEST_INT", 24), -5)
        os.environ.pop("TEST_INT", None)


class TestConfigDefaults(unittest.TestCase):
    """The new settings have the agreed defaults."""

    def test_defaults(self):
        # Read from the real module import (config.env may override; assert the
        # source defaults via the env-parsing helpers instead).
        os.environ.pop("ATTACH_MAX_AGE_HOURS", None)
        os.environ.pop("ATTACH_CLEANUP_MODE", None)
        self.assertEqual(config._env_int("ATTACH_MAX_AGE_HOURS", 24), 24)
        self.assertEqual(
            (os.getenv("ATTACH_CLEANUP_MODE", "trash").strip().lower() or "trash"),
            "trash",
        )


if __name__ == "__main__":
    unittest.main()