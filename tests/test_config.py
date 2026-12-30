"""Unit tests for config.py: bot version consistency."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pocket_agent  # noqa: E402
from pocket_agent import config  # noqa: E402


class TestVersion(unittest.TestCase):
    """The bot version must be filled and consistent with __init__."""

    def test_bot_version_present(self):
        self.assertIsInstance(config.BOT_VERSION, str)
        self.assertTrue(config.BOT_VERSION.strip())
        parts = config.BOT_VERSION.split(".")
        self.assertEqual(len(parts), 3, f"not semver: {config.BOT_VERSION!r}")

    def test_init_version_matches(self):
        self.assertEqual(pocket_agent.__version__, config.BOT_VERSION)


class TestFindConfigEnv(unittest.TestCase):
    """Looking up config.env: precedence of locations, None if absent everywhere."""

    def test_first_existing_wins(self):
        home = Path(tempfile.mkdtemp())
        agent_dir = home / ".pocket-agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        project_dir = Path(tempfile.mkdtemp())
        (agent_dir / "config.env").write_text("X=1\n")
        (project_dir / "config.env").write_text("X=2\n")
        found = config._find_config_env([agent_dir / "config.env", project_dir / "config.env"])
        self.assertEqual(found, agent_dir / "config.env")

    def test_absent_returns_none(self):
        home = Path(tempfile.mkdtemp())
        agent_dir = home / ".pocket-agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        found = config._find_config_env([agent_dir / "config.env"])
        self.assertIsNone(found)


class TestSecretsEnvLoading(unittest.TestCase):
    """secrets.env next to config.env is loaded with override=True (secrets win)."""

    def test_secrets_override_config(self):
        d = Path(tempfile.mkdtemp())
        (d / "config.env").write_text("API_ID=1\nPHONE=+1000\n", encoding="utf-8")
        (d / "secrets.env").write_text("PHONE=+2000\nAPI_HASH=abc\n", encoding="utf-8")
        with mock.patch.object(config, "_find_config_env",
                               return_value=d / "config.env"), \
             mock.patch.dict(os.environ, {}, clear=True):
            cfg_path, sec_path = config._load_dotenv_files()
            # Assert inside the context: patch.dict restores os.environ on exit.
            self.assertEqual(cfg_path, d / "config.env")
            self.assertEqual(sec_path, d / "secrets.env")
            self.assertEqual(os.environ["API_ID"], "1")
            self.assertEqual(os.environ["PHONE"], "+2000")
            self.assertEqual(os.environ["API_HASH"], "abc")

    def test_no_secrets_file(self):
        d = Path(tempfile.mkdtemp())
        (d / "config.env").write_text("API_ID=7\n", encoding="utf-8")
        with mock.patch.object(config, "_find_config_env",
                               return_value=d / "config.env"), \
             mock.patch.dict(os.environ, {}, clear=True):
            cfg_path, sec_path = config._load_dotenv_files()
            self.assertEqual(cfg_path, d / "config.env")
            self.assertIsNone(sec_path)
            self.assertEqual(os.environ["API_ID"], "7")


class TestBuildClientProxy(unittest.TestCase):
    """_build_client maps an empty PROXY to None (direct connection), and passes
    a configured proxy string through. kurigram must be present (run via .venv);
    otherwise the test is skipped rather than flaky."""

    def setUp(self):
        try:
            import pyrogram  # noqa: F401
        except ImportError:
            self.skipTest("pyrogram/kurigram not installed in this interpreter")
        from pocket_agent import config
        from pocket_agent.client import _build_client

        self._config = config
        self._build_client = _build_client

    def test_empty_proxy_is_none(self):
        # Empty PROXY (as `config.env` yields for a blank line) must produce a
        # direct connection, not a malformed empty proxy string.
        with mock.patch.object(self._config, "PROXY", ""):
            app = self._build_client(True)
        self.assertIsNone(app.proxy)

    def test_no_proxy_uses_none(self):
        # The --no-proxy switch forces a direct connection regardless of config.
        with mock.patch.object(self._config, "PROXY", "tg://proxy?server=x&port=443&secret=00"):
            app = self._build_client(False)
        self.assertIsNone(app.proxy)

    def test_set_proxy_passed_through(self):
        # A configured proxy string is parsed by kurigram into a proxy object
        # (not None) — proving the value reaches the client's proxy field.
        proxy = "tg://proxy?server=example.example.com&port=443&secret=000102030405060708090a0b0c0d0e0f"
        with mock.patch.object(self._config, "PROXY", proxy):
            app = self._build_client(True)
        self.assertIsNotNone(app.proxy)
        self.assertEqual(app.proxy.hostname, "example.example.com")

    def test_fallback_to_second(self):
        project_dir = Path(tempfile.mkdtemp())
        (project_dir / "config.env").write_text("X=3\n")
        missing = project_dir.parent / "nope"
        found = config._find_config_env([missing / "config.env", project_dir / "config.env"])
        self.assertEqual(found, project_dir / "config.env")

    def test_none_when_missing_everywhere(self):
        empty = Path(tempfile.mkdtemp())
        found = config._find_config_env([empty / "a" / "config.env", empty / "b" / "config.env"])
        self.assertIsNone(found)

    def test_validate_raises_when_config_env_missing(self):
        saved = config.CONFIG_ENV_PATH
        try:
            config.CONFIG_ENV_PATH = None
            with self.assertRaises(RuntimeError):
                config.validate()
        finally:
            config.CONFIG_ENV_PATH = saved


class TestAttachmentPrompt(unittest.TestCase):
    """The attachment-marker instruction is universal and platform-neutral."""

    PROMPT = config.ATTACHMENT_SYSTEM_PROMPT

    def test_covers_non_media_files(self):
        # Not just image/video/voice — any result file (document/archive/etc).
        for token in ("image", "video", "voice", "audio", "document", "archive", "PDF"):
            self.assertIn(token, self.PROMPT, f"prompt should mention '{token}'")

    def test_never_falls_back_to_sandbox_root(self):
        # The working dir is always a selected project (no sandbox-root fallback).
        self.assertNotIn("sandbox root", self.PROMPT)

    def test_platform_neutral(self):
        # No OS-specific utilities that would break on another platform.
        for token in ("ffmpeg", "caffeinate", "ffprobe", "say", "zsh", "/usr/", "/bin/sh"):
            self.assertNotIn(token, self.PROMPT, f"prompt must be platform-neutral, no '{token}'")

    def test_relative_path_required(self):
        self.assertIn(".pocket_agent_attach", self.PROMPT)
        self.assertIn("[FILE:", self.PROMPT)

class TestPathEnvDefaults(unittest.TestCase):
    """_path_env: an empty KEY= value (as written by the setup) falls back to
    the default — not to Path("").resolve() (the current working directory)."""

    def test_empty_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"PA_TEST_PATH": ""}, clear=False):
            p = config._path_env("PA_TEST_PATH", "/tmp/fallback")
        self.assertEqual(p, Path("/tmp/fallback").resolve())

    def test_whitespace_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"PA_TEST_PATH": "   "}, clear=False):
            p = config._path_env("PA_TEST_PATH", "/tmp/fallback")
        self.assertEqual(p, Path("/tmp/fallback").resolve())

    def test_value_respected(self):
        with mock.patch.dict(os.environ, {"PA_TEST_PATH": "/tmp"}, clear=False):
            p = config._path_env("PA_TEST_PATH", "/tmp/fallback")
        self.assertEqual(p, Path("/tmp").resolve())

    def test_absent_uses_default(self):
        with mock.patch.dict(os.environ, {}, clear=False) as env:
            env.pop("PA_TEST_PATH", None)
            p = config._path_env("PA_TEST_PATH", "/tmp/fallback")
        self.assertEqual(p, Path("/tmp/fallback").resolve())


class TestLogLevel(unittest.TestCase):
    """_norm_log_level: LOG_LEVEL validation — empty/unknown -> 'warning'."""

    def test_valid_values_pass_through(self):
        for v in ("error", "warning", "warn", "info", "debug"):
            self.assertEqual(config._norm_log_level(v), v)

    def test_case_and_whitespace_insensitive(self):
        self.assertEqual(config._norm_log_level("  DEBUG "), "debug")

    def test_empty_or_unknown_is_warning(self):
        self.assertEqual(config._norm_log_level(""), "warning")
        self.assertEqual(config._norm_log_level(None), "warning")
        self.assertEqual(config._norm_log_level("bogus"), "warning")
