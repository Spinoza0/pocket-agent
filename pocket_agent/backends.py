"""Agent backends — how each supported agent CLI is launched, parsed and resumed.

One backend per installation, chosen by config.AGENT_BACKEND ("claude" or
"opencode"). A backend provides four things:

  build_command          — argv for ONE agent call (prompt, resume id, files);
  parse_output            — the CLI's stdout events -> text + session id;
  handle_clear            — /clear handling (None = the CLI resets the context itself);
  clear_project_sessions  — /clear all: delete the bot's sessions of ONE project
                           (TUI/foreign sessions untouched); unknown backends no-op.

Session continuation is per chat: each chat continues the session id the bot
stores in its own state (UserState.chat_sessions). Sessions started by the bot
remain visible in the agent's TUI (claude: ~/.claude/projects JSONL files;
opencode: the shared background-service database), but sessions started in the
TUI are NOT picked up automatically — a chat keeps its own conversation.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import config, i18n
from .attach import _delete_path


@dataclass
class AgentResult:
    text: str = ""
    session_id: str = ""
    raw_lines: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    exit_code: int = 0


def _gender_prompt(gender: str) -> str:
    return i18n.t(f"gender.prompt_{gender}")


def _system_prompt() -> str:
    """The system parts merged into one string (user prompt + attachment rule +
    long-task rule + quote-context rule + gender hint). The claude backend sends
    them via a single --append-system-prompt (the CLI keeps only the LAST such
    flag and drops the earlier ones), the opencode backend has no system-prompt
    flag at all and prepends them to the user prompt instead."""
    parts = [
        config.AGENT_SYSTEM_PROMPT,
        config.ATTACHMENT_SYSTEM_PROMPT,
        # The long-task rule is only meaningful while the idle timeout exists —
        # with AGENT_TIMEOUT_SECONDS=0 nothing is killed for silence.
        config.LONG_TASK_SYSTEM_PROMPT if config.AGENT_TIMEOUT_SECONDS > 0 else "",
        config.QUOTE_CONTEXT_SYSTEM_PROMPT,
        _gender_prompt(config.AGENT_GENDER) if config.AGENT_GENDER else "",
    ]
    return "\n\n".join(p for p in parts if p)


# ---------------------------------------------------------------------------
# Attachments: files the model can take vs prompt-text notes
# ---------------------------------------------------------------------------

# The agent model takes TEXT and IMAGES only (the gufo model config declares
# capabilities.input = ["text", "image"]; verified 2027-01-01 with a full
# attachment-type matrix against both backends). Any other file passed as an
# attachment produces noise instead of content:
#   - opencode v2.7.0 checks each --file's type against the model capabilities
#     and injects `ERROR: Cannot read <f> (this model does not support X input).
#     Inform the user.` for video/audio/pdf — the agent either reports that
#     error to the user or works around it silently;
#   - opencode also silently DROPS some types (zip: the agent saw no attachment
#     at all and had to discover the file by listing the directory);
#   - claude forwards the file, but the model still cannot see/hear video or
#     audio, so the agent decodes them with shell tools anyway.
# One rule for both backends: IMAGES go as files (the model sees them),
# EVERYTHING ELSE goes as a prompt-text reference (path + size) — the
# processing METHOD is left to the agent (platform-specific; the matrix
# showed it works out the method on its own in every video/audio case).
_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"})
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".m4v"})
_AUDIO_EXTS = frozenset({".ogg", ".opus", ".mp3", ".wav", ".m4a", ".flac", ".aac", ".amr"})


def _is_image(p: Path) -> bool:
    return p.suffix.lower() in _IMAGE_EXTS


def _attachment_manual_note(paths: list[Path]) -> str:
    """The prompt block for attachments NOT passed as files (everything except
    images). Agent-facing technical text (like _opencode_oversized_note) — no
    locale keys, one default. Minimal contract only: the file was NOT attached,
    here is its path and size, process it from disk yourself. The processing
    METHOD is deliberately left out — it is platform- and user-specific (the
    agent has its own tools and the user's global AGENTS.md; hardcoding ffmpeg/
    STT recipes here would leak one platform's setup into a public repo), and
    the attachment-type matrix (2027-01-01) showed the agent works out the
    method on its own in every video/audio case."""
    lines = []
    for p in paths:
        try:
            size = f" ({p.stat().st_size / (1024 * 1024):.1f} MiB)"
        except OSError:
            size = ""
        lines.append(f"- {p}{size}")
    return ("[Attachments NOT passed as files — process each yourself from "
            "disk:]\n" + "\n".join(lines))


# ---------------------------------------------------------------------------
# claude backend
# ---------------------------------------------------------------------------

def _claude_build_command(
    prompt: str,
    cwd: Path,
    resume_session_id: Optional[str],
    command_args: Optional[str],
    image_paths: Optional[list[Path]],
) -> list[str]:
    """Build the argv for the claude CLI.

    - With resume_session_id we continue a SPECIFIC session via --resume <id>.
      An explicit --resume is more reliable than --continue: interactive `claude
      -c` can't find sessions created via -p (--print), while --resume <id> always
      finds them.
    - Without an id — just a fresh -p request: a new session.
    - command_args — overrides the args set (for a model switch when unavailable).
      None — the base config.COMMAND_ARGS are used.
    """
    final_prompt = prompt.strip()
    image_paths = image_paths or []
    # Only images go as @links (the model sees them); everything else goes as a
    # prompt-text note with a processing hint — see the attachment-rule comment
    # above (opencode injects an "unsupported input" error for non-images; the
    # model cannot see/hear them anyway).
    img_refs = [p for p in image_paths if _is_image(p)]
    manual = [p for p in image_paths if not _is_image(p)]
    if img_refs:
        # Add file mentions as @links — this is exactly how Claude recognizes an
        # attachment in a prompt (also in -p mode). The format "path" in quotes
        # WITHOUT @ does NOT work: the model sees plain text about a file and
        # doesn't get the image (verified: with @ the image is described correctly,
        # without @ Claude tries to read the file via Read/bash). Claude figures
        # out the type by the extension itself.
        refs = [f"@{p}" for p in img_refs]
        if final_prompt:
            final_prompt = final_prompt + i18n.t("runner.files_attached", refs=", ".join(refs))
        else:
            # No prompt (image without a caption): give Claude only the @links,
            # without text — it sees the attachment itself and keeps it in the
            # session context. We don't add the "Files (attached)" note, so it
            # isn't taken as a task.
            final_prompt = " ".join(refs)
    if manual:
        note = _attachment_manual_note(manual)
        final_prompt = f"{final_prompt}\n\n{note}" if final_prompt else note

    cmd = [config.AGENT_COMMAND]
    args = config.COMMAND_ARGS if command_args is None else command_args
    cmd += shlex.split(args)
    cmd += ["--print", final_prompt]
    if resume_session_id:
        # Continue a specific session. --resume picks up both the context and the
        # permissions/history of exactly this id (unlike --continue, which is keyed
        # to the index of interactive sessions and may not find a session created
        # via -p).
        cmd += ["--resume", resume_session_id]
    # Auto mode: the bot runs Claude non-interactively (-p), and nobody can answer
    # a permission prompt from the terminal. So we pass the mode from settings
    # (default bypassPermissions — full auto). Otherwise in -p claude prints a
    # question ("What do you allow?") and hangs until the timeout without an
    # answer. The value comes from config, so it can be changed (e.g. acceptEdits)
    # without editing code.
    if config.AGENT_PERMISSION_MODE:
        cmd += ["--permission-mode", config.AGENT_PERMISSION_MODE]
    joined = _system_prompt()
    if joined:
        cmd += ["--append-system-prompt", joined]
    cmd += [
        "--output-format", "stream-json",
        "--verbose",
    ]
    return cmd


def _claude_parse(lines: Iterable[str]) -> AgentResult:
    res = AgentResult()
    text_parts: list[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        res.raw_lines.append(line)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        event_type = event.get("type")
        if event_type == "system":
            sub = event.get("subtype")
            res.session_id = event.get("session_id") or res.session_id
            if sub == "init":
                continue
        elif event_type == "assistant":
            content = event.get("message", {}).get("content", [])
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    tname = block.get("name", "")
                    res.tools.append(tname)
        elif event_type == "user":
            # There may be a tool_result here; not needed for the readable text
            continue
        elif event_type == "result":
            if not text_parts:
                text = event.get("result", "")
                if text:
                    text_parts.append(text)
            res.session_id = event.get("session_id") or res.session_id
            res.exit_code = int(event.get("is_error") or 0)

    res.text = "\n\n".join(p for p in text_parts if p.strip()).strip()
    return res


# ---------------------------------------------------------------------------
# opencode backend
# ---------------------------------------------------------------------------

def _opencode_list_sessions(cwd: Path, max_count: int = 1000) -> list[str]:
    """The project's top-level session ids, newest first ([] on any failure).

    `opencode session list` prints the project's top-level sessions, newest
    first. All opencode clients (TUI, `run`, `serve`) share ONE background
    service and its database (~/.local/share/opencode/opencode.db), so a
    session started in the terminal appears here and `run -s <id>` continues
    it — and vice versa. The default cap is high on purpose: /clear all must
    see old sessions too, and the CLI's own default (-n 100) may miss them.
    """
    cmd = [config.AGENT_COMMAND, "session", "list", "--format", "json",
           "-n", str(max_count)]
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    try:
        sessions = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(sessions, list):
        return [str(s["id"]) for s in sessions
                if isinstance(s, dict) and s.get("id")]
    return []


def _opencode_latest_session(cwd: Path) -> Optional[str]:
    """The newest opencode session id of the project directory, or None."""
    sids = _opencode_list_sessions(cwd, max_count=1)
    return sids[0] if sids else None


# `opencode run --file` rejects files larger than 10 MiB outright (exit 1,
# "Cannot attach a directory, special file, or file larger than 10 MiB: ..."),
# which kills the whole agent run (issue seen 2026-12-31 with a quoted video;
# the 2027-01-01 attachment matrix confirmed it for images too — an 87 MiB
# PNG). The check runs for IMAGES only — non-images are excluded from --file
# by TYPE before it (the unified attachment rule, AGENTS.md) and get the
# minimal note instead.
_OPENCODE_FILE_MAX_BYTES = 10 * 1024 * 1024


def _opencode_oversized_note(paths: list[Path]) -> str:
    """The prompt block listing the attachments too large for --file.

    Agent-facing technical text (like ATTACHMENT_SYSTEM_PROMPT) — no locale
    keys, one default. Minimal contract only: the file is NOT attached, here
    is its path and size — the processing METHOD is left to the agent (it has
    its own tools and the user's config prompts; hardcoding recipes here would
    leak one platform's setup into a public repo).
    """
    lines = [f"- {p} ({p.stat().st_size / (1024 * 1024):.1f} MiB)" for p in paths]
    return ("[Large attachments — over the 10 MiB file limit, NOT passed as "
            "files; they are in your working directory, read them yourself:\n"
            + "\n".join(lines))


def _opencode_build_command(
    prompt: str,
    cwd: Path,
    resume_session_id: Optional[str],
    command_args: Optional[str],
    image_paths: Optional[list[Path]],
) -> list[str]:
    """Build the argv for `opencode run`.

    --auto auto-approves permissions: the bot has no terminal, so nobody could
    answer a permission prompt (the opencode analogue of claude's
    bypassPermissions; AGENT_PERMISSION_MODE is claude-only and ignored here).
    `opencode run` has no system-prompt flag, so the system parts are prepended
    to the user prompt instead (see _system_prompt).
    """
    cmd = [config.AGENT_COMMAND]
    args = config.COMMAND_ARGS if command_args is None else command_args
    cmd += shlex.split(args)
    cmd += ["run", "--format", "json", "--auto"]
    if resume_session_id:
        cmd += ["--session", resume_session_id]
    oversized: list[Path] = []
    manual: list[Path] = []
    for p in image_paths or []:
        if not _is_image(p):
            # Non-image (video/audio/pdf/...) — the model takes text and images
            # only; --file would inject an "unsupported input" error (or be
            # silently dropped). The prompt note carries the path + hint instead.
            manual.append(p)
            continue
        try:
            too_big = p.stat().st_size > _OPENCODE_FILE_MAX_BYTES
        except OSError:
            # stat failed — keep the old behavior: pass --file and let
            # opencode complain about the file itself.
            too_big = False
        if too_big:
            oversized.append(p)
        else:
            cmd += ["--file", str(p)]
    text = prompt.strip()
    joined = _system_prompt()
    if joined:
        text = f"{joined}\n\n{text}" if text else joined
    if oversized:
        note = _opencode_oversized_note(oversized)
        text = f"{text}\n\n{note}" if text else note
    if manual:
        note = _attachment_manual_note(manual)
        text = f"{text}\n\n{note}" if text else note
    # An empty message is allowed when files are attached (opencode run [message])
    if text:
        cmd.append(text)
    return cmd


def _opencode_parse(lines: Iterable[str]) -> AgentResult:
    """Parse the `--format json` event stream (one JSON object per line).

    Every event carries sessionID; answer text lives in the "text" parts.
    """
    res = AgentResult()
    text_parts: list[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        res.raw_lines.append(line)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        sid = event.get("sessionID")
        if sid:
            res.session_id = str(sid)
        # Fatal launch errors arrive as a top-level event, NOT inside a
        # "part": {"type":"error","error":{"type":"unknown","message":"..."}}.
        # Surface the message as the answer text — otherwise the user only
        # gets "(empty response)" while the journal holds the real reason.
        if event.get("type") == "error":
            err = event.get("error")
            msg = err.get("message") if isinstance(err, dict) else None
            if msg:
                text_parts.append(str(msg))
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            text = part.get("text", "")
            if text:
                text_parts.append(text)
        elif ptype == "tool":
            tname = part.get("tool", "")
            if tname:
                res.tools.append(tname)

    res.text = "\n\n".join(p for p in text_parts if p.strip()).strip()
    return res


def _opencode_clear(cwd: Path, sid: Optional[str] = None) -> AgentResult:
    """/clear for opencode: sessions are immutable, so delete the current one.

    sid — the session to delete (the chat's own, from the per-chat state); when
    absent, the directory's latest session is used. The next message then finds
    no session and starts a new one. The returned result has empty text on
    purpose — the handlers turn an empty /clear answer into the localized
    "context cleared" message (handlers.clear_done_prompt).
    """
    sid = sid or _opencode_latest_session(cwd)
    if sid:
        try:
            subprocess.run(
                [config.AGENT_COMMAND, "session", "delete", sid],
                cwd=str(cwd), capture_output=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return AgentResult()


# ---------------------------------------------------------------------------
# /clear all — reset a root's projects (bot's sessions only, no agent call)
# ---------------------------------------------------------------------------

def _claude_session_file(cwd: Path, sid: str) -> Path:
    """The claude transcript file of one session: ~/.claude/projects/<slug>/<sid>.jsonl.

    The slug is the cwd with "/" replaced by "-" — verified against
    claude 2.1.358 (2026-12-30): /home/user/proj -> -home-user-proj, and the
    file name is exactly the session_id the CLI reports in its JSON output.
    If claude ever changes the encoding, the check simply misses and nothing
    is deleted — a stale session, not data loss.
    """
    return (Path.home() / ".claude" / "projects"
            / str(cwd).replace("/", "-") / f"{sid}.jsonl")


def _claude_clear_all(cwd: Path, bot_sids: set[str]) -> tuple[set[str], list[str]]:
    """/clear all for claude: delete the transcript files whose ids the bot
    stores (chat_sessions); TUI sessions (other .jsonl files) stay untouched.
    The claude CLI has no per-session transcript delete (`claude rm` keeps the
    conversation, `claude purge` wipes the whole project incl. TUI sessions),
    so the file check is the only way to keep the TUI untouched."""
    deleted: set[str] = set()
    errors: list[str] = []
    for sid in bot_sids:
        f = _claude_session_file(cwd, sid)
        if not f.is_file():
            continue
        try:
            _delete_path(f)
            deleted.add(sid)
        except Exception as e:
            errors.append(f"{sid}: {e}")
    return deleted, errors


def _opencode_clear_all(cwd: Path, bot_sids: set[str]) -> tuple[set[str], list[str]]:
    """/clear all for opencode: list the project's sessions and delete ONLY
    the ones whose ids the bot stores (chat_sessions) — TUI/foreign sessions
    stay untouched. `session delete` also removes the session's children."""
    if not bot_sids:
        return set(), []
    deleted: set[str] = set()
    errors: list[str] = []
    for sid in _opencode_list_sessions(cwd):
        if sid not in bot_sids:
            continue
        try:
            proc = subprocess.run(
                [config.AGENT_COMMAND, "session", "delete", sid],
                cwd=str(cwd), capture_output=True, timeout=15,
            )
            if proc.returncode != 0:
                errors.append(f"{sid}: rc={proc.returncode}")
            else:
                deleted.add(sid)
        except (OSError, subprocess.SubprocessError) as e:
            errors.append(f"{sid}: {e}")
    return deleted, errors


def clear_project_sessions(cwd: Path, bot_sids: set[str]) -> tuple[set[str], list[str]]:
    """/clear all interception for ONE project directory (called per project
    under the root, in a thread). Deletes the bot's own sessions (ids from
    chat_sessions) and returns (deleted_ids, errors). Unknown backends: a
    deliberate no-op — the contract like handle_clear: a new backend either
    implements the reset or documents why it does nothing."""
    if config.AGENT_BACKEND == "opencode":
        return _opencode_clear_all(cwd, bot_sids)
    if config.AGENT_BACKEND == "claude":
        return _claude_clear_all(cwd, bot_sids)
    return set(), []


# ---------------------------------------------------------------------------
# dispatch by config.AGENT_BACKEND
# ---------------------------------------------------------------------------

def build_command(
    prompt: str,
    cwd: Path,
    resume_session_id: Optional[str] = None,
    command_args: Optional[str] = None,
    image_paths: Optional[list[Path]] = None,
) -> list[str]:
    if config.AGENT_BACKEND == "opencode":
        return _opencode_build_command(prompt, cwd, resume_session_id, command_args, image_paths)
    return _claude_build_command(prompt, cwd, resume_session_id, command_args, image_paths)


def parse_output(lines: Iterable[str]) -> AgentResult:
    if config.AGENT_BACKEND == "opencode":
        return _opencode_parse(lines)
    return _claude_parse(lines)


def describe_event(line: str) -> Optional[dict]:
    """Compact description of one agent stream line for the live status
    (/watch heartbeat, /status snapshot). Backend-independent: it detects the
    shape itself. Returns None for lines it doesn't understand.

    Shapes: {"kind": "tool", "name": ...} — the agent is doing something;
    {"kind": "init", "session_id": ...} — a session id appeared in the stream;
    {"kind": "result"} — the run is finishing.
    """
    try:
        event = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(event, dict):
        return None
    # claude stream-json events.
    etype = event.get("type")
    if etype == "system":
        sid = event.get("session_id")
        if event.get("subtype") == "init" and sid:
            return {"kind": "init", "session_id": str(sid)}
        return None
    if etype == "assistant":
        content = event.get("message", {}).get("content", [])
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                return {"kind": "tool", "name": str(block.get("name") or "?")}
        return None
    if etype == "result":
        return {"kind": "result"}
    # opencode json events: tool calls live in "part", session ids on every event.
    part = event.get("part")
    if isinstance(part, dict) and part.get("type") == "tool":
        return {"kind": "tool", "name": str(part.get("tool") or "?")}
    sid = event.get("sessionID")
    if sid:
        return {"kind": "init", "session_id": str(sid)}
    return None


def handle_clear(prompt: str, cwd: Path,
                 resume_session_id: Optional[str] = None) -> Optional[AgentResult]:
    """/clear interception. Returns None when the CLI handles /clear itself.

    claude resets its own session context via the /clear prompt, so it returns
    None (the prompt goes through the normal launch). opencode sessions cannot
    be reset in place — the current session is deleted instead. resume_session_id
    is the chat's own session (per-chat state); without it the directory's
    latest session is deleted.
    """
    if config.AGENT_BACKEND == "opencode" and prompt.strip() == "/clear":
        return _opencode_clear(cwd, resume_session_id)
    return None
