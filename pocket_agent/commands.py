"""Bot command handling: /start /list /switch /new /status /kill /clear /help.

Plus the attachment-cleanup commands (/clearattach, /attachsize), called both
directly and automatically from /clear (see handlers.on_chat). "/clear all" —
a full root reset (attachments + the bot's agent sessions) — is routed here
from handlers (plain "/clear" stays an agent prompt).
"""

import asyncio
import json
import re
import sqlite3
import time
from pathlib import Path

from pyrogram.types import Message

from . import backends, config, i18n, log, sandbox
from .runner import format_command_hint
from .sessions import is_safe_project_name, session_key, store
from .access import _author
from .process import (
    _active_tasks,
    _bot_proc_pids,
    _chat_run_tasks,
    kill_bot_procs,
    _start_bg,
    get_run,
    proc_alive,
    stop_run_process,
    fmt_dur,
    bump_run_gen,
)
from .attach import _delete_path, _dir_size, _fmt_bytes
from .reply import _mask_cwd, _reply, _BOT_EMOJI

# Reserved slash commands handled by on_command (lowercase, without the '/').
# Used to validate that SANDBOX_COMMAND never shadows a bot command (see setup.py).
RESERVED_COMMANDS = {
    "start", "help", "list", "switch", "new", "status", "config",
    "kill", "clear", "clearattach", "attachsize", "stop", "watch",
}


async def on_command(client, message: Message, text: str, sandbox: bool = False):
    """Command handling: /start /list /switch /new /status /clean /help.

    sandbox=True — the @helpbot command context: works inside SANDBOX_ROOT and
    over a separate project choice st.sandbox_project_root (does not overlap the
    regular state, which lives in PROJECTS_ROOT).
    """
    parts = text.split()
    cmd = parts[0].lower()
    user_id = _author(message)
    st = store.get_or_init(user_id)
    # The root and active project depend on the mode: regular (PROJECTS_ROOT) or
    # sandbox (SANDBOX_ROOT). Below everything works via root/active.
    root = config.SANDBOX_ROOT if sandbox else config.PROJECTS_ROOT
    label = "SANDBOX_ROOT" if sandbox else "PROJECTS_ROOT"
    active = st.get_active_root(sandbox)
    active_name = st.active_name(sandbox)

    if cmd == "/start" or cmd == "/help":
        box = [i18n.t("cmd.start_hello", version=config.BOT_VERSION) + "\n"]
        # The root path is masked in the reply, so print it only while it stays
        # visible (not collapsed to "/").
        if _mask_cwd(str(root), str(active)) != "/":
            box.append(i18n.t("cmd.projects_root", label=label, root=root))
        if sandbox:
            box.append(i18n.t("cmd.sandbox_mode", cmd=config.SANDBOX_COMMAND, label=label))
        if not active:
            box.append(i18n.t("cmd.no_project") + "\n")
        else:
            box.append(i18n.t("cmd.current_project", name=active_name, path=active) + "\n")
        box.append("")
        box.append(format_command_hint())
        await _reply(message, "\n".join(box), cwd=active, show_name=True)

    elif cmd == "/list":
        projects = store.list_projects(user_id, root=root)
        if not projects:
            await _reply(message,
                i18n.t("cmd.list_empty", root=root)
            )
            return
        lines = [i18n.t("cmd.list_header", root=root)]
        for p in projects:
            star = "⭐" if active == str(p) else "•"
            lines.append(f"{star} /switch {p.name}")
        await _reply(message, "\n".join(lines))

    elif cmd == "/switch":
        name = parts[1] if len(parts) > 1 else ""
        if not is_safe_project_name(name):
            await _reply(message, i18n.t("cmd.invalid_project_name"))
            return
        proj = root / name
        if not proj.is_dir():
            await _reply(message, i18n.t("cmd.project_not_found", name=name))
            return
        st.set_active(sandbox, str(proj), name)
        # The old session belongs to the previous project: forget this chat's
        # session so the next request starts a fresh one in the new project.
        st.chat_sessions.pop(session_key(message.chat.id, sandbox), None)
        # Revival guard: a run in flight must not write the forgotten session
        # back when it finishes (see process.bump_run_gen).
        bump_run_gen(session_key(message.chat.id, sandbox))
        store.update(st)
        suffix = "f" if config.AGENT_GENDER == "female" else "m"
        await _reply(message, i18n.t(f"cmd.switched_{suffix}", name=name))

    elif cmd == "/new":
        name = parts[1] if len(parts) > 1 else f"proj_{user_id}"
        if not is_safe_project_name(name):
            await _reply(message, i18n.t("cmd.invalid_project_name"))
            return
        proj = root / name
        proj.mkdir(parents=True, exist_ok=True)
        st.set_active(sandbox, str(proj), name)
        st.chat_sessions.pop(session_key(message.chat.id, sandbox), None)
        # Revival guard: a run in flight must not write the forgotten session back.
        bump_run_gen(session_key(message.chat.id, sandbox))
        store.update(st)
        await _reply(message, i18n.t("cmd.created", name=name))

    elif cmd == "/status":
        st = store.get(user_id) or st
        active = st.get_active_root(sandbox)
        lines = [i18n.t("cmd.status_header", version=config.BOT_VERSION,
                        name=st.active_name(sandbox) or i18n.t("cmd.name_not_selected"))]
        # Hide the root row when its path is masked away (collapsed to "/").
        if _mask_cwd(str(root), str(active)) != "/":
            lines.append(i18n.t("cmd.status_root", label=label, root=root))
        lines.append(i18n.t("cmd.status_active", path=active or "/"))
        _sid = st.chat_sessions.get(session_key(message.chat.id, sandbox)) or ""
        lines.append(i18n.t("cmd.status_session", sid=_sid or "(new)"))
        lines.append(
            i18n.t("cmd.status_tasks", tasks=len(_bot_proc_pids), active=len(_active_tasks))
        )
        # Live snapshot of this chat's running agent call (if any): how long it
        # has been going, what the agent is doing right now, its session id.
        run = get_run(session_key(message.chat.id, sandbox))
        if run is not None:
            lines.append(i18n.t(
                "cmd.status_run",
                dur=fmt_dur(time.monotonic() - run.started_at),
                event=run.last_event or i18n.t("cmd.watch_thinking"),
                sid=run.session_id or "(new)",
            ))
        lines.append(i18n.t("cmd.status_log_level", level=config.LOG_LEVEL))
        await _reply(message, "\n".join(lines), cwd=active, show_name=True)

    elif cmd == "/config":
        # /config is a plain-message command only: it must NOT be reachable via
        # the sandbox codeword (which would let any chat change bot settings).
        if sandbox:
            await _reply(message, i18n.t("cmd.config_sandbox_denied"))
            return
        await _handle_config(message, parts)

    elif cmd == "/kill":
        # Kill ONLY hung agent clusters launched BY THIS bot.
        # We don't touch foreign/manual sessions (they are not in _bot_proc_pids).
        killed, errs = kill_bot_procs()
        # Cancel the background tasks so _run_and_reply reaches finally and
        # cleans up files, and run_agent kills its child processes.
        for t in list(_active_tasks):
            t.cancel()
        msg = i18n.t("cmd.killed", killed=killed)
        if errs:
            msg += i18n.t("cmd.kill_failed", errs=errs)
        await _reply(message, msg)

    elif cmd == "/clearattach":
        # Delete downloaded attachments (.pocket_agent_attach) in the current dir.
        # To trash or permanently — per DELETE_MODE. Report how many were deleted.
        # "all" — the same over EVERY project of the current root.
        if len(parts) > 1 and parts[1].lower() == "all":
            await _clear_attach_all(message, root, user_id)
        else:
            await _clear_attach(message, active, sandbox=sandbox, root=str(root))

    elif cmd == "/clear":
        # Plain "/clear" is routed to the agent in handlers (the agent resets
        # its own context); only "/clear all" reaches here — or a caption
        # command, which gets the hint instead of a silent drop.
        if len(parts) > 1 and parts[1].lower() == "all":
            await _clear_all(message, root, user_id)
        else:
            await _reply(message, i18n.t("cmd.clear_hint"))

    elif cmd == "/attachsize":
        if len(parts) > 1 and parts[1].lower() == "all":
            await _attach_size_all(message, root, user_id)
        else:
            await _attach_size(message, active, root=str(root))

    elif cmd == "/stop":
        # Stop THIS chat's running agent call (the per-chat equivalent of ESC).
        # No run — say so. A run plus a non-empty queue — ask WHAT to stop in
        # TEXT: inline buttons do not render on user-account messages (Telegram
        # strips the keyboard server-side), so the user re-sends /stop with a
        # target argument. A lone run — soft-stop it right away (background
        # task, so the handler does not hold the single worker during grace).
        chat_key = session_key(message.chat.id, sandbox)
        arg = parts[1].lower() if len(parts) > 1 else None
        if arg not in (None, "current", "all"):
            await _reply(message, i18n.t("cmd.stop_usage",
                                          arg=" ".join(parts[1:])))
            return
        run = get_run(chat_key)
        if run is None:
            # Race: a task may already be starting (indicator phase, before
            # the run is registered). Cancel it instead of claiming "idle".
            pending = [t for t in _chat_run_tasks.get(chat_key, [])
                       if not t.done()]
            if pending:
                for t in pending:
                    t.cancel()
                await _reply(message, i18n.t("cmd.stop_done", secs="0:00"))
            else:
                await _reply(message, i18n.t("cmd.stop_idle"))
            return
        queued = len(_chat_run_tasks.get(chat_key, [])) - 1
        if queued > 0 and arg is None:
            await _reply(message, i18n.t("cmd.stop_ask_text", queued=queued))
            return
        await _reply(message, i18n.t("cmd.stop_confirm"))
        _start_bg(_stop_and_report(chat_key, arg or "current", message))

    elif cmd == "/watch":
        # Live progress of THIS chat's running call: a heartbeat message edited
        # every minute. No run — say so. Already watching — turn it off.
        chat_key = session_key(message.chat.id, sandbox)
        run = get_run(chat_key)
        if run is None:
            # Same pre-registration window /stop covers (see above): the task
            # may be alive while the run is not registered yet (buffer window,
            # indicator phase, reply-context download, lock wait) — say
            # "starting up", not "no active run".
            if any(not t.done() for t in _chat_run_tasks.get(chat_key, [])):
                await _reply(message, i18n.t("cmd.watch_pending"))
                return
            await _reply(message, i18n.t("cmd.watch_idle"))
            return
        if run.watching:
            run.watching = False
            await _delete_watch_msg(run)
            await _reply(message, i18n.t("cmd.watch_off"))
            return
        run.watching = True
        run.watch_msg = await _reply(message, _watch_line(run))
        # The run may finish WHILE this reply is in flight — its finally would
        # unregister it before the heartbeat starts, and the loop would then
        # tick forever for a dead run. Re-check the registry and drop the orphan.
        if get_run(chat_key) is not run:
            run.watching = False
            await _delete_watch_msg(run)
            return
        run.watch_task = _start_bg(_watch_loop(run))

    else:
        return


# Interval between /watch heartbeat edits (seconds). Not a config key on
# purpose: the heartbeat is switched on and off per run by the /watch command.
WATCH_HEARTBEAT_SECONDS = 60


def _watch_fields(run) -> dict:
    return {
        "dur": fmt_dur(time.monotonic() - run.started_at),
        "proj": run.project or i18n.t("cmd.name_not_selected"),
        "event": run.last_event or i18n.t("cmd.watch_thinking"),
        "sid": run.session_id or "(new)",
    }


# --- /watch enrichment -----------------------------------------------------
# The agent stream reports a tool only when it FINISHES, so "Последний
# инструмент: shell" says nothing about what is happening right now. The
# opencode database is the only live source: the latest tool part (name,
# status, command, start time), the agent's latest progress text, and tool
# counts. Read-only and fail-safe — /watch must never break a run.

_WATCH_SECRET_PATTERNS = (
    # Provider-style keys: sk-ant-api03-... and friends.
    (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    # HTTP auth headers with the token inline. The negative lookahead keeps
    # an already-masked sk-*** value visible (Bearer sk-***) instead of
    # double-masking it; \S+ stops at whitespace only.
    (re.compile(r"(Bearer\s+)(?!sk-)\S+"), r"\1***"),
    # URL query parameters carrying a secret (?secret=... or &secret=...).
    (re.compile(r"([?&]secret=)[0-9a-f]{8,}"), r"\1***"),
)

_WATCH_TOOL_LIMIT = 100   # max chars of a tool command shown in /watch
_WATCH_TEXT_LIMIT = 90    # max chars of the agent progress line shown

_TOOL_STATUS_KEY = {
    "running": "cmd.watch_status_running",
    "completed": "cmd.watch_status_completed",
    "error": "cmd.watch_status_error",
}


def _mask_secrets(text: str) -> str:
    """Mask secret-looking values in text before it is shown in a chat."""
    for pat, repl in _WATCH_SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def _one_line(text: str, limit: int) -> str:
    """Collapse whitespace and truncate for a single-line display."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _watch_extra(session_id: str, since_ms: float = 0.0) -> dict:
    """Latest tool part, latest agent text and tool counts for a session.

    Ordered by time_created, NOT ordinal: ordinal is the part's position
    inside its own message, so ordinal-only ordering returns a stale part
    (observed 2027-01-01: /watch showed a 3.5-hour-old text part forever).

    since_ms > 0 scopes everything to the CURRENT run: a long-lived chat
    session keeps parts from earlier tasks, and those confuses more than
    helps. Returns {} on any problem (no id, missing/locked/corrupt DB,
    malformed rows); the caller then falls back to the plain single-line
    format.
    """
    out: dict = {}
    if not session_id:
        return out
    parts_q = ("SELECT type, data FROM session_part "
               "WHERE session_id = ? AND type IN ('tool', 'text') ")
    counts_q = ("SELECT COUNT(*), "
                "COALESCE(SUM(json_extract(data, '$.state.status') = 'error'), 0) "
                "FROM session_part WHERE session_id = ? AND type = 'tool' ")
    params: list = [session_id]
    if since_ms > 0:
        parts_q += "AND time_created >= ? "
        counts_q += "AND time_created >= ? "
        params.append(since_ms)
    try:
        with sqlite3.connect(f"file:{config.OPENCODE_DB}?mode=ro", timeout=2) as db:
            rows = db.execute(
                parts_q + "ORDER BY time_created DESC, ordinal DESC LIMIT 60",
                params,
            ).fetchall()
            counts = db.execute(counts_q, params).fetchone()
    except Exception:
        return out
    try:
        for ptype, raw in rows:
            part = json.loads(raw)
            if not isinstance(part, dict):
                continue
            if ptype == "tool" and "tool" not in out:
                out["tool"] = part
            elif ptype == "text" and "text" not in out and part.get("text"):
                out["text"] = part["text"]
            if "tool" in out and "text" in out:
                break
        out["tool_total"] = int(counts[0] or 0)
        out["tool_errors"] = int(counts[1] or 0)
    except Exception:
        return out
    return out


def _watch_line(run) -> str:
    """The /watch heartbeat body: run head + what the agent is doing now +
    its last progress text + tool counts. Falls back to the plain single
    line when the database gives nothing (session not seen yet, DB down)."""
    base = {
        "dur": fmt_dur(time.monotonic() - run.started_at),
        "proj": run.project or i18n.t("cmd.name_not_selected"),
        "sid": run.session_id or "(new)",
    }
    # Epoch-ms of this run's start: scope the DB query to the current run,
    # so parts from earlier tasks in the same chat session never surface
    # (observed 2027-01-01: a 3.5-hour-old progress text kept showing).
    run_start_ms = (time.time() - (time.monotonic() - run.started_at)) * 1000
    extra = _watch_extra(run.session_id or "", since_ms=run_start_ms)
    tool = extra.get("tool")
    text = extra.get("text")
    if not tool and not text:
        return i18n.t("cmd.watch_line",
                       event=run.last_event or i18n.t("cmd.watch_thinking"),
                       **base)
    lines = [i18n.t("cmd.watch_head", dur=base["dur"], proj=base["proj"])]
    if tool:
        name = str(tool.get("name") or "?")
        state = tool.get("state")
        state = state if isinstance(state, dict) else {}
        status = str(state.get("status") or "")
        inp = state.get("input")
        inp = inp if isinstance(inp, dict) else {}
        cmd = inp.get("command")
        if status == "running":
            shown = _one_line(_mask_secrets(str(cmd)), _WATCH_TOOL_LIMIT) if cmd else ""
            tinfo = tool.get("time")
            tinfo = tinfo if isinstance(tinfo, dict) else {}
            created = tinfo.get("created")
            dur = fmt_dur(max(0.0, (time.time() * 1000 - created) / 1000.0)) \
                if isinstance(created, (int, float)) else ""
            lines.append(i18n.t("cmd.watch_now_running",
                                tool=name, dur=dur, cmd=shown))
        else:
            lines.append(i18n.t("cmd.watch_last_done", tool=name)
                         if not status else
                         i18n.t("cmd.watch_last_done_status", tool=name,
                                 status=i18n.t(_TOOL_STATUS_KEY.get(
                                     status, "cmd.watch_status_completed"))))
    if text:
        lines.append(i18n.t("cmd.watch_progress",
                            text=_one_line(_mask_secrets(str(text)),
                                           _WATCH_TEXT_LIMIT)))
    lines.append(i18n.t("cmd.watch_counts", n=extra.get("tool_total", 0),
                        m=extra.get("tool_errors", 0), sid=base["sid"]))
    return "\n".join(lines)


async def _watch_loop(run):
    """Edit the /watch heartbeat message every WATCH_HEARTBEAT_SECONDS until
    the run finishes or watching is turned off. An edit failure (the message
    was deleted in the chat) ends the watching silently."""
    try:
        while run.watching and run.watch_msg is not None:
            await asyncio.sleep(WATCH_HEARTBEAT_SECONDS)
            if not run.watching or run.watch_msg is None:
                break
            try:
                await run.watch_msg.edit_text(f"{_BOT_EMOJI} {_watch_line(run)}")
            except Exception:
                run.watching = False
                break
    except asyncio.CancelledError:
        pass


async def _delete_watch_msg(run):
    """Best-effort delete of the heartbeat message (run finished, /watch off)."""
    if run.watch_msg is not None:
        try:
            await asyncio.wait_for(run.watch_msg.delete(), timeout=3)
        except Exception:
            pass
        run.watch_msg = None


async def _stop_and_report(chat_key: str, scope: str, origin_msg=None):
    """Carry out /stop for a chat and report the outcome.

    scope "current" — stop only the running call; "all" — the running call plus
    every queued message of the chat. A run with a live process is stopped
    softly (SIGINT -> STOP_GRACE_SECONDS -> SIGKILL); _run_and_reply then sends
    the stop report itself. A run whose process already exited right before
    /stop landed is left unmarked — its clean answer is delivered normally. A
    run without a process yet is cancelled directly, and the report is sent to
    origin_msg from here.
    """
    run = get_run(chat_key)
    if run is None:
        if origin_msg is not None:
            await _reply(origin_msg, i18n.t("cmd.stop_stale"))
        return
    t0 = time.monotonic()
    tasks = list(_chat_run_tasks.get(chat_key, []))
    run.stop_requested = True
    if run.pid is not None:
        if proc_alive(run.pid):
            # The process is still running — soft-stop it and mark the run so
            # the result path reports the stop instead of the agent's noise.
            run.stopped = True
            await stop_run_process(run.pid, config.STOP_GRACE_SECONDS)
        # else: the process exited right before /stop landed — leave the run
        # unmarked so its clean answer reaches the user normally.
        if scope == "all":
            for t in tasks:
                if t is not run.task and not t.done():
                    t.cancel()
        # _run_and_reply reaches its result path and reports (answer or stop).
        return
    # No process yet — cancel the task(s); their CancelledError path cleans up.
    run.stopped = True
    for t in tasks:
        if scope == "all" or t is run.task:
            if not t.done():
                t.cancel()
    try:
        await asyncio.wait_for(run.task, timeout=config.STOP_GRACE_SECONDS + 5)
    except (asyncio.CancelledError, Exception):
        pass
    if origin_msg is not None:
        await _reply(origin_msg,
                      i18n.t("cmd.stop_done", secs=fmt_dur(time.monotonic() - t0)))


async def _handle_config(message, parts: list[str]):
    """/config key=value ... — change bot settings live (plain messages only).

    Only the editable settings (config.EDITABLE_CONFIG_KEYS) are accepted:
    BOT_LANG, AGENT_GENDER, SANDBOX_COMMAND, AUTH_CODE_MODE, LOG_LEVEL. Keys
    are matched case-insensitively and must be the full setting name (no
    aliases); any other key is reported as unknown and skipped. A known key
    with a bad value is left unchanged with the allowed list. No args — show
    the editable settings and their current values.
    """
    # The message text is split on spaces before reaching here, so "KEY = VALUE"
    # arrives as ["KEY", "=", "VALUE"]. Strip spaces around '=' so both
    # "KEY=VALUE" and "KEY = VALUE" give the same pair.
    raw = " ".join(parts[1:])
    while " = " in raw:
        raw = raw.replace(" = ", "=")
    raw = raw.replace(" =", "=").replace("= ", "=")
    pairs: dict[str, str] = {}
    for chunk in raw.split():
        if "=" in chunk:
            key, _, val = chunk.partition("=")
            pairs[key.upper()] = val.strip('"')
    if not pairs:
        values = {
            "BOT_LANG": i18n.current_lang(),
            "AGENT_GENDER": config.AGENT_GENDER,
            "SANDBOX_COMMAND": config.SANDBOX_COMMAND,
            "AUTH_CODE_MODE": config.AUTH_CODE_MODE,
            "LOG_LEVEL": config.LOG_LEVEL,
        }
        body = "\n".join(f"{k} = {v}" for k, v in values.items())
        body += "\n" + i18n.t("cmd.config_auth_mode_values")
        body += "\n" + i18n.t("cmd.config_log_level_values")
        await _reply(message, i18n.t("cmd.config_current") + "\n" + body)
        return

    changes, reports = [], []
    for key, value in pairs.items():
        if not config.is_config_key_editable(key):
            reports.append(i18n.t("cmd.config_unknown", setting=key,
                                  allowed=", ".join(sorted(config.EDITABLE_CONFIG_KEYS))))
            continue
        if key == "BOT_LANG":
            code = value.strip().lower()
            available = i18n.available_langs()
            if code not in available:
                reports.append(i18n.t("cmd.config_invalid", setting=key, value=value,
                                      allowed=", ".join(available)))
                continue
            config.set_config_value("BOT_LANG", code)
            i18n.set_lang(code)
            changes.append(i18n.t("cmd.config_changed", setting=key, value=code))
        elif key == "AGENT_GENDER":
            code = value.strip().lower()
            if code not in {"male", "female"}:
                reports.append(i18n.t("cmd.config_invalid", setting=key, value=value,
                                      allowed="male, female"))
                continue
            config.set_config_value("AGENT_GENDER", code)
            changes.append(i18n.t("cmd.config_changed", setting=key, value=code))
        elif key == "SANDBOX_COMMAND":
            code = value.strip()
            if not code or code.startswith("/") or code.lower().lstrip("/") in RESERVED_COMMANDS:
                reports.append(i18n.t("cmd.config_invalid_sandbox", value=value))
                continue
            config.set_config_value("SANDBOX_COMMAND", code)
            # The sandbox trigger is read at import time; refresh it live.
            sandbox.SANDBOX_PREFIX = config.SANDBOX_COMMAND
            changes.append(i18n.t("cmd.config_changed", setting=key, value=code))
        elif key == "AUTH_CODE_MODE":
            code = value.strip().lower()
            if code not in {"auto", "sms", "call"}:
                reports.append(i18n.t("cmd.config_invalid", setting=key, value=value,
                                      allowed="auto, sms, call"))
                continue
            config.set_config_value("AUTH_CODE_MODE", code)
            changes.append(i18n.t("cmd.config_changed", setting=key, value=code))
        elif key == "LOG_LEVEL":
            code = value.strip().lower()
            if log.level_by_name(code) is None:
                reports.append(i18n.t("cmd.config_invalid", setting=key, value=value,
                                      allowed="error, warning, info, debug"))
                continue
            config.set_config_value("LOG_LEVEL", code)
            # Live: the journal's verbosity changes without a restart.
            log.apply_level(code)
            changes.append(i18n.t("cmd.config_changed", setting=key, value=code))

    if changes:
        full = i18n.t("cmd.config_done") + "\n" + "\n".join(changes)
        if reports:
            full += "\n" + "\n".join(reports)
        await _reply(message, full)
    elif reports:
        await _reply(message, "\n".join(reports))


async def _clear_attach(message, active: str, sandbox: bool = False, root: str = "", silent: bool = False):
    """/clearattach command: delete the current project's downloaded attachments.

    Removes the .pocket_agent_attach subfolder inside the active directory as a
    whole (including an empty one — so no traces stay), per DELETE_MODE. Counts
    how many files and how much space is freed.

    silent=True — auto-call from /clear: if there's no attachments folder, send
    nothing and return silently (so the cleanup doesn't answer "nothing to
    clean"). If the folder was empty — delete it and report that too.
    """
    base = Path(active) if active else Path(root)
    attach_dir = base / ".pocket_agent_attach"

    if not attach_dir.exists():
        if not silent:
            await _reply(message, i18n.t("cmd.clear_attach_none"))
        return

    files = [p for p in attach_dir.rglob("*") if p.is_file()]
    count = len(files)
    size = _dir_size(attach_dir)
    free = _fmt_bytes(size)

    mode = (config.DELETE_MODE or "trash").lower()
    where = i18n.t("cmd.trash") if mode == "trash" else i18n.t("cmd.permanent")

    try:
        _delete_path(attach_dir, mode)
    except Exception as e:
        await _reply(message, i18n.t("cmd.clear_attach_err", e=e))
        return

    if count:
        await _reply(
            message,
            i18n.t("cmd.clear_attach_done", count=count, size=free, where=where, path=attach_dir),
            cwd=active,
        )
    else:
        await _reply(message, i18n.t("cmd.clear_attach_empty_done", path=attach_dir), cwd=active)


async def _attach_size(message, active: str, root: str = ""):
    """/attachsize command: show the count and size of downloaded attachments.

    Deletes nothing — only a report over the active directory's .pocket_agent_attach.
    """
    base = Path(active) if active else Path(root)
    attach_dir = base / ".pocket_agent_attach"

    if not attach_dir.exists() or not any(attach_dir.iterdir()):
        await _reply(message, i18n.t("cmd.attach_size_none"))
        return

    files = [p for p in attach_dir.rglob("*") if p.is_file()]
    count = len(files)
    size = _dir_size(attach_dir)

    await _reply(
        message,
        i18n.t("cmd.attach_size", count=count, size=_fmt_bytes(size), path=attach_dir),
        cwd=active,
    )


def _attach_dirs(root: Path, user_id: int) -> list[Path]:
    """Existing .pocket_agent_attach dirs of every project under root."""
    dirs = []
    for p in store.list_projects(user_id, root=root):
        d = p / ".pocket_agent_attach"
        if d.exists():
            dirs.append(d)
    return dirs


def _delete_all_attachments(root: Path, user_id: int):
    """Delete EVERY project's attachment folder under root (per DELETE_MODE).

    Returns (dirs, file_count, total_bytes, project_names, errors). Shared by
    /clearattach all and /clear all so both clean identically.
    """
    dirs = _attach_dirs(root, user_id)
    mode = (config.DELETE_MODE or "trash").lower()
    count = 0
    size = 0
    names: list[str] = []
    errs: list[str] = []
    for d in dirs:
        count += len([p for p in d.rglob("*") if p.is_file()])
        size += _dir_size(d)
        names.append(d.parent.name)
        try:
            _delete_path(d, mode)
        except Exception as e:
            errs.append(f"{d.parent.name}: {e}")
    return dirs, count, size, names, errs


async def _clear_attach_all(message, root: Path, user_id: int):
    """/clearattach all: delete the attachments of EVERY project of the root.

    Same semantics as /clearattach (DELETE_MODE, empty folders included), applied
    to each project one by one; reports the totals and the cleaned project names.
    """
    dirs, count, size, names, errs = _delete_all_attachments(root, user_id)
    if not dirs:
        await _reply(message, i18n.t("cmd.clear_attach_all_none"))
        return
    mode = (config.DELETE_MODE or "trash").lower()
    where = i18n.t("cmd.trash") if mode == "trash" else i18n.t("cmd.permanent")
    msg = i18n.t("cmd.clear_attach_all_done", count=count, size=_fmt_bytes(size),
                 where=where, projects=", ".join(names))
    if errs:
        msg += "\n" + i18n.t("cmd.clear_attach_err", e="; ".join(errs))
    await _reply(message, msg)


async def _clear_all(message, root: Path, user_id: int):
    """/clear all: reset EVERY project of the current root — attachments plus
    the bot's agent sessions. TUI/terminal sessions stay untouched: only the
    ids stored in chat_sessions (all users' state) are deleted. One summary
    reply; NO agent call — unlike plain /clear, which launches the agent to
    reset its context (here a fresh session simply starts with the next
    message, so resetting is pure state work).
    """
    bot_sids = store.all_chat_session_ids()
    projects = store.list_projects(user_id, root=root)
    deleted: set[str] = set()
    errors: list[str] = []
    # One session-list/file-check per project, in parallel: a big root (many
    # project folders) must not serialize dozens of CLI calls behind one user.
    results = await asyncio.gather(
        *[asyncio.to_thread(backends.clear_project_sessions, p, bot_sids)
          for p in projects],
        return_exceptions=True,
    )
    for p, res in zip(projects, results):
        if isinstance(res, BaseException):
            errors.append(f"{p.name}: {res}")
            continue
        sids, errs = res
        deleted |= sids
        errors += [f"{p.name}: {e}" for e in errs]
    # Revival guard FIRST: bump every chat's generation before the prune, so
    # chats whose session was just deleted from state are guarded too — a run
    # in flight must not write any of the deleted sessions back.
    for k in store.all_chat_session_keys():
        bump_run_gen(k)
    bump_run_gen(session_key(message.chat.id, sandbox))
    if deleted:
        store.prune_chat_sessions(deleted)
    dirs, count, size, names, att_errs = _delete_all_attachments(root, user_id)
    errors += att_errs
    if not deleted and not dirs:
        await _reply(message, i18n.t("cmd.clear_all_none"))
        return
    mode = (config.DELETE_MODE or "trash").lower()
    where = i18n.t("cmd.trash") if mode == "trash" else i18n.t("cmd.permanent")
    if dirs:
        msg = i18n.t("cmd.clear_all_done",
                     sessions=len(deleted), count=len(dirs), files=count,
                     size=_fmt_bytes(size), where=where,
                     projects=", ".join(names))
    else:
        msg = i18n.t("cmd.clear_all_sessions_only", sessions=len(deleted))
    if errors:
        msg += "\n" + i18n.t("cmd.clear_all_err", e="; ".join(errors))
    await _reply(message, msg)


async def _attach_size_all(message, root: Path, user_id: int):
    """/attachsize all: a report over the attachments of EVERY project of the root.

    Only projects that actually hold files are listed, plus the overall totals.
    """
    rows = []
    count = 0
    size = 0
    for d in _attach_dirs(root, user_id):
        if not any(d.iterdir()):
            continue
        n = len([p for p in d.rglob("*") if p.is_file()])
        s = _dir_size(d)
        count += n
        size += s
        rows.append(f"{d.parent.name}: {n}, ~{_fmt_bytes(s)}")
    if not rows:
        await _reply(message, i18n.t("cmd.attach_size_all_none"))
        return
    await _reply(message, i18n.t("cmd.attach_size_all", count=count,
                                 size=_fmt_bytes(size), projects="\n".join(rows)))