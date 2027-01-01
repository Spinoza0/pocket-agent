"""Launching the agent and parsing its output.

The bot runs the configured agent CLI (claude or opencode — see AGENT_BACKEND)
as a subprocess, parses its JSON stream and assembles human-readable text to
send back to Telegram. The per-backend details (argv, event parsing, session
storage) live in backends.py; this module owns the subprocess lifecycle
(streams, timeouts, process-group kill, registry for /kill).

It uses the command line rather than an SDK: the bot provides no interactive
terminal, so the call is a single pass. The command is configured in config.env
via AGENT_COMMAND and COMMAND_ARGS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sqlite3
import time
from pathlib import Path
from typing import Callable, Optional

from . import config, i18n
from .backends import AgentResult, build_command, handle_clear, parse_output

# Agent launch events (command, session id, errors) — to the log file.
logger = logging.getLogger("pocket_agent")


class _RunCapExceeded(Exception):
    """The wall-clock ceiling (AGENT_MAX_RUN_SECONDS) was hit while the run
    was still actively producing output."""


def _pick_wait(now, run_start, last_activity, idle_limit, cap_limit):
    """How long to wait for the process before the next check, and which
    limit (if any) has already been reached. Pure — unit-testable without a
    subprocess.

    Returns (seconds, fired): fired is "idle", "cap" or None. When both
    limits are reached, "cap" wins — the run gets the wall-clock report.
    """
    if cap_limit > 0 and now - run_start >= cap_limit:
        return (0.0, "cap")
    if idle_limit > 0 and now - last_activity >= idle_limit:
        return (0.0, "idle")
    waits = []
    if idle_limit > 0:
        waits.append(idle_limit - (now - last_activity))
    if cap_limit > 0:
        waits.append(run_start + cap_limit - now)
    if not waits:
        return (0.0, None)
    return (min(waits), None)


def _capture_session_id(line: str) -> Optional[str]:
    """Session id carried by one stream line, or None.

    Shapes seen in the wild: opencode `--format json` puts "sessionID" on every
    event; claude stream-json puts "session_id" on the system/init event. A
    resumed run may not re-announce it — resume_session_id covers that case.
    """
    try:
        event = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(event, dict):
        return None
    for key in ("sessionID", "session_id"):
        value = event.get(key)
        if value:
            return str(value)
    return None


def _latest_tool_state(session_id: str) -> Optional[dict]:
    """The opencode database's latest tool part of the session, parsed, or None.

    The agent stream only reports a tool when it FINISHES, so the DB is the
    only truth about "is a tool running right now". Read-only and fail-safe:
    a missing/locked/corrupt DB must never break the run — the caller then
    falls back to the plain idle kill.
    """
    try:
        with sqlite3.connect(f"file:{config.OPENCODE_DB}?mode=ro", timeout=2) as db:
            # time_created, NOT ordinal: ordinal is the part's position inside
            # its own message (many parts share ordinal=1, one message's last
            # part can outrank newer ones), so ORDER BY ordinal alone returns
            # an arbitrary stale part — observed 2027-01-01: /watch kept
            # showing a 3.5-hour-old text part.
            row = db.execute(
                "SELECT data FROM session_part "
                "WHERE session_id = ? AND type = 'tool' "
                "ORDER BY time_created DESC, ordinal DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        parsed = json.loads(row[0])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _tool_grace_seconds(
        state: Optional[dict], now_ms: float, limit_seconds: int) -> Optional[float]:
    """Remaining grace (sec) while the tool part is genuinely still working.

    Pure logic, unit-tested. None = no exemption (idle kills). A "running"
    part older than limit_seconds also gets None — a stale status (server
    crashed mid-tool, or a turn that ended without updating the part) must
    not exempt a truly hung run forever.
    """
    if not state or limit_seconds <= 0:
        return None
    tool_state = state.get("state")
    if not isinstance(tool_state, dict) or tool_state.get("status") != "running":
        return None
    time_info = state.get("time")
    created = time_info.get("created") if isinstance(time_info, dict) else None
    if not isinstance(created, (int, float)):
        return None
    remaining = limit_seconds - (now_ms - created) / 1000.0
    return remaining if remaining > 0 else None


async def _interrupt_server_session(session_id: Optional[str]) -> None:
    """Best-effort stop of the server-side agent turn.

    Killing the bot's subprocess does NOT stop the opencode server session:
    it keeps working, and its shell children (children of the pty daemon, not
    of the bot's process group) outlive the run — observed 2027-01-01: the
    chat session kept running and respawning tools for ~13 minutes after the
    bot killed the client. `opencode api session.interrupt` aborts the turn
    and kills the running tool's process (verified). Failures are swallowed:
    the run is already killed, this is only cleanup.
    """
    if config.AGENT_BACKEND != "opencode" or not session_id:
        return
    logger.info("Interrupting the server session %s (the run is being stopped)",
                session_id)
    try:
        proc = await asyncio.create_subprocess_exec(
            "opencode", "api", "session.interrupt",
            "--param", f"sessionID={session_id}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=20)
    except Exception:
        pass


async def run_agent(
    prompt: str,
    cwd: Path,
    resume_session_id: Optional[str] = None,
    image_paths: Optional[list[Path]] = None,
    proc_registry: Optional[set[int]] = None,
    command_args: Optional[str] = None,
    on_spawn: Optional[Callable[[int], None]] = None,
    on_event: Optional[Callable[[str], None]] = None,
) -> AgentResult:
    """Launch the agent with a prompt, return the result.

    resume_session_id — the session id to continue (claude --resume / opencode
    --session). If None — a new session starts (after the answer the id comes
    back in result.session_id).

    image_paths: paths to the attachment files. The claude backend appends them
    to the prompt as @links (Claude accepts @path as an attachment); the
    opencode backend passes them via --file.

    proc_registry: a pid set that tracks the COLLECTION of processes launched
    specifically by this bot. A pid is added on start and removed on exit. Using
    it the bot can kill ONLY its own processes (the /kill command) without
    touching foreign/manual agent sessions.

    command_args: overrides the argument set (model switch when unavailable).
    None — the base config.COMMAND_ARGS.

    on_spawn: called with the process pid right after the launch (the live run
    registry stores it so /stop can signal the process group).
    on_event: called with each non-empty stdout line as it arrives (the live
    status parsers extract tool names / session ids from it).
    """
    cwd = Path(cwd)
    if not cwd.exists():
        raise FileNotFoundError(i18n.t("runner.dir_not_exists", path=cwd))

    # /clear: claude resets its context itself (the prompt goes through the
    # normal launch below); opencode sessions are immutable — the backend
    # deletes the current session and returns an empty result, which the
    # handlers turn into the localized "context cleared" message.
    cleared = handle_clear(prompt, cwd, resume_session_id)
    if cleared is not None:
        logger.info("Cleared the current session in %s (opencode /clear)", cwd)
        return cleared

    # Prompt length limit — protection against giant messages
    if len(prompt) > config.MAX_PROMPT_LENGTH:
        raise ValueError(i18n.t("runner.prompt_too_long", len=len(prompt)))

    cmd = build_command(prompt, cwd, resume_session_id, command_args, image_paths)
    run_cwd = str(cwd)
    logger.info("Launching the agent in %s (args set: %s)", run_cwd, command_args or "base")

    # start_new_session=True — run the subprocess in its OWN session/group.
    # The wrapper may spawn child processes (e.g. its own proxy server and the agent
    # itself). If we kill only the parent (proc.kill()), the children become
    # orphaned (PPID→1) and keep hanging, holding downloaded files and ports.
    # Killing the whole GROUP (-pgid) removes them at once.
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=run_cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        # Inherit the environment so the agent picks up its own env
        env=os.environ.copy(),
    )
    # Register the cluster pid as "launched by this bot", so /kill can kill only
    # its own, not every agent process on the system.
    if proc_registry is not None:
        proc_registry.add(proc.pid)
    if on_spawn is not None:
        try:
            on_spawn(proc.pid)
        except Exception:
            pass

    out_lines: list[str] = []
    err_lines: list[str] = []
    # Monotonic time of the last output chunk, for the idle timeout.
    last_activity = time.monotonic()
    # Session id seen in the stream — needed to interrupt the server session
    # when the run is stopped (the bot's process-group kill does not stop it).
    live_session_id: Optional[str] = None

    async def _read(name, stream):
        """Read the stream in CHUNKS, not line by line.

        IMPORTANT: `async for raw in stream` in asyncio reads by line (readuntil)
        and fails with LimitOverrunError on VERY long lines (jsonl with
        --output-format stream-json, especially large hook contexts and responses
        with video attachments >64KB) → reading stops → the PIPE buffer overflows
        → the process blocks → the bot hangs until the timeout. So we read raw
        chunks and split into lines manually.
        """
        nonlocal last_activity
        nonlocal live_session_id
        buf = ""  # the tail of an incomplete line between chunks
        target = out_lines if name == "stdout" else err_lines
        try:
            while True:
                raw = await stream.read(65536)
                if not raw:
                    break
                last_activity = time.monotonic()
                buf += raw.decode(errors="replace")
                # Split by newlines; the last incomplete piece stays in buf.
                *parts, buf = buf.split("\n")
                target.extend(parts)
                # Live-status feed + session-id capture: each complete stdout
                # line goes to the caller's on_event (tool names / session ids
                # for /watch, /status); the first line carrying a session id
                # is remembered for the timeout paths.
                if name == "stdout":
                    for ln in parts:
                        if not ln.strip():
                            continue
                        if live_session_id is None:
                            live_session_id = _capture_session_id(ln)
                        if on_event is not None:
                            try:
                                on_event(ln)
                            except Exception:
                                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        if buf:
            target.append(buf)

    tasks = [
        asyncio.create_task(_read("stdout", proc.stdout)),
        asyncio.create_task(_read("stderr", proc.stderr)),
    ]

    def _kill_group():
        """Kill the whole process cluster (parent + children), leaving no orphans."""
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            return
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            # Fallback — kill at least the parent
            try:
                proc.kill()
            except Exception:
                pass

    # Two independent limits on the wait:
    #   idle — no output for AGENT_TIMEOUT_SECONDS (a truly stalled process);
    #   cap  — wall-clock ceiling AGENT_MAX_RUN_SECONDS regardless of output
    #          (a run that keeps writing forever: retry loop, toolchain loop).
    # 0 disables a limit.
    idle_limit = config.AGENT_TIMEOUT_SECONDS
    cap_limit = config.AGENT_MAX_RUN_SECONDS
    run_start = time.monotonic()

    try:
        if idle_limit > 0 or cap_limit > 0:
            while True:
                wait_s, fired = _pick_wait(
                    time.monotonic(), run_start, last_activity, idle_limit, cap_limit)
                if fired == "idle":
                    # Before killing: the stream reports a tool only when it
                    # finishes, so ONE long blocking tool looks exactly like a
                    # hang. Ask the opencode DB — if the session's latest tool
                    # is genuinely still running, wait out the remaining grace
                    # and re-evaluate; a tool outliving the limit (or a stale
                    # "running" status) falls through to the kill below.
                    state = (_latest_tool_state(live_session_id or resume_session_id)
                             if config.AGENT_BACKEND == "opencode" else None)
                    grace = _tool_grace_seconds(
                        state, time.time() * 1000.0, config.TOOL_RUN_LIMIT_SECONDS)
                    if grace is not None:
                        logger.info(
                            "Idle limit reached in %s but the session's tool "
                            "is still running — waiting %ss more", run_cwd, grace)
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=grace)
                            break  # the process finished during the grace
                        except asyncio.TimeoutError:
                            # Grace expired (or output arrived and the idle
                            # clock moved) — re-evaluate from the top; a tool
                            # now older than the limit gets no second grace.
                            continue
                    raise asyncio.TimeoutError
                if fired == "cap":
                    raise _RunCapExceeded()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=wait_s)
                    break  # process exited on its own
                except asyncio.TimeoutError:
                    # A window elapsed — but output may have arrived meanwhile
                    # (the idle clock resets), so re-evaluate instead of
                    # declaring a false positive.
                    continue
        else:
            await proc.wait()
    except _RunCapExceeded:
        _kill_group()
        await proc.wait()
        # Drain the streams so the proxy diagnostics end up in stderr
        await asyncio.gather(*tasks, return_exceptions=True)
        # The server-side turn is still alive — stop it too, or it keeps
        # working (and spawning shell children) after the client is dead.
        await _interrupt_server_session(live_session_id or resume_session_id)
        tail = _tail_stderr(err_lines, proc_pid=proc.pid, limit=8)
        res = AgentResult()
        logger.warning("Agent run exceeded the wall-clock cap (%ss) in %s",
                       cap_limit, run_cwd)
        res.text = i18n.t("runner.cap_exceeded", minutes=max(1, cap_limit // 60))
        # Mix in the cause from stderr, if the proxy left diagnostics.
        if tail:
            res.text += i18n.t("runner.timeout_diag", tail=tail)
        res.exit_code = 1
        return res
    except asyncio.TimeoutError:
        _kill_group()
        await proc.wait()
        # Drain the streams so the proxy diagnostics end up in stderr
        await asyncio.gather(*tasks, return_exceptions=True)
        # The server-side turn is still alive (killing the client does not
        # stop it — observed 2027-01-01) — interrupt it so the running tool
        # and any follow-up work die with the run.
        await _interrupt_server_session(live_session_id or resume_session_id)
        tail = _tail_stderr(err_lines, proc_pid=proc.pid, limit=8)
        res = AgentResult()
        logger.warning("Agent launch timed out in %s", run_cwd)
        res.text = i18n.t("runner.timeout")
        # Mix in the cause from stderr, if the proxy left diagnostics.
        if tail:
            res.text += i18n.t("runner.timeout_diag", tail=tail)
        res.exit_code = 1
        return res
    except asyncio.CancelledError:
        # The task was cancelled externally (e.g. command /kill) — kill the process
        # cluster so no orphaned children remain, and propagate the cancel further.
        _kill_group()
        await proc.wait()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Same reasoning as the timeout paths: the server turn must stop too.
        # BaseException — a second cancellation during the interrupt must not
        # swallow the original CancelledError being re-raised below.
        try:
            await _interrupt_server_session(live_session_id or resume_session_id)
        except BaseException:
            pass
        raise
    finally:
        # Remove the pid from the "launched by this bot" registry — process done/killed.
        if proc_registry is not None:
            proc_registry.discard(proc.pid)
        # Guaranteed to drain the streams
        await asyncio.gather(*tasks, return_exceptions=True)

    res = parse_output(out_lines)
    res.exit_code = proc.returncode or res.exit_code

    # If the process exited with an error but we got no readable text — show the
    # stderr tail, otherwise the bot silently returns emptiness instead of the cause.
    if res.exit_code != 0 and not res.text:
        tail = _tail_stderr(err_lines, proc_pid=proc.pid)
        if tail:
            res.text = i18n.t("runner.run_error", code=res.exit_code, tail=tail)
    if res.exit_code != 0:
        logger.error("Agent launch finished with code %s: %s", res.exit_code,
                     (res.text or "").splitlines()[0][:200] if res.text else "no text")
    return res


def _tail_stderr(err_lines: list[str], limit: int = 3, proc_pid: Optional[int] = None) -> str:
    """The last meaningful diagnostics lines.

    We take the stderr tail of the process; if it's empty, we additionally read
    the wrapper's log file (/tmp/claude-proxy-<pid>.log) where it writes the real
    cause of a failure (e.g. an authorization error or model unavailability).
    This matters: without it, on an auth/network failure the bot silently hangs
    until the timeout, and the cause is invisible.
    """
    lines = [ln.strip() for ln in err_lines if ln.strip()]
    # the proxy prints a banner + progress; take the tail and drop too-long ones
    tail = "\n".join(lines[-limit * 4:])[:600]
    if not tail and proc_pid:
        tail = _read_proxy_log(proc_pid)
    return tail


def _read_proxy_log(proc_pid: int) -> str:
    """Read the wrapper's fresh diagnostics log (if any).

    The log file is /tmp/claude-proxy-<pid>.log, where the wrapper redirects the
    output of its helper process. We're after the [ERROR] lines and the last few
    lines, not the banner/progress.
    """
    import glob
    # Look for the log by the process pid (bash wrappers) and "neighbor" ones if the pid moved
    candidates = [f"/tmp/claude-proxy-{proc_pid}.log"] + sorted(
        glob.glob("/tmp/claude-proxy-*.log"), key=os.path.getmtime, reverse=True
    )
    for path in candidates[:4]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        # ERROR lines and last INFO, dropping too-long/noisy ones
        errs = [ln for ln in content.splitlines()
                if "[ERROR]" in ln and ln.strip()]
        tail = ("\n".join(errs[-4:]) if errs else "\n".join(
            content.splitlines()[-6:]))
        tail = tail.strip()[:600]
        if tail:
            return tail
    return ""


# ---------------------------------------------------------------------------
# Utilities for Telegram handlers
# ---------------------------------------------------------------------------

# A marker line the agent prints in its answer for each file to send back as an
# attachment (see config.ATTACHMENT_SYSTEM_PROMPT).
_FILE_MARKER_RE = re.compile(r"\[FILE:\s*(.+?)\]")
# Fenced code block delimiter (``` or ~~~) — markers quoted inside a fence are
# examples, not real attachments.
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
# A placeholder path, not a file: "...", "..", "…", "<path>", "<relative-path...>"
_PLACEHOLDER_RE = re.compile(r"^(?:\.{2,}|…|<[^>]*>)$")


def _is_placeholder_path(raw: str) -> bool:
    return bool(_PLACEHOLDER_RE.match(raw.strip()))


def extract_file_markers(text: str) -> tuple[list[str], str]:
    """Split attachment markers out of the answer text.

    Returns (paths, clean_text): every "[FILE: <path>]" is captured (trimmed) and
    its marker line removed from the text that is shown to the user. A path may be
    a relative one (resolved against the working dir by the caller).

    Two kinds of false positives are ignored, both seen live:
    - markers inside fenced code blocks (``` ... ```): quoted examples;
    - placeholder paths like "[FILE: ...]" or "[FILE: <path>]": documentation
      snippets the agent quotes verbatim. They stay in the visible text.
    """
    if not text:
        return [], text or ""
    paths: list[str] = []
    clean_lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            clean_lines.append(line)
            continue
        if in_fence:
            clean_lines.append(line)
            continue
        real = [
            p for p in _FILE_MARKER_RE.findall(line)
            if not _is_placeholder_path(p)
        ]
        if real:
            paths.extend(p.strip() for p in real)
            # Drop the real markers but keep placeholders and surrounding text.
            rest = _FILE_MARKER_RE.sub(
                lambda m: "" if not _is_placeholder_path(m.group(1)) else m.group(0),
                line,
            ).strip()
            if rest:
                clean_lines.append(rest)
        else:
            clean_lines.append(line)
    return paths, "\n".join(clean_lines).strip()


def format_command_hint() -> str:
    mode = (config.DELETE_MODE or "trash").lower()
    where = i18n.t("cmd.trash") if mode == "trash" else i18n.t("cmd.permanent")
    return i18n.t("runner.command_hint", where=where, sandbox_cmd=config.SANDBOX_COMMAND)