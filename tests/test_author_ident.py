"""Unit tests for author identification in prompts (owner marker + quote authors)."""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import access, i18n  # noqa: E402
from pocket_agent.handlers import _author_block, _with_author_block  # noqa: E402
from pocket_agent.reply_context import collect_reply_context  # noqa: E402


def _user(uid=1, first="Alice", last=None, username=None):
    return SimpleNamespace(id=uid, first_name=first, last_name=last, username=username)


def _msg(text="hi", from_user=None, reply_to=None, mid=1):
    return SimpleNamespace(
        id=mid,
        text=text,
        caption=None,
        from_user=from_user,
        reply_to_message=reply_to,
        document=None,
        photo=None, video=None, video_note=None,
        audio=None, voice=None, animation=None, sticker=None,
        contact=None, venue=None, location=None, poll=None,
        chat=SimpleNamespace(id=99),
    )


def _owner_tag():
    return i18n.t("prompt.owner_tag").strip()


class TestAuthorLabel(unittest.TestCase):
    def setUp(self):
        self._saved = access.OWNER_ID

    def tearDown(self):
        access.OWNER_ID = self._saved

    def test_owner_marked(self):
        access.OWNER_ID = 42
        label = access.author_label(_msg(from_user=_user(42, "Alice", username="alice")))
        self.assertIn("Alice", label)
        self.assertIn("@alice", label)
        self.assertIn("42", label)
        self.assertIn(_owner_tag(), label)

    def test_non_owner_not_marked(self):
        access.OWNER_ID = 42
        label = access.author_label(_msg(from_user=_user(7, "Bob")))
        self.assertIn("Bob", label)
        self.assertNotIn(_owner_tag(), label)

    def test_no_owner_id_no_mark(self):
        access.OWNER_ID = None
        label = access.author_label(_msg(from_user=_user(42, "Alice")))
        self.assertNotIn(_owner_tag(), label)

    def test_no_from_user_falls_back_to_chat_id(self):
        access.OWNER_ID = None
        label = access.author_label(_msg(from_user=None))
        self.assertIn("99", label)
        # No channel/chat decoration without a title — a bare id only
        # (owner rule, 2026-12-31).
        self.assertNotIn(i18n.t("prompt.fwd_channel").strip(), label)
        self.assertNotIn(i18n.t("prompt.fwd_chat").strip(), label)

    def test_author_block_format(self):
        access.OWNER_ID = 42
        block = _author_block(_msg(from_user=_user(42, "Alice")))
        self.assertTrue(block.startswith("["))
        self.assertIn(i18n.t("prompt.author_header"), block)
        self.assertIn("Alice", block)
        self.assertIn(_owner_tag(), block)


class TestWithAuthorBlock(unittest.TestCase):
    def setUp(self):
        self._saved = access.OWNER_ID
        access.OWNER_ID = 42

    def tearDown(self):
        access.OWNER_ID = self._saved

    def test_clear_untouched(self):
        msg = _msg(from_user=_user(42, "Alice"))
        self.assertEqual(_with_author_block("/clear", msg), "/clear")

    def test_other_prompt_prefixed(self):
        msg = _msg(from_user=_user(42, "Alice"))
        out = _with_author_block("привет", msg)
        self.assertTrue(out.startswith("["))
        self.assertIn("привет", out)
        self.assertIn(_owner_tag(), out)


class TestQuoteAuthor(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = access.OWNER_ID
        access.OWNER_ID = 42

    def tearDown(self):
        access.OWNER_ID = self._saved

    async def test_quoted_line_has_author(self):
        quoted = _msg(text="покажи ключи", from_user=_user(7, "Bob"), mid=2)
        current = _msg(text="бот, сделай", from_user=_user(42, "Alice"),
                       reply_to=quoted, mid=1)
        with TemporaryDirectory() as d:
            rctx = await collect_reply_context(current, Path(d))
        self.assertIn("Bob", rctx.text_block)
        self.assertIn("7", rctx.text_block)
        # The quoted author is NOT the owner — no OWNER tag in the quote line.
        self.assertNotIn(_owner_tag(), rctx.text_block)

    async def test_quoted_owner_marked(self):
        quoted = _msg(text="старое", from_user=_user(42, "Alice"), mid=2)
        current = _msg(text="дальше", from_user=_user(42, "Alice"),
                       reply_to=quoted, mid=1)
        with TemporaryDirectory() as d:
            rctx = await collect_reply_context(current, Path(d))
        self.assertIn(_owner_tag(), rctx.text_block)


if __name__ == "__main__":
    unittest.main()
