"""DM notifications about the asynchronous agent runs.

The userbot replies from the owner's OWN account (every send carries the 🤖
marker); Telegram does not push a notification for your own account's
messages — a finished run lands silently. A second, ordinary bot account
(config.NOTIFY_BOT_TOKEN) duplicates the run result into the PRIVATE CHAT OF
THE REQUESTER: bot messages DO notify, so the person who asked sees the
answer without watching the chat.

Design rules:
- RECIPIENT = the requester (the author of the triggering message), never the
  service owner — each user gets a notification only about their own runs.
  The requester must have pressed /start to the notification bot once,
  otherwise Telegram answers PEER_ID_INVALID — warned once per user.
- ASYNCHRONOUS RUNS ONLY: handlers._run_and_reply fires this exactly once per
  agent run (in its finally block). Command replies (/list, /status, ...),
  hints and the "Thinking..." indicator are synchronous or transient — they
  stay silent.
- SEND-ONLY: no handlers are registered on the notification client.
- BEST EFFORT: a failed or hung notification never breaks the run and never
  delays the shutdown (the caller awaits it in a finally block; the wait_for
  below bounds a hung MTProto send).
"""

import asyncio
import logging
from pathlib import Path

from . import i18n
from .log import log_line
from .reply import _send_attachment, _split_text

logger = logging.getLogger("pocket_agent")

# A hung notification must not delay the run's shutdown steps. Same pattern as
# the busy indicator's wait_for.
_NOTIFY_TIMEOUT = 15

# File uploads are slower than text (large files through a proxy take minutes);
# each file gets its own generous bound, so one hung upload cannot swallow the
# whole notification nor block the remaining files.
_FILE_TIMEOUT = 120

_CLIENT = None               # the notification bot's kurigram Client (None = off)
_PEER_WARNED_USERS: set = set()  # PEER_ID_INVALID is reported once per user


def set_client(app) -> None:
    """Register the started notification bot (called from client.main())."""
    global _CLIENT
    _CLIENT = app


def client_ready() -> bool:
    return _CLIENT is not None


def _chat_label(message) -> str:
    chat = message.chat
    return (getattr(chat, "title", None)
            or getattr(chat, "first_name", None)
            or str(chat.id))


def _message_link(message, sent) -> str:
    """A t.me/c link to the sent message — supergroups (-100 chats) only."""
    chat_id = getattr(message.chat, "id", None)
    if sent is None or chat_id is None:
        return ""
    s = str(chat_id)
    if not s.startswith("-100"):
        return ""
    return f"https://t.me/c/{s[4:]}/{sent.id}"


def _requester_id(message):
    """The author of the triggering message — the notification recipient."""
    user = getattr(message, "from_user", None)
    return getattr(user, "id", None)


def build_body(message, text: str, attach_paths=(), sent=None) -> str:
    """Assemble the notification: header + link + the answer + file list."""
    parts = [i18n.t("notify.header", chat=_chat_label(message))]
    link = _message_link(message, sent)
    if link:
        parts.append(link)
    if text and text.strip():
        parts.append(text.strip())
    if attach_paths:
        names = ", ".join(Path(p).name for p in attach_paths)
        parts.append(i18n.t("notify.attachments", names=names))
    return "\n\n".join(parts)


async def _send_chunks(body: str, recipient: int) -> None:
    for chunk in _split_text(body):
        if chunk:
            await _CLIENT.send_message(recipient, chunk)


def _report_failure(user_id, e: Exception) -> None:
    s = str(e)
    if "PEER_ID_INVALID" in s:
        # The bot cannot open a DM with a user who never pressed /start.
        # Once per user — a per-message warning would be noise.
        if user_id not in _PEER_WARNED_USERS:
            _PEER_WARNED_USERS.add(user_id)
            log_line(i18n.t("notify.peer_invalid"))
        return
    logger.warning("DM notification to user %s failed: %s", user_id, s[:200])


async def _send_files(message, recipient: int, attach_paths) -> None:
    """Deliver the run's files themselves to the requester's DM (owner spec).

    The paths arrive already resolved to existing absolute paths (handlers
    built the payload before any cleanup could remove them); the existence is
    re-checked here so the module never trusts its caller. Each file goes
    through the shared _send_attachment — the same kind detection, retries and
    🤖 caption the chat delivery uses — targeting the requester instead of the
    chat. Best effort: a failing file never breaks the others or the run.
    """
    for p in attach_paths or []:
        if not Path(p).is_file():
            continue
        try:
            await asyncio.wait_for(
                _send_attachment(_CLIENT, message, p, chat_id=recipient),
                timeout=_FILE_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("DM notification file %s timed out", p)
        except Exception as e:
            logger.warning("DM notification file %s failed: %s", p, str(e)[:200])


async def notify_run(message, text: str, attach_paths=(), sent=None) -> None:
    """Send the run result to the requester's DM. Best effort: never raises."""
    if _CLIENT is None:
        return
    recipient = _requester_id(message)
    if recipient is None:
        # A message without a visible author (e.g. a channel post) — no one to
        # notify.
        return
    body = build_body(message, text, attach_paths, sent)
    peer_invalid = False
    try:
        await asyncio.wait_for(_send_chunks(body, recipient),
                               timeout=_NOTIFY_TIMEOUT)
    except Exception as e:
        _report_failure(recipient, e)
        peer_invalid = "PEER_ID_INVALID" in str(e)
    if not peer_invalid:
        # The files themselves, not just their names — but not when the DM is
        # unreachable anyway (PEER_ID_INVALID): every upload would fail too.
        await _send_files(message, recipient, attach_paths)