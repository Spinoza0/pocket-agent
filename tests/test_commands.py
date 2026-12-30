"""Tests for the slash-command handler (on_command)."""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import commands, config, i18n  # noqa: E402
from pocket_agent.commands import on_command  # noqa: E402


def _st(active="/proj/p1", name="p1"):
    st = MagicMock()
    st.get_active_root.return_value = active
    st.active_name.return_value = name
    st.set_active = MagicMock()
    st.chat_sessions = {"1": "sess1"}
    return st


class _FakeMsg:
    def __init__(self, text):
        self.text = text
        self.chat = SimpleNamespace(id=1)
        self.id = 10
        self.reply_text = AsyncMock()
        self.from_user = SimpleNamespace(id=777)


class TestOnCommand(unittest.TestCase):
    def setUp(self):
        self._store = patch.object(commands, "store")
        self.store = self._store.start()
        self.addCleanup(self._store.stop)
        self._reply = patch.object(commands, "_reply", AsyncMock(return_value=None))
        self.reply = self._reply.start()
        self.addCleanup(self._reply.stop)
        self._hint = patch.object(commands, "format_command_hint", return_value="hint")
        self._hint.start()
        self.addCleanup(self._hint.stop)
        self._kill = patch.object(commands, "kill_bot_procs", return_value=(2, []))
        self._kill.start()
        self.addCleanup(self._kill.stop)
        self._clear = patch.object(commands, "_clear_attach", AsyncMock(return_value=None))
        self.clear_mock = self._clear.start()
        self.addCleanup(self._clear.stop)
        self._size = patch.object(commands, "_attach_size", AsyncMock(return_value=None))
        self.size_mock = self._size.start()
        self.addCleanup(self._size.stop)
        self._pools = patch.object(commands, "_bot_proc_pids", [])
        self._pools.start()
        self.addCleanup(self._pools.stop)
        self._tasks = patch.object(commands, "_active_tasks", set())
        self._tasks.start()
        self.addCleanup(self._tasks.stop)

    def _run(self, text, sandbox=False, projects_root="/root", sandbox_root="/sroot"):
        root = sandbox_root if sandbox else projects_root
        with patch.object(commands.config, "PROJECTS_ROOT", Path(projects_root)), \
             patch.object(commands.config, "SANDBOX_ROOT", Path(sandbox_root)):
            st = _st(active=f"{root}/p1", name="p1")
            self.store.get_or_init.return_value = st
            self.store.get.return_value = st
            self.store.list_projects.return_value = [Path(f"{root}/p1")]
            asyncio.run(on_command(SimpleNamespace(), _FakeMsg(text), text, sandbox=sandbox))
        return st

    def test_help_without_project(self):
        self._run("/help")
        self.reply.assert_called_once()
        text = self.reply.call_args.args[1]
        self.assertIn("hint", text)
        # /help also masks the active project path (keeps the project name).
        kwargs = self.reply.call_args.kwargs
        self.assertTrue(kwargs.get("show_name"))
        self.assertEqual(kwargs.get("cwd"), "/root/p1")

    def test_help_with_sandbox_mentions_mode(self):
        self._run("/help", sandbox=True)
        text = self.reply.call_args.args[1]
        self.assertIn("sandbox", text.lower())

    def test_list_empty(self):
        self.store.list_projects.return_value = []
        self._run("/list")
        self.reply.assert_called_once()

    def test_switch_valid(self):
        with patch.object(commands, "is_safe_project_name", return_value=True), \
             patch.object(Path, "is_dir", return_value=True):
            self._run("/switch p1")
        self.assertEqual(self.store.get_or_init.return_value.set_active.call_count, 1)
        self.reply.assert_called_once()

    def test_switch_invalid_name_rejected(self):
        with patch.object(commands, "is_safe_project_name", return_value=False):
            self._run("/switch bad/name")
        self.reply.assert_called_once()

    def test_switch_missing_dir(self):
        with patch.object(commands, "is_safe_project_name", return_value=True):
            with patch.object(Path, "is_dir", return_value=False):
                self._run("/switch nope")
        # set_active is NOT called when the dir is missing.
        self.store.get_or_init.return_value.set_active.assert_not_called()

    def test_new_creates_project(self):
        with patch.object(commands, "is_safe_project_name", return_value=True), \
             patch.object(Path, "mkdir", return_value=None):
            self._run("/new demo")
        st = self.store.get_or_init.return_value
        st.set_active.assert_called_once()

    def test_status(self):
        self._run("/status")
        self.reply.assert_called_once()
        text = self.reply.call_args.args[1]
        self.assertIn("sess1", text)
        # The current journal verbosity is shown, with the live-change hint.
        # Locale-independent: compare against the rendered line itself (the
        # test machine may run with BOT_LANG=ru from the real config.env).
        expected = i18n.t("cmd.status_log_level", level=config.LOG_LEVEL)
        self.assertIn(expected, text)
        # /status shows the active project masked: the real path is hidden and
        # only the project name is kept (show_name=True).
        kwargs = self.reply.call_args.kwargs
        self.assertTrue(kwargs.get("show_name"))
        self.assertEqual(kwargs.get("cwd"), "/root/p1")

    def test_status_hides_root_row_when_masked(self):
        # With a selected project the root path is masked to "/", so the root row
        # is omitted (it carries no information). The label (PROJECTS_ROOT) only
        # appears in that row, so its absence proves the row is hidden.
        self._run("/status")
        text = self.reply.call_args.args[1]
        self.assertNotIn("PROJECTS_ROOT", text)

    def test_help_shows_root_row_without_project(self):
        # No active project -> the root path stays visible, so the row is shown.
        root = "/root"
        st = _st(active="", name="")
        self.store.get_or_init.return_value = st
        self.store.get.return_value = st
        self.store.list_projects.return_value = []
        with patch.object(commands.config, "PROJECTS_ROOT", Path(root)), \
             patch.object(commands.config, "SANDBOX_ROOT", Path("/sroot")):
            asyncio.run(on_command(SimpleNamespace(), _FakeMsg("/help"), "/help", sandbox=False))
        text = self.reply.call_args.args[1]
        self.assertIn("PROJECTS_ROOT", text)

    def test_config_denied_in_sandbox(self):
        self._run("/config", sandbox=True)
        self.reply.assert_called_once()

    def test_clearattach_routes(self):
        self._run("/clearattach")
        self.clear_mock.assert_called_once()

    def test_clear_all_routes(self):
        # "/clear all" is a bot command: it must reach _clear_all, not the
        # attachment cleaner and not a hint.
        with patch.object(commands, "_clear_all", AsyncMock(return_value=None)) as ca:
            self._run("/clear all")
        ca.assert_called_once()
        self.clear_mock.assert_not_called()
        self.reply.assert_not_called()

    def test_clear_plain_gets_hint(self):
        # A plain "/clear" reaching on_command (caption commands, sandbox
        # fallbacks) gets the hint — the regular route sends it to the agent.
        self._run("/clear")
        self.reply.assert_called_once()
        self.assertEqual(self.reply.call_args.args[1],
                         i18n.t("cmd.clear_hint"))

    def test_attachsize_routes(self):
        self._run("/attachsize")
        self.size_mock.assert_called_once()

    def test_unknown_command_silent(self):
        self._run("/nope")
        self.reply.assert_not_called()


class TestClearAll(unittest.TestCase):
    """'/clear all': delete the bot's sessions + every attachment folder."""

    def setUp(self):
        self._store = patch.object(commands, "store")
        self.store = self._store.start()
        self.addCleanup(self._store.stop)
        self._reply = patch.object(commands, "_reply", AsyncMock(return_value=None))
        self.reply = self._reply.start()
        self.addCleanup(self._reply.stop)
        self._cps = patch.object(commands.backends, "clear_project_sessions",
                                  side_effect=lambda p, sids: (set(), []))
        self.cps = self._cps.start()
        self.addCleanup(self._cps.stop)
        self._delete = patch.object(commands, "_delete_path")
        self.delete = self._delete.start()
        self.addCleanup(self._delete.stop)

    def _run(self, text, root):
        st = MagicMock()
        st.get_active_root.return_value = str(root / "p1")
        st.active_name.return_value = "p1"
        st.chat_sessions = {"1": "ses_a"}
        self.store.get_or_init.return_value = st
        self.store.get.return_value = st
        self.store.all_chat_session_ids.return_value = {"ses_a"}
        self.store.list_projects.return_value = sorted(
            p for p in root.iterdir() if p.is_dir())
        with patch.object(commands.config, "PROJECTS_ROOT", root), \
             patch.object(commands.config, "SANDBOX_ROOT", root), \
             patch.object(commands.config, "DELETE_MODE", "permanent"):
            asyncio.run(on_command(SimpleNamespace(), _FakeMsg(text), text))

    def test_clear_all_deletes_sessions_and_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "p1" / ".pocket_agent_attach").mkdir(parents=True)
            (root / "p1" / ".pocket_agent_attach" / "a.bin").write_bytes(b"x" * 10)
            (root / "p2").mkdir()

            def cps(p, sids):
                # p1 holds the bot's session; p2 has none.
                if p.name == "p1":
                    return {"ses_a"}, []
                return set(), []

            with patch.object(commands.backends, "clear_project_sessions",
                              side_effect=cps) as cps_mock:
                self._run("/clear all", root)
            self.assertEqual(cps_mock.call_count, 2)
            self.store.prune_chat_sessions.assert_called_once_with({"ses_a"})
            self.assertEqual(self.delete.call_count, 1)  # p1's attachment dir
            text = self.reply.call_args.args[1]
            self.assertIn("p1", text)  # cleaned attachment project is named
            self.assertNotIn("p2", text)  # p2 had neither sessions nor files

    def test_clear_all_without_anything(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "p1").mkdir()
            self.store.all_chat_session_ids.return_value = set()
            self._run("/clear all", root)
            self.assertEqual(self.reply.call_args.args[1],
                             i18n.t("cmd.clear_all_none"))
            self.store.prune_chat_sessions.assert_not_called()
            self.delete.assert_not_called()


class TestAttachAll(unittest.TestCase):
    """'/clearattach all' and '/attachsize all' — over every project of the root."""

    def setUp(self):
        self._store = patch.object(commands, "store")
        self.store = self._store.start()
        self.addCleanup(self._store.stop)
        self._reply = patch.object(commands, "_reply", AsyncMock(return_value=None))
        self.reply = self._reply.start()
        self.addCleanup(self._reply.stop)

    def _run(self, text, root):
        st = MagicMock()
        st.get_active_root.return_value = str(root / "p1")
        st.active_name.return_value = "p1"
        self.store.get_or_init.return_value = st
        self.store.get.return_value = st
        self.store.list_projects.return_value = sorted(
            p for p in root.iterdir() if p.is_dir())
        with patch.object(commands.config, "PROJECTS_ROOT", root), \
             patch.object(commands.config, "SANDBOX_ROOT", root):
            asyncio.run(on_command(SimpleNamespace(), _FakeMsg(text), text))

    @staticmethod
    def _mk(root, name, files):
        d = root / name / ".pocket_agent_attach"
        d.mkdir(parents=True)
        for fname, size in files.items():
            (d / fname).write_bytes(b"x" * size)

    def test_clearattach_all_deletes_every_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._mk(root, "p1", {"a.bin": 10})
            self._mk(root, "p2", {"b.bin": 20})
            with patch.object(commands, "_delete_path") as deleter:
                self._run("/clearattach all", root)
            self.assertEqual(deleter.call_count, 2)
            text = self.reply.call_args.args[1]
            self.assertIn("p1", text)
            self.assertIn("p2", text)

    def test_clearattach_all_without_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "p1").mkdir()
            self._run("/clearattach all", root)
            self.assertEqual(self.reply.call_args.args[1],
                             i18n.t("cmd.clear_attach_all_none"))

    def test_clearattach_all_does_not_call_single(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "p1").mkdir()
            single = AsyncMock()
            with patch.object(commands, "_clear_attach", single):
                self._run("/clearattach all", root)
            single.assert_not_called()

    def test_attachsize_all_lists_only_projects_with_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._mk(root, "p1", {"a.bin": 1})
            self._mk(root, "p2", {"b.bin": 1, "c.bin": 1})
            (root / "p3").mkdir()
            with patch.object(commands, "_delete_path") as deleter:
                self._run("/attachsize all", root)
            deleter.assert_not_called()
            text = self.reply.call_args.args[1]
            self.assertIn("p1", text)
            self.assertIn("p2", text)
            self.assertNotIn("p3", text)
            self.assertIn("3", text)  # total file count

    def test_attachsize_all_without_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "p1").mkdir()
            self._run("/attachsize all", root)
            self.assertEqual(self.reply.call_args.args[1],
                             i18n.t("cmd.attach_size_all_none"))


if __name__ == "__main__":
    unittest.main()