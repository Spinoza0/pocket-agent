"""Telegram message handlers: sandbox, attachments, regular chat, launching the agent.

The central "orchestrator" tying together project work (commands), attachments
(attachment), the sandbox (sandbox) and agent launch (runner/sessions).
"""

import asyncio
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from pyrogram.enums import ChatType
from pyrogram.types import Message

from . import config, i18n, notify

logger = logging.getLogger("pocket_agent")
from .runner import run_agent
from .sessions import in_notify_context, session_key, set_notify_context, store
from .access import _allowed, _author, _forward_author_allowed, _is_allowed_user, author_label
from .process import (
    _active_tasks,
    _bot_proc_pids,
    _start_bg,
    _chat_run_tasks,
    register_run,
    unregister_run,
    current_run_gen,
    fmt_dur,
)
from .retry import _retry_backoff_delay, _run_with_retry, download_media_with_retry
from .commands import _clear_attach, on_command, _delete_watch_msg
from .backends import describe_event
from .attach import (
    _delete_path,
    _has_any_attach,
    _attach_ext,
    _attach_type_name,
    _sniff_image_ext,
    _textual_attach_prompt,
)
from .reply import _reply, _send_attachment, _send_split, _send_with_retry, is_bot_message, mark_seen, set_active_cwd
from .runner import extract_file_markers
from .sandbox import _is_forward, _is_sandbox_message, _strip_sandbox_prefix
from .errors import _is_model_unavailable, _is_run_error
from .reply_context import collect_reply_context

# One lock per chat key: two messages in the same chat run the agent
# sequentially. In parallel they would resume the chat's single session and
# merge — one answer for both messages, the first question unanswered.
# Different chats stay parallel (separate locks). Chats are few — no pruning.
_chat_locks: dict[str, asyncio.Lock] = {}


def _chat_lock(chat_key: str) -> asyncio.Lock:
    lock = _chat_locks.get(chat_key)
    if lock is None:
        lock = asyncio.Lock()
        _chat_locks[chat_key] = lock
    return lock


# Active-run counter per chat (owner spec, 2027-01-01). The indicator text
# must reflect the REAL queue: the old check (lock.locked()) ran an instant
# BEFORE lock.acquire(), so two messages arriving in one second both saw a
# free lock and both got "Думаю..." (issue 01.01.2027 03:08:41). The bump is
# synchronous and happens BEFORE the indicator send — no await between the
# bump and the read, so the check cannot race — and the drop runs on every
# exit path of the run.
_chat_run_depth: dict[str, int] = {}


def _depth_bump(chat_key: str) -> int:
    """Count one run for the chat; return the new depth (sync, race-free)."""
    d = _chat_run_depth.get(chat_key, 0) + 1
    _chat_run_depth[chat_key] = d
    return d


def _depth_drop(chat_key: str) -> None:
    """Remove one run from the chat counter (never goes below zero)."""
    d = _chat_run_depth.get(chat_key, 0)
    if d <= 1:
        _chat_run_depth.pop(chat_key, None)
    else:
        _chat_run_depth[chat_key] = d - 1


def _busy_text(depth: int) -> str:
    """Indicator text for a run at the given queue depth: queued behind
    another run, or thinking."""
    return i18n.t("handlers.queued") if depth > 1 else i18n.t("handlers.busy")


# Fixed buffering window (owner spec, 2027-01-01): messages arriving in the
# same chat within this window are merged into ONE prompt and get ONE agent
# run with ONE indicator. N sequential runs could invert arrival order (issue
# 01.01.2027 03:08:41: a forward was answered before the question that
# referenced it, against the wrong session). Extended the same day after the
# sticker+question incident (01.01.2027 12:15 MSK): an attachment bypassed
# the window, answered in its own run, and the question sent together with
# it landed in a second run behind the chat lock. Hard-coded like
# reply_context.MAX_QUOTE_DEPTH — a guard, not a setting.
MESSAGE_BUFFER_WINDOW_SECONDS = 1.5

# Per-chat pending packages: [(message, text, st, project_root, sandbox,
# attach)] in arrival order; attach is None (plain text) or
# (kind, ext, sniff_ext) for an attachment — downloaded at flush time.
# The first message starts the window and its flush task; later messages
# join the package but never extend the wait (fixed window, not sliding).
_chat_buffers: dict[str, list] = {}


def _message_time(message) -> str:
    """HH:MM:SS of a message in local time — for the package block headers."""
    d = getattr(message, "date", None)
    if d is None:
        return ""
    if isinstance(d, (int, float)):
        d = datetime.fromtimestamp(d)
    elif hasattr(d, "astimezone"):
        d = d.astimezone()
    return d.strftime("%H:%M:%S")


def _merge_package(package: list, file_refs=None) -> str:
    """Merge a buffered package into one prompt.

    One message — its text unchanged: a lone message must not gain block
    markup. Several — one block per message in arrival order:

        [<header: N, author, time>]
        <text>
        [<attachment ref line, when the message carried a file>]

    The header tells the agent whose words are whose and which came first
    (owner spec format, mirroring the reply-context quote blocks). file_refs
    is a per-item list of ready prompt lines ("📎 <kind>: @<path>") for the
    attachments downloaded at flush time — they tie each file to its message.
    """
    if len(package) == 1:
        return package[0][1]
    blocks = []
    for n, (message, text, _st, _root, _sandbox, _attach) in enumerate(package, 1):
        header = i18n.t("prompt.message_header", n=n,
                         author=author_label(message),
                         time=_message_time(message))
        body = text.strip()
        ref = file_refs[n - 1] if file_refs else None
        if ref:
            body = f"{body}\n{ref}" if body else ref
        blocks.append(f"{header}\n{body}")
    return "\n\n".join(blocks)


def _enqueue_for_window(client, chat_key: str, message, text: str,
                         st, project_root: str, sandbox: bool, attach=None):
    """Buffer a message for the fixed window; the first message starts it.

    The flush task is registered in _chat_run_tasks so /stop's pre-launch
    path cancels a package that has not launched yet. The launch itself
    reuses the st/project_root validated at buffer time — a re-entry into
    on_chat would re-buffer and loop.

    attach — None for plain text, or (kind, ext, sniff_ext) for an
    attachment: the download happens at flush time, after the package
    indicator is out.
    """
    package = _chat_buffers.setdefault(chat_key, [])
    package.append((message, text, st, project_root, sandbox, attach))
    if len(package) > 1:
        return
    task = _start_bg(_flush_chat_buffer(client, chat_key, sandbox))
    if task is None:
        return  # tests stub _start_bg without a task — nothing to track
    tasks = _chat_run_tasks.setdefault(chat_key, [])
    tasks.append(task)

    def _forget(t):
        try:
            tasks.remove(t)
        except ValueError:
            pass

    # Tests may replace _start_bg with a mock returning a plain coroutine —
    # only a real Task supports done callbacks (same guard as _launch_run).
    add_cb = getattr(task, "add_done_callback", None)
    if add_cb is not None:
        add_cb(_forget)


async def _flush_chat_buffer(client, chat_key: str, sandbox: bool):
    """Wait out the fixed window, then launch the chat's buffered package.

    A /stop landing during the window cancels this task and drops the
    package. The last message is the reply target: its reply context and
    author block ride along with the merged prompt.

    Attachments in the package are downloaded HERE — after the indicator is
    out (a large file takes minutes over MTProto and the user must see the
    bot is alive during it) and before the run. A failed download does not
    kill the package: the error is reported per file and the run proceeds
    with whatever survived (text included). When nothing survived and no
    text arrived, the errors go out and no run happens.
    """
    try:
        await asyncio.sleep(MESSAGE_BUFFER_WINDOW_SECONDS)
    except asyncio.CancelledError:
        # /stop cancelled the pending package — do not run it.
        _chat_buffers.pop(chat_key, None)
        raise
    package = _chat_buffers.pop(chat_key, None)
    if not package:
        return
    target, st, project_root = package[-1][0], package[-1][2], package[-1][3]
    # Bump BEFORE the send: no await between the bump and the read, so the
    # queue text cannot miss a run started in the same second (same pattern
    # as _run_and_reply). The drop happens in the finally below, or in the
    # run's finally once the run takes the package over.
    depth = _depth_bump(chat_key)
    busy = None
    busy_chat = None
    busy_msg_id = None
    handed_off = False
    try:
        busy = await _send_busy_indicator(target, _busy_text(depth))
        busy_chat = busy.chat.id if busy else None
        busy_msg_id = busy.id if busy else None
        paths, file_refs, errors = await _download_package(client, package)
        # Report every failed file — the run proceeds with whatever survived.
        for err in errors:
            await _reply(target, err)
        if not paths and not any((item[1] or "").strip() for item in package):
            # Nothing survived and nothing was said — no run.
            return
        _launch_run(client, target, st, _merge_package(package, file_refs),
                     paths, cwd=project_root, sandbox=sandbox, busy=busy)
        handed_off = True
    finally:
        if not handed_off:
            # Pre-launch failure or cancellation: remove the indicator and
            # the depth bump the run will never drop.
            try:
                await _delete_busy(client, busy_chat, busy_msg_id)
            except BaseException:
                pass
            _depth_drop(chat_key)


async def _download_package(client, package):
    """Download every attachment of a buffered package, in arrival order.

    Returns (paths, file_refs, errors): the downloaded file paths for the
    run, a per-item prompt line tying each file to its message block
    ("📎 <kind>: @<path>"), and the human failure messages. Files land in
    the project's .pocket_agent_attach so the @path is read by the agent
    (the attachment must be inside the process's cwd).
    """
    paths: list[Path] = []
    file_refs: list = [None] * len(package)
    errors: list = []
    if not any(item[5] for item in package):
        return paths, file_refs, errors
    attach_dir = Path(package[0][3]) / ".pocket_agent_attach"
    attach_dir.mkdir(parents=True, exist_ok=True)
    for n, item in enumerate(package):
        attach = item[5]
        if attach is None:
            continue
        kind, ext, sniff_ext = attach
        # Photos download with a neutral extension, then the real one is
        # detected by content and the file renamed — the Pyrogram photo
        # object carries no mime_type/file_name.
        download_ext = ".img" if sniff_ext else ext
        fname = f"pocket_agent_{kind}_{time.time_ns()}{download_ext}"
        attach_path = attach_dir / fname
        err = await download_media_with_retry(client, item[0], attach_path)
        if err:
            errors.append(i18n.t("handlers.download_fail", kind=kind, e=err))
            continue
        if sniff_ext:
            real_ext = _sniff_image_ext(attach_path)
            if real_ext != download_ext:
                renamed = attach_path.with_suffix(real_ext)
                try:
                    attach_path.rename(renamed)
                    attach_path = renamed
                except OSError:
                    pass  # couldn't rename — keep as downloaded
        paths.append(attach_path)
        file_refs[n] = f"📎 {kind}: @{attach_path}"
    return paths, file_refs, errors


async def _send_busy_indicator(message, text: str):
    """Send the "working" indicator with retries (like the answer itself).

    On an inter-DC error ([500 INTERDC_X_CALL_ERROR]) a few attempts are made;
    if ALL fail — return None and let the run continue anyway: no indicator is
    better than a blocked agent launch (chats outside the main DC).
    """
    async def _send():
        return await asyncio.wait_for(_reply(message, text), timeout=5)
    return await _run_with_retry(
        _send,
        limit=config.MESSAGE_RETRY_LIMIT,
        base_delay=config.MESSAGE_RETRY_DELAY,
        multiplier=1.0,
        max_delay=config.MESSAGE_RETRY_DELAY,
    )


async def _delete_busy(client, busy_chat, busy_msg_id):
    """Delete the "working" indicator; a no-op when there is nothing to delete.

    A short timeout: with an unavailable MTProto-proxy Pyrogram would otherwise
    retry "messages.DeleteMessages" forever and not let the work finish
    (Ctrl+C) and/or the task be cancelled.
    """
    if busy_chat is None or busy_msg_id is None:
        return
    try:
        await asyncio.wait_for(
            client.delete_messages(busy_chat, busy_msg_id), timeout=3
        )
    except Exception:
        pass


def _launch_run(client, message, st, prompt: str, image_paths, cwd, sandbox: bool = False, busy=None):
    """Launch _run_and_reply as a background task and track it per chat key
    (_chat_run_tasks) so /stop can cancel queued runs of the same chat.

    busy — the "working" indicator already sent by the buffered-package flush
    (_flush_chat_buffer) BEFORE its downloads; _run_and_reply reuses it
    instead of sending a second one.
    """
    chat_key = session_key(message.chat.id, sandbox)
    task = _start_bg(
        _run_and_reply(client, message, st, prompt, image_paths,
                        cwd=cwd, sandbox=sandbox, busy=busy)
    )
    tasks = _chat_run_tasks.setdefault(chat_key, [])
    tasks.append(task)

    def _forget(t):
        try:
            tasks.remove(t)
        except ValueError:
            pass

    # Tests may replace _start_bg with a mock returning a plain coroutine —
    # only a real Task supports done callbacks.
    add_cb = getattr(task, "add_done_callback", None)
    if add_cb is not None:
        add_cb(_forget)
    return task


async def on_sandbox(client, message: Message):
    """Handle a sandbox launch by SANDBOX_COMMAND: works in SANDBOX_ROOT regardless of chat.

    The message must start with the config.SANDBOX_COMMAND trigger (default
    '@helpbot'), then a space and a command/text (with or without an image). It
    works in ANY chat the bot is a member of, as long as the sender is an allowed
    user (ALLOWED_USERS). The chat restriction (ALLOWED_CHAT_IDS) is NOT applied
    to this trigger.

    The remainder after the trigger is processed like a regular bot message, but
    in the sandbox context (root SANDBOX_ROOT, separate project choice):
      - a command (/list /new /switch /status /kill ...) → on_command(sandbox=True)
      - /clear → on_chat(sandbox=True) (this is a prompt for the agent)
      - plain text / attachment → on_chat / on_photo|on_video|on_audio|on_document(sandbox=True).

    If after stripping the trigger and the whitespace an empty string is left and
    there's no attached image — the message is ignored (we send nothing).
    """
    user_id = _author(message)
    st = store.get(user_id)
    if not st:
        st = store.get_or_init(user_id)

    # The directory the sandbox works in: SANDBOX_ROOT or the default sandbox.
    try:
        config.SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
    except OSError:
        await _reply(message, i18n.t("handlers.sandbox_create_fail", path=config.SANDBOX_ROOT))
        return

    rest = _strip_sandbox_prefix(message.text or (message.caption or ""))
    has_attach = _has_any_attach(message)

    # Empty and no attachment — nothing to process, ignore silently.
    # A reply may still carry content (the quoted message's text/attachment), so
    # it's not empty: on_chat feeds that reply context to the agent.
    if not rest.strip() and not has_attach and getattr(message, "reply_to_message", None) is None:
        return

    # The remainder starts with '/' — it's a bot command (or /clear for the agent).
    # An attachment is irrelevant for a command. We work in the sandbox context (sandbox=True).
    if rest.strip().startswith("/"):
        parts = rest.strip().split()
        cmd = parts[0].lower()
        if cmd == "/clear" and not (len(parts) > 1 and parts[1].lower() == "all"):
            # /clear — not a bot command but a prompt for the agent (it resets
            # the context itself); "/clear all" — a bot command (root-wide
            # reset without an agent call), routed to on_command like the
            # regular mode does.
            await on_chat(client, message, rest.strip(), sandbox=True)
        else:
            await on_command(client, message, rest.strip(), sandbox=True)
        return

    # Plain text or attachment (photo/video/document): go to the agent in SANDBOX_ROOT.
    if has_attach:
        # Pass the stripped remainder as the caption (in caption it still has '@helpbot').
        g = getattr
        if g(message, "photo", None):
            await on_photo(client, message, sandbox=True, prompt_override=rest)
        elif g(message, "video", None):
            await on_video(client, message, sandbox=True, prompt_override=rest)
        elif g(message, "video_note", None):
            await on_video_note(client, message, sandbox=True, prompt_override=rest)
        elif g(message, "audio", None) or g(message, "voice", None):
            await on_audio(client, message, sandbox=True, prompt_override=rest)
        elif g(message, "document", None) or g(message, "animation", None):
            await on_document(client, message, sandbox=True, prompt_override=rest)
        elif g(message, "sticker", None):
            await on_sticker(client, message, sandbox=True, prompt_override=rest)
        elif g(message, "poll", None) or g(message, "location", None) \
                or g(message, "venue", None) or g(message, "contact", None):
            await _handle_textual_attach(client, message, sandbox=True)
        else:
            # Unknown attachment type under @helpbot — tell the user we can't.
            await _on_unknown_attach(client, message)
    else:
        await on_chat(client, message, rest, sandbox=True)


async def on_notify_message(client, message: Message):
    """The notify bot's private chat as a second input channel (owner spec,
    2027-01-02): a message typed into the notification bot's DM runs the agent
    exactly like a regular chat message.

    The answer comes back into the SAME chat for free — every reply goes
    through `message.reply_text`, and this message object belongs to the
    notify client, so the reply is sent BY the notify bot INTO that DM. The
    run gets its own session key ("<chat_id>:notify" — the notify chat id
    equals the user id, i.e. the Saved Messages key, without a marker the two
    channels would share one conversation) and NO 🔔 DM notification — the
    result already lands in the chat the requester is reading.

    Attachments are the full regular pipeline (owner reversed the
    text-only decision, 2027-01-02): `on_all_message` classifies them, the
    flush downloads them VIA THE NOTIFY CLIENT (`message.download` — the
    message carries its own client) into the project's attach folder, and
    the result files come back to the same DM. A voice rejected by the
    recipient's privacy (VOICE_MESSAGES_FORBIDDEN) falls back voice → audio
    → document inside `_send_attachment_once` (the same .ogg was refused as
    voice AND document but accepted as audio — voice privacy gates the voice
    message type only).
    """
    # NB: kurigram's Chat.type is an ENUM, not a string — comparing with
    # "private" would never match and would silently drop every message.
    # BOT is accepted too: both denote a private conversation (a chat whose
    # peer is a bot account); groups/supergroups/channels stay out.
    if message.chat.type not in (ChatType.PRIVATE, ChatType.BOT):
        return
    if getattr(message, "outgoing", False):
        return  # a message the notify bot itself sent — never a request
    if not _is_allowed_user(_author(message)):
        return  # silent: strangers get no answer and no noise
    set_notify_context(True)
    try:
        # chat_check=False: the chat id of a notify DM equals the user id, and
        # the user check above already passed — the same user-only restriction
        # semantics as the @helpbot sandbox route (ALLOWED_CHAT_IDS would
        # otherwise demand the user's id to be listed, which the Saved
        # Messages channel requires but the notify channel need not).
        await on_all_message(client, message, chat_check=False)
    finally:
        set_notify_context(False)


async def on_all_message(client, message: Message, chat_check: bool = True):
    """Filter for all messages: access check + command interception.

    The bot answers ONLY in a specific chat (from ALLOWED_CHAT_IDS) and only if
    the sender is an allowed user (ALLOWED_USERS). Everything else (other chats,
    foreign members) is silently ignored. chat_check=False — the caller has
    already restricted access by user only (the notify-bot DM route, the
    @helpbot sandbox route checks the chat itself).
    """
    # Ignore the bot's OWN messages: in a userbot the bot and the owner are the
    # same account, so the owner's replies also come as outgoing. The register of
    # sent ids (reply.register_sent) distinguishes the bot's own answers (busy,
    # the result, status) from the owner's genuine requests — only those get
    # ignored, so the bot never loops and the owner's replies are processed.
    if is_bot_message(message):
        return

    # Telegram may redeliver the same update after a reconnect — processing it
    # twice would mean two agent runs and two answers. Skip the duplicate.
    if mark_seen(message):
        return

    user_id = _author(message)
    # @helpbot works "in any chat" — we restrict ONLY by the allowed user, not by
    # the chat. Regular messages — via _allowed (user + chat).
    text = (message.text or "").strip()
    caption = (message.caption or "").strip()
    has_attach = _has_any_attach(message)
    if _is_sandbox_message(text) or (has_attach and _is_sandbox_message(caption)):
        if not _is_allowed_user(user_id):
            return
        # A forwarded TEXT copy keeps someone else's original trigger — run it
        # only when the original author is verifiably allowed (owner rule,
        # same check as the forwarded-command guard below). A trigger in the
        # CAPTION is the sender's own addition made during forwarding, so it
        # runs even on a forward (owner rule, 2026-12-31).
        if _is_forward(message) and _is_sandbox_message(text) \
                and not _forward_author_allowed(message):
            return
        await on_sandbox(client, message)
        return
    if chat_check and not _allowed(user_id, message.chat.id):
        return

    g = getattr
    if g(message, "photo", None):
        await on_photo(client, message)
        return
    if g(message, "video", None):
        await on_video(client, message)
        return
    if g(message, "video_note", None):
        # A video-note (circle) — treat as video.
        await on_video_note(client, message)
        return
    if g(message, "audio", None) or g(message, "voice", None):
        await on_audio(client, message)
        return
    if g(message, "document", None) or g(message, "animation", None):
        await on_document(client, message)
        return
    if g(message, "sticker", None):
        # A sticker — an image file, hand it to the agent.
        await on_sticker(client, message)
        return
    if g(message, "poll", None) or g(message, "location", None) \
            or g(message, "venue", None) or g(message, "contact", None):
        # Poll/geo/contact: no file, but there is data → a textual description for the agent.
        await _handle_textual_attach(client, message)
        return
    # Unknown/undetected attachment type — tell "can't process it".
    if _has_any_attach(message):
        await _on_unknown_attach(client, message)
        return
    # A forwarded command was written by someone else — only commands typed
    # directly by an allowed account may run (owner rule, 2026-12-31). Plain
    # forwards still go to the agent as text; only the command route is blocked.
    if text.startswith("/") and _is_forward(message) \
            and not _forward_author_allowed(message):
        await _reply(message, i18n.t("handlers.forwarded_command_hint"))
        return
    # /clear — not a bot command but a prompt for the agent (the agent handles it itself).
    # Therefore we send it to on_chat, not on_command.
    # IMPORTANT: compare EXACTLY (cmd == "/clear"), not startswith("/clear"),
    # otherwise it clashes with /clearattach (it also starts with /clear).
    # Exception: "/clear all" — a bot command (root-wide reset, no agent
    # call), routed to on_command like /clearattach all.
    parts = text.split()
    first = parts[0].lower() if parts else ""
    if first == "/clear":
        if len(parts) > 1 and parts[1].lower() == "all":
            await on_command(client, message, text)
        else:
            await on_chat(client, message, text)
        return
    if text.startswith("/"):
        await on_command(client, message, text)
        return
    if text:
        await on_chat(client, message, text)


async def on_chat(client, message: Message, text: str, sandbox: bool = False):
    """Regular message → launch the agent in the active project.

    We launch the agent as a BACKGROUND task (create_task), not wait for it here.
    Otherwise with workers=1 the handler holds a worker while the agent thinks
    (minutes), and all subsequent messages — incl. commands /help, /kill — queue
    up and are not processed. In the background commands run immediately.

    sandbox=True — the @helpbot context: we work in SANDBOX_ROOT (or the chosen
    sandbox project st.sandbox_project_root), not the regular project_root.
    """
    user_id = _author(message)
    st = store.get(user_id)
    if not st:
        await _reply(message, i18n.t("handlers.no_project"))
        return

    # A chosen project (regular or sandbox) is always required — we never fall
    # back to the projects/sandbox root as the working directory. That keeps the
    # result files inside a concrete project's .pocket_agent_attach (and lets
    # /clearattach find them) instead of landing loose in the root.
    project_root = st.get_active_root(sandbox)
    if not project_root:
        await _reply(message, i18n.t("handlers.no_project"))
        return
    # Mask the working dir in every send made while handling this message.
    set_active_cwd(project_root)

    # /clear — full reset: first clean the downloaded attachments, then send
    # /clear to the agent (it resets the session context itself). Otherwise files stay.
    if text.strip() and text.split()[0].lower() == "/clear":
        root = config.SANDBOX_ROOT if sandbox else config.PROJECTS_ROOT
        # silent: if there's no attachments folder — go on silently to the agent.
        await _clear_attach(message, project_root, sandbox=sandbox, root=str(root), silent=True)

    # Fixed-window buffering (owner spec, 2027-01-01): messages arriving in
    # this chat together become ONE prompt and ONE agent run with ONE
    # indicator; a lone message just waits out the window and runs unchanged.
    # The session is resolved inside _run_and_reply AFTER the chat lock, so
    # the package continues the session the previous run just created.
    _enqueue_for_window(client, session_key(message.chat.id, sandbox),
                         message, text, st, project_root, sandbox)


def _author_block(message: Message) -> str:
    """One-line identity header for the agent prompt: who is speaking now.

    The agent must know the sender (the owner account vs another allowed
    user) to apply owner-only rules. The id is included — names can collide.
    """
    return f"[{i18n.t('prompt.author_header')}: {author_label(message)}]"


def _with_author_block(prompt: str, message: Message) -> str:
    """Prepend the author block unless the prompt is the /clear command.

    /clear is matched exactly downstream (handlers and backends), so a
    prefix would break it — the command carries no identity need anyway.
    """
    if prompt.strip().lower() == "/clear":
        return prompt
    return _author_block(message) + "\n" + prompt


async def _run_and_reply(client, message, st, prompt: str, image_paths, resume_session_id=None, cwd=None, sandbox: bool = False, busy=None):
    """The common point: launch the agent + output the result.

    Before processing we send "working", remember its id, and when the agent has
    answered — delete "working" and send the reply. This signals the bot is alive,
    not hung. image_paths — temporary attachments (images) inside the project.
    After processing they're deleted only if AUTO_DELETE_ATTACH is on (per
    DELETE_MODE), otherwise they stay in .pocket_agent_attach until a manual
    /clearattach.

    cwd — the agent's working directory. By default st.project_root (the active
    project). For @helpbot config.SANDBOX_ROOT (the sandbox) is passed.

    resume_session_id — the session id to continue via --resume. If not given
    explicitly, the chat+context's own stored session is used (st.chat_sessions,
    keyed by session_key(chat_id, sandbox)): every chat continues only its own
    conversation, sandbox (@helpbot) runs have a SEPARATE one, and a chat
    without a stored session starts a new one. Never the directory's latest
    session — that would leak one chat's context into another chat's run.

    busy — the "working" indicator already sent by the buffered-package flush
    (_flush_chat_buffer) before its attachment downloads; it is reused, not
    sent a second time.
    """
    project = Path(cwd) if cwd else Path(st.project_root)
    # Mask this working dir in every reply/attachment sent during the run.
    set_active_cwd(str(project))
    # Identify the speaker: the agent must know WHO wrote the current message
    # (the owner account vs another allowed user) to apply owner-only rules.
    prompt = _with_author_block(prompt, message)

    chat_key = session_key(message.chat.id, sandbox)
    # Serialize the runs of this chat (see _chat_lock). If a previous run of
    # this chat is still going, say so in the indicator — otherwise "working"
    # would lie about a run that is only queued behind the busy one.
    lock = _chat_lock(chat_key)

    # The indicator goes out FIRST — before the reply-context download below:
    # a large quoted file takes minutes over MTProto, and the user must see
    # the bot is alive during it (issue seen 2026-12-31). The buffered-package
    # flush may have sent it already (before its own downloads) — then reuse it.
    if busy is not None:
        busy_chat = busy.chat.id
        busy_msg_id = busy.id
    else:
        # Bump BEFORE the send: no await between the bump and the read, so a
        # run that starts in the same second cannot be missed by the queue
        # check (issue 01.01.2027 03:08:41 — both messages saw a free lock).
        busy_text = _busy_text(_depth_bump(chat_key))
        busy = await _send_busy_indicator(message, busy_text)
        busy_chat = busy.chat.id if busy else None
        busy_msg_id = busy.id if busy else None

    busy_done = False

    async def _cleanup_busy():
        nonlocal busy_done
        if busy_done:
            return
        busy_done = True
        await _delete_busy(client, busy_chat, busy_msg_id)

    # One DM notification per run (notify.py): what reached this chat. Every
    # final delivery point below records its payload; it is fired exactly once
    # in the finally block. A cancelled run (/kill) leaves it None — whoever
    # pressed the button already knows.
    notify_payload: dict | None = None

    # If the user replied to a message — feed the quoted content (text + the
    # quoted attachments) to the agent along with the user's own text. The reply
    # context is prepended to the prompt; the quoted files are downloaded into
    # the project's .pocket_agent_attach and merged into image_paths. The
    # anti-loop filter (top-level outgoing+reply) is in on_all_message, so we
    # don't process the bot's own replies. A human reply to a bot message is a
    # valid follow-up and includes that bot message as context.
    try:
        if getattr(message, "reply_to_message", None) is not None:
            rctx = await collect_reply_context(message, project)
            if rctx.text_block:
                prompt = rctx.text_block + "\n" + prompt
            if rctx.image_paths:
                image_paths = list(rctx.image_paths) + list(image_paths or [])
    except Exception:
        await _cleanup_busy()
        _depth_drop(chat_key)
        raise
    # Remove the busy indicator if we are cancelled while waiting for the lock.
    try:
        await lock.acquire()
    except asyncio.CancelledError:
        await _cleanup_busy()
        _depth_drop(chat_key)
        raise
    try:
        # Stale-resume fix: read the stored session only AFTER the lock. A
        # queued message must continue the session the previous run just
        # created — not the one that existed when both runs were queued.
        if not resume_session_id:
            resume_session_id = st.chat_sessions.get(chat_key)
        # Run registry for /stop, /watch and /status. gen — the chat generation
        # at start time: if /switch, /new or /clear all forgets this chat's
        # session while the run is in flight, the write-back below is skipped
        # (revival guard), so the cleanup is not undone by the old run.
        gen = current_run_gen(chat_key)
        run = register_run(chat_key, asyncio.current_task(),
                            project=Path(project).name, gen=gen)

        def _on_spawn(pid: int):
            run.pid = pid

        def _on_event(line: str):
            desc = describe_event(line)
            if not desc:
                return
            if desc.get("kind") == "tool":
                run.last_event = desc.get("name", "")
            elif desc.get("kind") == "init":
                run.session_id = desc.get("session_id", "")

        try:
            # Model switch when it's unavailable (issue #5): if the main model
            # didn't answer (API Error / Cannot connect / 502 / 503), we retry
            # with COMMAND_ARGS_ALTERNATIVE substituted, alternating the base and
            # alternative sets up to RETRY_LIMIT, with a _retry_backoff_delay pause.
            # If the alt set isn't set — just retry with the base arguments.
            variants = [None]
            if config.COMMAND_ARGS_ALTERNATIVE:
                variants.append(config.COMMAND_ARGS_ALTERNATIVE)
            max_attempts = max(1, config.RETRY_LIMIT)

            result = None
            # Flags for the Telegram model-switch notification: we send a message
            # exactly once on the first switch to the alternative argument set and
            # once when the fallback model answers — so we don't spam the user
            # while alternating base/alternative attempts.
            switch_notified = False
            was_on_alt = False
            for attempt in range(1, max_attempts + 1):
                # /stop pressed during a retry pause (model unavailable): do
                # not launch the next attempt — the run is reported stopped.
                if run.stop_requested:
                    break
                # Alternate: attempt 1 — base, 2 — alt, 3 — base, ...
                chosen = variants[(attempt - 1) % len(variants)]
                is_alt = chosen is not None
                logger.info("Attempt %s/%s (args=%s)", attempt, max_attempts,
                            "base" if chosen is None else "alternative")
                if is_alt and not switch_notified:
                    # The main model didn't answer on the previous attempt — tell
                    # the user we're switching to the alternative argument set.
                    switch_notified = True
                    await _send_with_retry(
                        message,
                        i18n.t("handlers.switch_notify"),
                    )
                if is_alt:
                    was_on_alt = True
                result = await run_agent(
                    prompt,
                    cwd=project,
                    resume_session_id=resume_session_id,
                    image_paths=image_paths,
                    proc_registry=_bot_proc_pids,
                    command_args=chosen,
                    on_spawn=_on_spawn,
                    on_event=_on_event,
                )
                # The model answered or the limit is reached — exit; else pause and
                # next attempt (with a diff. set if there's an alternative).
                if not _is_model_unavailable(result):
                    if was_on_alt and switch_notified:
                        # The fallback model we switched to has answered.
                        await _send_with_retry(
                            message,
                            i18n.t("handlers.alt_ok"),
                        )
                    break
                if attempt == max_attempts:
                    break
                logger.warning("Model unavailable (attempt %s), switching argument set", attempt)
                await asyncio.sleep(_retry_backoff_delay(attempt))
            # Per-chat session bookkeeping: remember the session this chat just
            # used; /clear forgets it so the next message starts a fresh one.
            if prompt.strip() == "/clear":
                st.chat_sessions.pop(chat_key, None)
            elif result is not None and result.session_id:
                # Revival guard: /switch, /new or /clear all may have forgotten
                # this chat's session while the run was in flight — writing it
                # back now would resurrect what the user just cleaned.
                if current_run_gen(chat_key) == gen:
                    st.chat_sessions[chat_key] = result.session_id
            store.update(st)
            # If we switched to the fallback set but it also failed (attempts
            # exhausted, model still unavailable) — tell the user explicitly,
            # otherwise it reads as a single failure of the base set.
            if (was_on_alt and switch_notified and not run.stop_requested
                    and _is_model_unavailable(result)):
                _ntext = i18n.t("handlers.alt_fail")
                _nsent = await _send_with_retry(message, _ntext)
                notify_payload = {"text": _ntext, "paths": [], "sent": _nsent}
            # A model/wrapper error (went down, returned is_error) — the text
            # goes to Telegram as-is so the user sees the reason, and the event
            # lands in the service journal for diagnostics.
            if _is_run_error(result):
                logger.error("Agent run error (exit=%s): %s",
                             result.exit_code, (result.text or "").strip()[:1000])
            # Pull out the attachment markers ("[FILE: path]") the agent prints for
            # files to send back. Those are resolved against the working dir and
            # sent as attachments after the text; the marker lines are hidden.
            attach_paths, text = extract_file_markers(result.text)
            if not text and not attach_paths:
                # On /clear the agent resets the context and answers with emptiness —
                # show a meaningful message instead of "empty reply".
                parts = prompt.split()
                if parts and parts[0].lower() == "/clear":
                    text = i18n.t("handlers.clear_done_prompt")
                else:
                    text = i18n.t("handlers.empty_response")
            # Telegram caps a message at 4096 chars — a longer answer is sent as
            # several messages (by paragraph boundaries) so nothing is truncated.
            # The reply first, then remove "working": if deleting the indicator
            # hangs (MTProto-proxy failure) the reply still reaches.
            # /stop was pressed for this run. Two outcomes: the process was
            # still alive and got interrupted (run.stopped) — report the stop
            # instead of the agent's noise; or it had already finished cleanly
            # right before /stop landed — deliver its answer normally.
            _clean_answer = (run.stop_requested and not run.stopped
                              and result.exit_code == 0
                              and (result.text or "").strip()
                              and not _is_run_error(result))
            if run.stop_requested and not _clean_answer:
                _ntext = i18n.t("cmd.stop_done",
                                 secs=fmt_dur(time.monotonic() - run.started_at))
                _nsent = await _send_with_retry(message, _ntext)
                notify_payload = {"text": _ntext, "paths": [], "sent": _nsent}
            elif text:
                # A markers-only answer has nothing to say — the files speak for
                # themselves, so no text message (not even a bare "🤖 ") goes out.
                _nsent = await _send_split(message, text, cwd=str(project))
                notify_payload = {"text": text,
                                   "paths": _existing_attachment_paths(project, attach_paths),
                                   "sent": _nsent}
            if not run.stop_requested or _clean_answer:
                await _send_result_attachments(client, message, attach_paths, project)
                if attach_paths and notify_payload is None:
                    # Markers-only answer: the files ARE the delivery — the
                    # notification carries them without a text part.
                    notify_payload = {"text": "",
                                       "paths": _existing_attachment_paths(project, attach_paths),
                                       "sent": None}
            await _cleanup_busy()
        except FileNotFoundError as e:
            await _cleanup_busy()
            _ntext = str(e)
            _nsent = await _send_with_retry(message, _ntext, cwd=str(project))
            notify_payload = {"text": _ntext, "paths": [], "sent": _nsent}
        except ValueError as e:
            await _cleanup_busy()
            _ntext = str(e)
            _nsent = await _send_with_retry(message, _ntext, cwd=str(project))
            notify_payload = {"text": _ntext, "paths": [], "sent": _nsent}
        except asyncio.CancelledError:
            # The task was cancelled (command /kill) — remove "Thinking..." and propagate.
            await _cleanup_busy()
            raise
        except Exception as e:
            await _cleanup_busy()
            _ntext = i18n.t("handlers.error", e=e)
            _nsent = await _send_with_retry(message, _ntext, cwd=str(project))
            notify_payload = {"text": _ntext, "paths": [], "sent": _nsent}
    finally:
        # Safety net: any error path that skipped the explicit _cleanup_busy
        # above still removes the indicator (a no-op when already cleaned).
        await _cleanup_busy()
        # The run is over — remove it from the chat's queue counter (the
        # pre-sent indicator of the buffered-package flush is counted here
        # too: the bump happened there, the drop always happens here).
        _depth_drop(chat_key)
        # Take the run out of the live registry and stop any /watch heartbeat.
        unregister_run(chat_key, run)
        if run.watch_task is not None and not run.watch_task.done():
            run.watch_task.cancel()
        await _delete_watch_msg(run)
        lock.release()
        # The requester DM notification — after the lock is released (a hung
        # notification cannot delay the next run in this chat) but BEFORE the
        # auto-delete below: the notification delivers the files themselves, so
        # they must still exist on disk. Bounded by notify's own wait_for.
        # Skipped for runs that ORIGINATED in the notify bot's DM — the
        # requester is reading that chat and the answer already reached them
        # there (owner spec, 2027-01-02).
        if notify_payload is not None and not in_notify_context():
            await notify.notify_run(
                message,
                notify_payload.get("text") or "",
                notify_payload.get("paths") or [],
                sent=notify_payload.get("sent"),
            )
        # Auto-delete the attachments. If AUTO_DELETE_ATTACH is off — we do NOT
        # delete: the files stay in the project, cleaned manually via /clearattach.
        if config.AUTO_DELETE_ATTACH:
            for p in image_paths or []:
                try:
                    _delete_path(Path(p))
                except Exception:
                    pass
            try:
                attach_dir = project / ".pocket_agent_attach"
                if attach_dir.exists() and not any(attach_dir.iterdir()):
                    attach_dir.rmdir()
            except Exception:
                pass


def _existing_attachment_paths(project: Path, attach_paths):
    """Resolve marker paths to the existing ones, as absolute path strings.

    The DM notification delivers the files THEMSELVES (owner spec), so each
    marker path gets the same resolution + existence check the chat delivery
    uses; unresolvable (escaping the working dir) or missing paths drop out.
    """
    out = []
    for raw in attach_paths or []:
        p = _resolve_attachment_path(project, raw)
        if p is not None and p.is_file():
            out.append(str(p))
    return out


def _resolve_attachment_path(project: Path, raw: str):
    """Resolve a marker path against the working dir, never escaping it.

    The marker may be relative ("img.png", ".pocket_agent_attach/img.png") —
    resolved against `project`. Absolute paths or ones that climb out of the
    working dir (via "..") are rejected (return None) so we can't be tricked
    into sending an arbitrary file of the system.
    """
    raw = raw.strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return None
    candidate = (project / p).resolve()
    # Must stay inside the working directory.
    if not str(candidate).startswith(str(project.resolve()) + os.sep):
        return None
    return candidate


async def _send_result_attachments(client, message: Message, paths, project: Path):
    """Send files marked by the agent as attachments, one-by-one, after the text.

    For each raw path from the marker we resolve it safely, check existence and
    send it with the right method. On a problem (missing/outside the dir/too big)
    we inform the user but keep going with the rest. If a path is missing we note
    it and continue. Paths in the status messages are masked to the working dir.
    """
    cwd = str(project)
    for raw in paths:
        path = _resolve_attachment_path(project, raw)
        if not path:
            await _send_with_retry(
                message,
                i18n.t("handlers.attachment_invalid_path", path=raw),
                cwd=cwd,
            )
            continue
        if not path.is_file():
            await _send_with_retry(
                message,
                i18n.t("handlers.attachment_missing", path=str(path)),
                cwd=cwd,
            )
            continue
        err = await _send_attachment(client, message, path)
        if err:
            await _send_with_retry(
                message,
                i18n.t("handlers.attachment_error", path=str(path), e=err),
                cwd=cwd,
            )


async def _handle_attachment(
    client,
    message: Message,
    kind: str,
    ext: str,
    sandbox: bool = False,
    prompt_override: Optional[str] = None,
    sniff_ext: bool = False,
):
    """Common attachment handling logic: photo/video/audio/file/sticker → the agent.

    The attachment joins the fixed-window package like any other message
    (owner spec 2027-01-01, extended the same day after the sticker+question
    incident): messages arriving together become ONE prompt and ONE agent
    run. The download itself happens at flush time (_flush_chat_buffer),
    after the package indicator is out — a large file takes minutes over
    MTProto and the user must see the bot is alive during it.

    The caption becomes the prompt text of the message block. If there's no
    caption — a lone attachment runs with an EMPTY prompt: the agent sees
    the @attachment itself and keeps it in the session context. If the
    caption is a command (/...) — on_command runs immediately and the file
    is never downloaded; the attachment is irrelevant for a command.

    Some checks are left to the agent itself: it decides how to process the
    file (extracts frames from a video or transcribes audio itself). We do
    NOT check the availability of external utilities in advance and don't
    refuse — we just hand the file over and the agent sorts it out.

    kind — the human name ("фото", "видео", ...). ext — the file extension
    (.jpg, .mp4, .mp3, .pdf, ...). sniff_ext — for photos: detect the real
    extension by content after download and rename the file.

    sandbox=True — the @helpbot context. prompt_override — replaces the
    caption for @helpbot.
    """
    user_id = _author(message)
    st = store.get(user_id)
    if not st:
        await _reply(message, i18n.t("handlers.select_project"))
        return

    # A chosen project (regular or sandbox) is always required — never the root.
    project_root = st.get_active_root(sandbox)
    if not project_root:
        await _reply(message, i18n.t("handlers.select_project"))
        return

    caption = (prompt_override if prompt_override is not None
               else (message.caption or "").strip())
    if caption.startswith("/"):
        # The caption is a command (e.g. /status): handle it, the attachment
        # is irrelevant — no window, no download.
        await on_command(client, message, caption, sandbox=sandbox)
        return

    _enqueue_for_window(client, session_key(message.chat.id, sandbox),
                         message, caption, st, project_root, sandbox,
                         attach=(kind, ext, sniff_ext))


async def on_photo(client, message: Message, sandbox: bool = False, prompt_override: Optional[str] = None):
    """Detection by the downloaded file's content (PNG/JPEG/WebP/GIF), since the
    Pyrogram photo object carries no file_name/mime_type. Fallback — .jpg, so
    the agent always sees an image."""
    att = message.photo
    if att is None:
        return
    await _handle_attachment(client, message, i18n.t("attach.type_photo"), ".jpg", sandbox, prompt_override, sniff_ext=True)


async def on_audio(client, message: Message, sandbox: bool = False, prompt_override: Optional[str] = None):
    """Handle audio/voice → the agent (it transcribes/parses it itself)."""
    att = message.audio or message.voice
    if att is None:
        return
    await _handle_attachment(client, message, i18n.t("attach.type_audio"), _attach_ext(att), sandbox, prompt_override)


async def on_video(client, message: Message, sandbox: bool = False, prompt_override: Optional[str] = None):
    """Handle video → the agent (it extracts frames and parses it itself)."""
    att = message.video
    if att is None:
        return
    await _handle_attachment(client, message, i18n.t("attach.type_video"), _attach_ext(att), sandbox, prompt_override)


async def on_video_note(client, message: Message, sandbox: bool = False, prompt_override: Optional[str] = None):
    """Handle a video-note (circle) as video.

    A "circle" is a round video message. We hand it to the agent as a video: it
    extracts frames and parses the content itself. The extension — by mime
    (usually .mp4).
    """
    att = message.video_note
    if att is None:
        return
    ext = _attach_ext(att)
    if ext == ".bin":  # a circle has no file_name; without mime assume .mp4
        ext = ".mp4"
    await _handle_attachment(client, message, i18n.t("attach.type_video_note"), ext, sandbox, prompt_override)


async def on_document(client, message: Message, sandbox: bool = False, prompt_override: Optional[str] = None):
    """Handle an arbitrary file (document/GIF animation) → the agent."""
    att = message.document or message.animation
    if att is None:
        return
    await _handle_attachment(client, message, i18n.t("attach.type_file"), _attach_ext(att), sandbox, prompt_override)


async def on_sticker(client, message: Message, sandbox: bool = False, prompt_override: Optional[str] = None):
    """Handle a sticker → the agent as an image attachment.

    A sticker is a file (.webp/.tgs/.webm); we download and hand it to the agent — it
    sees the image itself. If there's no caption — go to the agent with an empty prompt.
    """
    att = message.sticker
    if att is None:
        return
    ext = _attach_ext(att)
    if ext == ".bin":  # a sticker without mime — usually .webp
        ext = ".webp"
    await _handle_attachment(client, message, i18n.t("attach.type_sticker"), ext, sandbox, prompt_override)


async def _handle_textual_attach(client, message, sandbox: bool = False):
    """Send a textual description of an attachment (poll/geo/contact) to the agent.

    on_chat launches the agent as a background task itself (_start_bg inside), so
    here we only build the prompt and hand it to on_chat.
    """
    prompt = _textual_attach_prompt(message)
    if not prompt:
        return
    await on_chat(client, message, prompt, sandbox=sandbox)


async def _on_unknown_attach(client, message: Message):
    """Unknown attachment type: tell "can't process it" + show the type."""
    kind = _attach_type_name(message) or i18n.t("attach.type_unknown")
    await _reply(message, i18n.t("handlers.unknown_attach", kind=kind))