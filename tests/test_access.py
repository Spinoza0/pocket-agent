"""Tests for access control (who may write to the bot and in which chats)."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import access, i18n  # noqa: E402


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


class TestAuthorLabelForward(unittest.TestCase):
    """A forward is labeled "<forwarder> (original: <original author>)" —
    the agent must not confuse the forwarder with the content's author."""

    def _msg(self, from_id=100, forward_origin=None):
        m = _msg(from_user=SimpleNamespace(id=from_id, first_name="Иван",
                                           last_name=None, username="ivan"))
        if forward_origin is not None:
            m.forward_origin = forward_origin
        return m

    def test_no_forward_no_suffix(self):
        label = access.author_label(self._msg())
        self.assertIn("id=100", label)
        self.assertIn("@ivan", label)
        self.assertNotIn(i18n.t("prompt.fwd_original"), label)

    def test_forward_user_original_shown(self):
        fo = SimpleNamespace(sender_user=SimpleNamespace(
            id=200, first_name="Боб", last_name=None, username="bob"))
        label = access.author_label(self._msg(forward_origin=fo))
        # The forwarder stays visible AND the original author is named.
        self.assertIn("Иван", label)
        self.assertIn(i18n.t("prompt.fwd_original"), label)
        self.assertIn("Боб", label)
        self.assertIn("id=200", label)

    def test_forward_owner_tag_on_original_author(self):
        # When the ORIGINAL author is the owner, the OWNER tag marks him —
        # the forwarder's own tag is a separate matter.
        with mock.patch.object(access, "OWNER_ID", 200):
            fo = SimpleNamespace(sender_user=SimpleNamespace(
                id=200, first_name="Боб", last_name=None, username="bob"))
            label = access.author_label(self._msg(from_id=100, forward_origin=fo))
        self.assertIn(access.i18n.t("prompt.owner_tag"), label)

    def test_forward_owner_tag_on_forwarder_kept(self):
        with mock.patch.object(access, "OWNER_ID", 100):
            fo = SimpleNamespace(sender_user=SimpleNamespace(
                id=200, first_name="Боб", last_name=None, username="bob"))
            label = access.author_label(self._msg(from_id=100, forward_origin=fo))
        self.assertIn(access.i18n.t("prompt.owner_tag"), label)

    def test_forward_hidden_user(self):
        fo = SimpleNamespace(sender_user_name="Анонимус")
        label = access.author_label(self._msg(forward_origin=fo))
        self.assertIn(i18n.t("prompt.fwd_hidden"), label)
        self.assertIn("Анонимус", label)

    def test_forward_channel_with_signature(self):
        fo = SimpleNamespace(chat=SimpleNamespace(id=-100500, title="Лепра"),
                             author_signature="Редакция")
        label = access.author_label(self._msg(forward_origin=fo))
        self.assertIn(i18n.t("prompt.fwd_channel"), label)
        self.assertIn("Лепра", label)
        self.assertIn(i18n.t("prompt.fwd_signature"), label)
        self.assertIn("Редакция", label)

    def test_forward_chat_origin(self):
        fo = SimpleNamespace(sender_chat=SimpleNamespace(id=-100700, title="Общий"))
        label = access.author_label(self._msg(forward_origin=fo))
        self.assertIn(i18n.t("prompt.fwd_chat"), label)
        self.assertIn("Общий", label)
        self.assertNotIn(i18n.t("prompt.fwd_channel"), label)

    def test_forward_without_identifiable_original(self):
        # An empty/unrecognizable origin adds nothing — the label stays clean.
        fo = SimpleNamespace()
        label = access.author_label(self._msg(forward_origin=fo))
        self.assertNotIn(i18n.t("prompt.fwd_original"), label)
        self.assertIn("Иван", label)

    def test_import_origin_gets_import_label(self):
        # An imported post carries the author name in sender_user_name too;
        # it must be labeled "imported", not "hidden author".
        from pyrogram import enums
        fo = SimpleNamespace(type=enums.MessageOriginType.IMPORT,
                             sender_user_name="Боб")
        label = access.author_label(self._msg(forward_origin=fo))
        self.assertIn(i18n.t("prompt.fwd_import"), label)
        self.assertIn("Боб", label)
        self.assertNotIn(i18n.t("prompt.fwd_hidden"), label)


class TestAuthorLabelChatOrigin(unittest.TestCase):
    """A message without from_user (a channel post) must show WHICH chat —
    "от: id=-100500" tells the agent nothing (owner rule, 2026-12-31)."""

    def _msg(self, chat):
        return SimpleNamespace(from_user=None, chat=chat)

    def test_channel_post_shows_title(self):
        m = self._msg(SimpleNamespace(id=-100500, title="Лепра",
                                       type="channel"))
        label = access.author_label(m)
        self.assertIn(i18n.t("prompt.fwd_channel"), label)
        self.assertIn("Лепра", label)
        self.assertIn("id=-100500", label)

    def test_group_post_shows_chat_title(self):
        m = self._msg(SimpleNamespace(id=-100700, title="Общий",
                                       type="supergroup"))
        label = access.author_label(m)
        self.assertIn(i18n.t("prompt.fwd_chat"), label)
        self.assertIn("Общий", label)
        self.assertNotIn(i18n.t("prompt.fwd_channel"), label)


if __name__ == "__main__":
    unittest.main()