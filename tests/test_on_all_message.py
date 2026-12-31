"""Tests for the top-level message filter (on_all_message): routing + access."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from pocket_agent import handlers  # noqa: E402


def _msg(text=None, caption=None, photo=None, video=None, video_note=None,
         audio=None, voice=None, document=None, animation=None, sticker=None,
         poll=None, location=None, venue=None, contact=None, chat_id=99,
         outgoing=False, reply_to_message_id=None, forward_origin=None):
    m = SimpleNamespace(
        text=text, caption=caption,
        photo=photo, video=video, video_note=video_note, audio=audio, voice=voice,
        document=document, animation=animation, sticker=sticker,
        poll=poll, location=location, venue=venue, contact=contact,
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=1),
        outgoing=outgoing, reply_to_message_id=reply_to_message_id,
        forward_origin=forward_origin,
    )
    return m


class TestOnAllMessageRouting(unittest.TestCase):
    """Route the right incoming message to the right handler."""

    def _run(self, message, sandbox_msg=False, allowed=True, allowed_user=True,
             is_bot=False, has_attach=None, routed=None, **dispatch_mocks):
        with patch.object(handlers, "is_bot_message", return_value=is_bot), \
             patch.object(handlers, "_author", return_value=1), \
             patch.object(handlers, "_allowed", return_value=allowed), \
             patch.object(handlers, "_is_allowed_user", return_value=allowed_user), \
             patch.object(handlers, "_is_sandbox_message", return_value=sandbox_msg):
            mocks = {
                "on_sandbox": AsyncMock(return_value=None),
                "on_chat": AsyncMock(return_value=None),
                "on_photo": AsyncMock(return_value=None),
                "on_video": AsyncMock(return_value=None),
                "on_video_note": AsyncMock(return_value=None),
                "on_audio": AsyncMock(return_value=None),
                "on_document": AsyncMock(return_value=None),
                "on_sticker": AsyncMock(return_value=None),
                "on_command": AsyncMock(return_value=None),
                "_handle_textual_attach": AsyncMock(return_value=None),
                "_on_unknown_attach": AsyncMock(return_value=None),
            }
            mocks.update(dispatch_mocks)
            with patch.multiple(handlers, **{k: v for k, v in mocks.items()}):
                asyncio.run(handlers.on_all_message(None, message))
            if routed is not None:
                for name in routed:
                    mocks[name].assert_called_once()
        return mocks

    def test_bot_own_message_ignored(self):
        mocks = self._run(_msg(text="hi"), is_bot=True)
        for m in mocks.values():
            m.assert_not_called()

    def test_sandbox_mention_routes_to_on_sandbox(self):
        self._run(_msg(text="@helpbot"), sandbox_msg=True, routed=["on_sandbox"])

    def test_sandbox_mention_denied_user_ignored(self):
        mocks = self._run(_msg(text="@helpbot"), sandbox_msg=True, allowed_user=False)
        mocks["on_sandbox"].assert_not_called()

    def test_sandbox_forward_ignored(self):
        # A forwarded copy keeps someone else's original text ("@helpbot ...")
        # — the sandbox must not treat it as a fresh request when the original
        # author is not verifiably allowed.
        mocks = self._run(_msg(text="@helpbot hi", forward_origin=SimpleNamespace()),
                          sandbox_msg=True)
        mocks["on_sandbox"].assert_not_called()

    def test_sandbox_forward_from_allowed_author_runs(self):
        # A forwarded "@helpbot ..." whose ORIGINAL author is allowed runs —
        # same rule as the forwarded-command guard (owner rule, 2026-12-31).
        self._run(_msg(text="@helpbot повтори", forward_origin=SimpleNamespace()),
                  sandbox_msg=True,
                  _forward_author_allowed=Mock(return_value=True),
                  routed=["on_sandbox"])

    def test_sandbox_caption_trigger_on_forward_runs(self):
        # The sender added "@helpbot ..." as the CAPTION of a forwarded post —
        # the caption is their own addition, so the sandbox must run even
        # though the message is a forward (owner rule, 2026-12-31).
        msg = _msg(caption="@helpbot доделай", photo=SimpleNamespace(),
                   forward_origin=SimpleNamespace(
                       chat=SimpleNamespace(id=-100500, title="Лепра",
                                            type="channel")))
        with patch.object(handlers, "is_bot_message", return_value=False), \
             patch.object(handlers, "_author", return_value=1), \
             patch.object(handlers, "_allowed", return_value=True), \
             patch.object(handlers, "_is_allowed_user", return_value=True), \
             patch.object(handlers, "_is_sandbox_message",
                          side_effect=lambda t: bool(t)
                          and t.startswith("@helpbot")), \
             patch.object(handlers, "on_sandbox", AsyncMock()) as sb, \
             patch.object(handlers, "on_photo", AsyncMock()) as ph:
            asyncio.run(handlers.on_all_message(None, msg))
        sb.assert_called_once()
        ph.assert_not_called()

    def test_regular_forward_still_routes_to_chat(self):
        # The sandbox skip must not leak into normal mode: a forwarded plain
        # message is still a request for the agent.
        self._run(_msg(text="hi", forward_origin=SimpleNamespace()),
                  sandbox_msg=False, routed=["on_chat"])

    def test_photo_routes(self):
        self._run(_msg(photo=SimpleNamespace()), routed=["on_photo"])

    def test_video_routes(self):
        self._run(_msg(video=SimpleNamespace()), routed=["on_video"])

    def test_video_note_routes(self):
        self._run(_msg(video_note=SimpleNamespace()), routed=["on_video_note"])

    def test_sticker_routes(self):
        self._run(_msg(sticker=SimpleNamespace()), routed=["on_sticker"])

    def test_audio_routes(self):
        self._run(_msg(audio=SimpleNamespace()), routed=["on_audio"])

    def test_document_routes(self):
        self._run(_msg(document=SimpleNamespace()), routed=["on_document"])

    def test_clear_routes_to_on_chat(self):
        self._run(_msg(text="/clear"), routed=["on_chat"])

    def test_clear_all_routes_to_on_command(self):
        # "/clear all" is a bot command (root-wide reset, no agent call),
        # not a prompt for the agent.
        mocks = self._run(_msg(text="/clear all"), routed=["on_command"])
        mocks["on_chat"].assert_not_called()

    def test_clear_attach_not_clashing(self):
        # "/clearattach" starts with "/clear" — it must stay a command,
        # never reach on_chat as a prompt.
        mocks = self._run(_msg(text="/clearattach"), routed=["on_command"])
        mocks["on_chat"].assert_not_called()


class TestForwardedCommandGuard(unittest.TestCase):
    """A forwarded command was typed by someone else — only commands typed
    directly by an allowed account may run (owner rule, 2026-12-31)."""

    def _run(self, message, forward_allowed):
        reply_mock = AsyncMock(return_value=None)
        fwd_mock = patch.object(handlers, "_forward_author_allowed",
                                return_value=forward_allowed)
        with fwd_mock, patch.object(handlers, "_reply", reply_mock):
            mocks = TestOnAllMessageRouting()._run(message)
        return mocks, reply_mock

    def test_forwarded_command_from_stranger_hinted_not_executed(self):
        mocks, reply_mock = self._run(
            _msg(text="/kill", forward_origin=SimpleNamespace()), False)
        mocks["on_command"].assert_not_called()
        mocks["on_chat"].assert_not_called()
        reply_mock.assert_called_once()

    def test_forwarded_command_from_allowed_author_executes(self):
        mocks, reply_mock = self._run(
            _msg(text="/kill", forward_origin=SimpleNamespace()), True)
        mocks["on_command"].assert_called_once()
        reply_mock.assert_not_called()

    def test_forwarded_clear_all_from_stranger_hinted(self):
        mocks, reply_mock = self._run(
            _msg(text="/clear all", forward_origin=SimpleNamespace()), False)
        mocks["on_command"].assert_not_called()
        mocks["on_chat"].assert_not_called()
        reply_mock.assert_called_once()

    def test_forwarded_plain_text_still_reaches_chat(self):
        # The guard blocks the COMMAND route only — a forwarded plain message
        # is still a request for the agent.
        mocks, reply_mock = self._run(
            _msg(text="привет", forward_origin=SimpleNamespace()), False)
        mocks["on_chat"].assert_called_once()
        mocks["on_command"].assert_not_called()
        reply_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()