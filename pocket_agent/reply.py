"""Sending bot messages: unified format + retries on transient Telegram errors."""

import json
import logging
import re
import subprocess
import time
from contextvars import ContextVar
from pathlib import Path

from pyrogram.types import Message

from . import config, i18n
from .retry import _run_with_retry

logger = logging.getLogger("pocket_agent")

# Telegram caps one message at 4096 chars. Keep a margin and split on paragraph
# boundaries so we don't cut a thought mid-sentence.
_MSG_LIMIT = 4000

# Visual marker on every bot send — a prefix on text replies, a caption on
# attachment files — so the owner never mistakes a bot answer for a human's.
_BOT_EMOJI = "🤖"

# Ids of messages the bot has sent (as replies or attachments), with the send
# time, used by the anti-loop filter (on_all_message): an incoming outgoing
# message whose id is here is the bot's own answer — not a request from the owner
# (who shares the same account in a userbot), so we must not process it.
# Key: (namespace, chat_id, message_id) — Telegram message ids are unique PER
# CHAT, so a bare id would let chat A's bot message match chat B's incoming
# message and silently swallow it; the namespace (the receiving client's
# identity) separates the two bot accounts of one installation — the notify
# bot's private chat carries the same chat id as the user's Saved Messages, so
# without it a notify-DM message could match a userbot register entry.
# A TTL discards stale keys so the dict doesn't grow forever.
_BOT_SENT: "dict[tuple, float]" = {}
_SENT_TTL = 3600.0  # drop ids older than an hour


def _msg_key(message) -> "tuple | None":
    """(client namespace, chat_id, message_id) — None when an id is missing."""
    mid = getattr(message, "id", None)
    cid = getattr(getattr(message, "chat", None), "id", None)
    if mid is None or cid is None:
        return None
    client = getattr(message, "_client", None)
    ns = id(client) if client is not None else 0
    return (ns, cid, mid)


def register_sent(message: Message) -> None:
    """Remember the id of a message the bot just sent (for the anti-loop filter)."""
    key = _msg_key(message)
    if key is not None:
        _prune_sent()
        _BOT_SENT[key] = time.time()


def _prune_sent() -> None:
    """Drop ids older than _SENT_TTL (called on each register, keeps the dict small)."""
    now = time.time()
    stale = [k for k, ts in _BOT_SENT.items() if now - ts > _SENT_TTL]
    for k in stale:
        _BOT_SENT.pop(k, None)


def is_bot_message(message: Message) -> bool:
    """Whether a message was sent by a bot of this installation (its key is in the register)."""
    return _msg_key(message) in _BOT_SENT


# Duplicate-delivery guard: Telegram may redeliver the same update after a
# reconnect (the client's ack never reached the server), and processing the
# message twice would mean two agent runs and two answers. Key: the namespaced
# _msg_key (see above) — message ids are unique per chat, and the namespace
# separates the userbot's chats from the notify bot's DM (same chat id).
_SEEN_INCOMING: "dict[tuple, float]" = {}


def mark_seen(message: Message) -> bool:
    """Remember an incoming message id; True when it was already seen before
    (a redelivery — the caller should skip the message)."""
    key = _msg_key(message)
    if key is None:
        return False
    now = time.time()
    if key in _SEEN_INCOMING:
        return True
    stale = [k for k, ts in _SEEN_INCOMING.items() if now - ts > _SENT_TTL]
    for k in stale:
        _SEEN_INCOMING.pop(k, None)
    _SEEN_INCOMING[key] = now
    return False


# The active working directory for path masking, set per-message by the handlers
# so every send (reply/attachment/error) hides this real path even when a call
# site doesn't pass `cwd` explicitly. A ContextVar scopes it to the message being
# handled so it never leaks into the next one.
_active_cwd: ContextVar[str] = ContextVar("active_cwd", default="")


def set_active_cwd(path: str) -> None:
    """Remember the working dir to mask in all sends while handling this message."""
    _active_cwd.set(path or "")


# Working directory of the current the agent run (a project or a sandbox project).
# A send helper hides the absolute path of that working dir when it appears in a
# message, so the user's home path never leaks into replies. `show_name` keeps
# just the project's name (for /status, /help); otherwise the path is dropped to
# "/". Both "<cwd>/..." and "<cwd>" at a fragment boundary are matched.
def _mask_roots() -> list[str]:
    """The broader filesystem roots also hidden in outbound messages.

    Besides the active working dir, a real home/projects/sandbox root must never
    leak: a path under one of them is shown relative to it (leading slash kept),
    so "/home/user/projects/wb/test/file" reads as "/wb/test/file". This covers
    paths outside the active project too.
    """
    out = []
    for r in (config.PROJECTS_ROOT, config.SANDBOX_ROOT, Path.home()):
        s = str(r)
        if s and s not in out:
            out.append(s)
    return out


def _mask_cwd(text: str, cwd: str, show_name: bool = False) -> str:
    """Hide the real filesystem prefix of a path, keeping only the project.

    cwd — the current working directory (a project or a sandbox project). A path
    that starts with "cwd/" is shown from the working dir: ".../helper/.pocket_agent_attach/a.ogg"
    -> "/.pocket_agent_attach/a.ogg"; with show_name it keeps the project name,
    -> "/helper/.pocket_agent_attach/a.ogg". The exact "cwd" value is matched both
    with a trailing "/" and at a fragment boundary (end of string, before a
    space/./newline), so a path at the end of a line is hidden too. The broader
    roots (projects/sandbox/home) are also replaced so no real path leaks.
    """
    if not cwd:
        return text
    root = str(cwd)
    # The replacement for "<cwd>": "/" hides the whole path; "/<name>" keeps the
    # project's name (for /status, /help).
    bare = f"/{Path(root).name}" if show_name else "/"
    # "<cwd>/X" -> "<bare>/X": a path under the working dir is shown from the dir
    # (or from the project name when show_name is set).
    under = bare + "/" if show_name else "/"
    text = re.sub(re.escape(root + "/"), under, text)
    text = re.sub(re.escape(root) + r"(?=$|[\s.\n])", bare, text)
    # Mask the broader roots (projects/sandbox/home): show a path relative to it.
    for r in _mask_roots():
        if not r or r == root:
            continue
        text = re.sub(re.escape(r + "/"), "/", text)
        text = re.sub(re.escape(r) + r"(?=$|[\s.\n])", "/", text)
    return text


async def _reply(message: Message, text: str, cwd: str = "", show_name: bool = False,
                  reply_markup=None):
    """Send a message with the bot's 🤖-prefix, the common shape of all replies."""
    # If no cwd is passed, mask the active working dir of the message being
    # handled (set via set_active_cwd) — so every send hides the real path.
    if not cwd:
        cwd = _active_cwd.get()
    if cwd:
        text = _mask_cwd(text, cwd, show_name)
    # reply_markup is passed only when set — keeps the call shape of every
    # existing caller (and its test doubles) untouched.
    if reply_markup is not None:
        sent = await message.reply_text(f"{_BOT_EMOJI} {text}", reply_markup=reply_markup)
    else:
        sent = await message.reply_text(f"{_BOT_EMOJI} {text}")
    register_sent(sent)
    return sent


def _split_text(text: str) -> list[str]:
    """Split long text into chunks ≤ _MSG_LIMIT, preferring paragraph boundaries."""
    text = text.strip()
    if len(text) <= _MSG_LIMIT:
        return [text]
    chunks = []
    while len(text) > _MSG_LIMIT:
        cut = text[: _MSG_LIMIT]
        split_at = max(cut.rfind("\n"), cut.rfind(" "))
        if split_at <= 0:
            split_at = _MSG_LIMIT
        chunks.append(text[:split_at].strip())
        text = text[split_at:].strip()
    if text:
        chunks.append(text)
    return chunks


async def _send_split(message: Message, text: str, attempts: int | None = None, delay: float | None = None, cwd: str = ""):
    """Send text, splitting into several messages when it exceeds Telegram's limit.

    Used when the agent's answer is longer than the Telegram limit: instead of
    truncating, the full text is delivered in chunks.

    Returns the FIRST sent message (or None if every attempt failed) — the
    notification link points at it.
    """
    first = None
    for chunk in _split_text(text):
        sent = await _send_with_retry(message, chunk, attempts, delay, cwd)
        if first is None and sent is not None:
            first = sent
    return first


async def _send_with_retry(message: Message, text: str, attempts: int | None = None, delay: float | None = None, cwd: str = ""):
    """Send a reply, retrying on transient Telegram errors.

    Telegram sometimes answers with a data-center internal error
    (e.g. [500 INTERDC_X_CALL_ERROR] — an inter-DC call in chats outside the
    main DC when running through an MTProto proxy). Then `reply_text` raises and
    the result is lost. Here we use the shared retry mechanism with short pauses
    (seconds). If every attempt fails we return None (rather than raise), so the
    rest of the handling is not broken.
    """
    return await _run_with_retry(
        lambda: _reply(message, text, cwd),
        limit=attempts if attempts is not None else config.MESSAGE_RETRY_LIMIT,
        base_delay=delay if delay is not None else config.MESSAGE_RETRY_DELAY,
        # Sending is a transient error, so the pause stays constant (multiplier 1)
        # rather than growing; otherwise the reply would stall longer than needed.
        multiplier=1.0,
        max_delay=config.MESSAGE_RETRY_DELAY,
    )


# Extension → send method in Telegram. The 'document' fallback covers everything
# else (PDF, archives, spreadsheets, ...).
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
# Telegram's voice message accepts only OGG/Opus — the rest of the audio is sent
# as a regular audio (music) file.
_VOICE_EXT = {".ogg", ".opus"}
_AUDIO_EXT = {".mp3", ".m4a", ".wav", ".flac"}


def _attachment_kind(path: str) -> str:
    """The send kind for a file by extension: 'photo', 'video', 'voice', 'audio', 'document'."""
    ext = Path(path).suffix.lower()
    if ext in _IMAGE_EXT:
        return "photo"
    if ext in _VIDEO_EXT:
        return "video"
    if ext in _VOICE_EXT:
        return "voice"
    if ext in _AUDIO_EXT:
        return "audio"
    return "document"


# Telegram video-note limits: a square video, at most 60 seconds, at most 10 MB,
# and at most 640 px per side — Telegram stores wider uploads but every client
# shows them as "unsupported".
_VIDEO_NOTE_MAX_BYTES = 10 * 1024 * 1024
_VIDEO_NOTE_MAX_SECONDS = 60
_VIDEO_NOTE_MAX_SIDE = 640


def _probe_video_note(path) -> tuple[bool, int, int, str]:
    """Check a video file against the Telegram video-note limits.

    Returns (compatible, duration_sec, side_px, pix_fmt). Any failure — missing
    ffprobe, unreadable metadata, non-square, too long, too big — gives
    (False, 0, 0, "") so the caller keeps the regular-video path.
    """
    p = Path(path)
    try:
        if p.stat().st_size > _VIDEO_NOTE_MAX_BYTES:
            return False, 0, 0, ""
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,pix_fmt:format=duration",
             "-of", "json", str(p)],
            capture_output=True, text=True, timeout=10, check=True,
        )
        meta = json.loads(out.stdout)
        stream = meta["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
        pix_fmt = str(stream.get("pix_fmt") or "")
        duration = float((meta.get("format") or {}).get("duration") or 0)
        if width == height and 0 < duration <= _VIDEO_NOTE_MAX_SECONDS:
            return True, int(duration), width, pix_fmt
        return False, 0, 0, ""
    except Exception:
        return False, 0, 0, ""


def _video_note_side(side: int) -> int:
    """Video-note diameter to send: at most 640 px, even (yuv420p needs it)."""
    s = min(side, _VIDEO_NOTE_MAX_SIDE)
    return s - 1 if s % 2 else s


def _transcode_video_note(path, side: int) -> str | None:
    """Re-encode a square mp4 into Telegram-safe video-note form: scaled down
    to `side` px, yuv420p/libx264. Returns the temp file path, or None when
    ffmpeg is missing or the encode fails — the caller keeps the video path.
    """
    src = Path(path)
    s = _video_note_side(side)
    dst = src.with_name(f"{src.stem}_vn{s}.mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src),
           "-vf", f"scale={s}:{s}", "-pix_fmt", "yuv420p",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
           str(dst)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120, check=True)
        if dst.stat().st_size > _VIDEO_NOTE_MAX_BYTES:
            dst.unlink(missing_ok=True)
            return None
        return str(dst)
    except Exception as e:
        logger.warning("video-note transcode failed for %s: %r", path, e)
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        return None


async def _send_attachment(client, message: Message, path, chat_id=None):
    """Send a result file back to Telegram, choosing the method by extension.

    Uses the same retry mechanism as text (transient Telegram errors). Returns
    None on success; on an unrecoverable error returns an error string (so the
    caller can inform the user without breaking the rest of the handling).

    _run_with_retry returns the sent Message on success, or None when every
    attempt failed — so we map it to (success -> None, failure -> error text).

    chat_id overrides the send target — the DM notification reuses this whole
    mechanism to deliver the same file into the requester's private chat.
    Without it the file goes to message.chat.
    """
    kind = _attachment_kind(str(path))
    note_meta: tuple[int, int] | None = None
    send_path = path
    if kind == "video":
        # A square mp4 that fits the video-note limits goes out as a round
        # video note — the shape users expect when they ask for a circle video.
        ok, dur, side, pix_fmt = _probe_video_note(path)
        if ok:
            if side > _VIDEO_NOTE_MAX_SIDE or (pix_fmt and pix_fmt != "yuv420p"):
                # Telegram stores a wider or non-yuv420p square but every client
                # shows it as "unsupported" — re-encode into a safe square.
                fixed = _transcode_video_note(path, side)
                if fixed:
                    send_path = fixed
                    kind = "video_note"
                    note_meta = (dur, _video_note_side(side))
                else:
                    logger.warning(
                        "video-note transcode unavailable, sending %s as regular video",
                        path)
            else:
                kind = "video_note"
                note_meta = (dur, side)
    last_err: Exception | None = None

    async def _once():
        nonlocal last_err
        try:
            return await _send_attachment_once(client, message, send_path, kind,
                                                note_meta, chat_id=chat_id)
        except Exception as e:  # keep the real reason for the failure report
            last_err = e
            raise

    try:
        sent = await _run_with_retry(
            _once,
            limit=config.MESSAGE_RETRY_LIMIT,
            base_delay=config.MESSAGE_RETRY_DELAY,
            multiplier=1.0,
            max_delay=config.MESSAGE_RETRY_DELAY,
        )
    finally:
        if str(send_path) != str(path):
            try:
                Path(send_path).unlink(missing_ok=True)
            except Exception:
                pass
    if sent is None:  # every attempt failed
        logger.warning("Attachment %s (kind=%s) failed to send: %r", send_path, kind, last_err)
        return i18n.t("handlers.attachment_send_failed")
    return None


async def _send_attachment_once(client, message: Message, path, kind: str,
                                 note_meta: tuple[int, int] | None = None,
                                 chat_id=None):
    """The actual Pyrogram send for one attachment. Raises on error (retried).

    Every send carries the _BOT_EMOJI caption — the same marker text replies
    get, so a file sent by the bot is never mistaken for a human's. Exception:
    a video note has NO caption field in Telegram, so its marker lives in the
    text reply that accompanies it.

    chat_id overrides the target chat (the DM notification); without it the
    file goes to message.chat.
    """
    if chat_id is None:
        chat_id = message.chat.id
    if kind == "photo":
        sent = await client.send_photo(chat_id, str(path), caption=_BOT_EMOJI)
    elif kind == "video":
        sent = await client.send_video(chat_id, str(path), caption=_BOT_EMOJI)
    elif kind == "video_note":
        dur, side = note_meta or (0, 0)
        try:
            sent = await client.send_video_note(
                chat_id, str(path), duration=dur, length=side or 1)
        except Exception as e:
            # The probe can miss limits Telegram enforces at upload time
            # (codec rejection, FilePartMissing) — deliver the file as a
            # regular video instead of losing it.
            logger.warning("video_note send failed (%r), falling back to video", e)
            sent = await client.send_video(chat_id, str(path), caption=_BOT_EMOJI)
    elif kind == "voice":
        try:
            sent = await client.send_voice(chat_id, str(path), caption=_BOT_EMOJI)
        except Exception as e:
            # Two rejections seen on 2027-01-02 (notify-bot DM): the same
            # .ogg was refused as voice AND as document, but accepted as
            # audio — voice privacy gates the voice message TYPE only.
            # Fallback chain: audio (a different message type, verified to
            # pass), then a plain document as last resort.
            logger.warning("voice send failed (%r), falling back to audio", e)
            try:
                sent = await client.send_audio(chat_id, str(path), caption=_BOT_EMOJI)
            except Exception as e2:
                logger.warning("audio send failed (%r), falling back to document", e2)
                sent = await client.send_document(
                    chat_id, str(path), caption=_BOT_EMOJI)
    elif kind == "audio":
        sent = await client.send_audio(chat_id, str(path), caption=_BOT_EMOJI)
    else:
        sent = await client.send_document(chat_id, str(path), caption=_BOT_EMOJI)
    register_sent(sent)
    return sent