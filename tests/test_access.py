"""Tests for access control (who may write to the bot and in which chats)."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import access  # noqa: E402


def _msg(from_user=None, chat_id=99):
    return SimpleNamespace(
        from_user=from_user,
        chat=SimpleNamespace(id=chat_id),
    )


class TestAllowedUser(unittest.TestCase):
    def test_user_in_list_allowed(self):
        with mock.patch.object(access.config, "ALLOWED_USERS", {100, 200}):
            self.assertTrue(access._is_allowed_user(100))

    def test_user_not_in_list_denied(self):
        with mock.patch.object(access.config, "ALLOWED_USERS", {100}):
            self.assertFalse(access._is_allowed_user(300))


class TestAllowedChat(unittest.TestCase):
    def test_empty_list_allows_only_own_chat(self):
        # Empty ALLOWED_CHAT_IDS: only Saved Messages (chat_id == user_id).
        with mock.patch.object(access.config, "ALLOWED_CHAT_IDS", set()):
            self.assertTrue(access._is_allowed_chat(777, 777))
            self.assertFalse(access._is_allowed_chat(777, 888))

    def test_set_requires_chat_in_list(self):
        with mock.patch.object(access.config, "ALLOWED_CHAT_IDS", {-100123, -100456}):
            self.assertTrue(access._is_allowed_chat(1, -100123))
            self.assertFalse(access._is_allowed_chat(1, 999))


class TestAllowed(unittest.TestCase):
    def test_requires_both_user_and_chat(self):
        with mock.patch.object(access.config, "ALLOWED_USERS", {100}), \
             mock.patch.object(access.config, "ALLOWED_CHAT_IDS", {-1001}):
            self.assertTrue(access._allowed(100, -1001))
            self.assertFalse(access._allowed(100, 999))   # bad chat
            self.assertFalse(access._allowed(500, -1001))  # bad user


class TestAuthor(unittest.TestCase):
    def test_prefers_from_user(self):
        self.assertEqual(access._author(_msg(from_user=SimpleNamespace(id=42), chat_id=99)), 42)

    def test_falls_back_to_chat_when_no_from_user(self):
        # e.g. a channel message: no from_user, so the chat id is the author.
        self.assertEqual(access._author(_msg(from_user=None, chat_id=99)), 99)


class TestForwardAuthorAllowed(unittest.TestCase):
    """A forwarded command runs only when its ORIGINAL author is allowed."""

    def _fwd(self, origin):
        m = _msg()
        m.forward_origin = origin
        return m

    def test_no_forward_not_allowed(self):
        with mock.patch.object(access.config, "ALLOWED_USERS", {100}):
            self.assertFalse(access._forward_author_allowed(_msg()))

    def test_visible_allowed_author(self):
        m = self._fwd(SimpleNamespace(sender_user=SimpleNamespace(id=100)))
        with mock.patch.object(access.config, "ALLOWED_USERS", {100}):
            self.assertTrue(access._forward_author_allowed(m))

    def test_visible_stranger_author(self):
        m = self._fwd(SimpleNamespace(sender_user=SimpleNamespace(id=300)))
        with mock.patch.object(access.config, "ALLOWED_USERS", {100}):
            self.assertFalse(access._forward_author_allowed(m))

    def test_hidden_name_author_not_verifiable(self):
        # A hidden-name forward carries no sender_user — it cannot be checked
        # against ALLOWED_USERS, so its commands stay unexecuted.
        m = self._fwd(SimpleNamespace(sender_name="Bob"))
        with mock.patch.object(access.config, "ALLOWED_USERS", {100}):
            self.assertFalse(access._forward_author_allowed(m))

    def test_channel_origin_not_verifiable(self):
        # A channel post has no sender_user either — same treatment.
        m = self._fwd(SimpleNamespace(chat=SimpleNamespace(id=-100500)))
        with mock.patch.object(access.config, "ALLOWED_USERS", {100}):
            self.assertFalse(access._forward_author_allowed(m))


if __name__ == "__main__":
    unittest.main()