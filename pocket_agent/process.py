"""Bot process management: single-instance, registry of launched the agent.

- Protection against two instances (one .session / SQLite) — process scanning
  plus an atomic lock file.
- Registry of the agent pid-groups launched BY THIS bot (_bot_proc_pids) and
  background asyncio tasks (_active_tasks) — for the /kill command.
"""

import asyncio
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import i18n

# Marker of a bot launch: the package starts as `python -m pocket_agent` (or
# via pocket_agent/__main__.py). By it we find ourselves in the process list.
_BOT_MODULE = "pocket_agent"

# Lock file to neutralize a RACE when two instances start nearly simultaneously.
# Created atomically (O_CREAT|O_EXCL) and removed after 2 seconds, so it does not
# accumulate junk on disk. After it expires, the process check carries the guard.
_LOCK_FILE = Path(__file__).resolve().parent.parent / "pocket-agent.lock"


def _get_bot_pids() -> list[int]:
    """PID of every running bot instance, except the current one.

    We scan `ps` over the whole system (not only children) to catch a bot started
    from any terminal/session. We match the actual package launch by a python
    interpreter (`python -m pocket_agent` or a path to __main__.py), not any
    mention in a shell command line (otherwise zsh/bash wrappers with
    `source`/heredoc produce false positives). We exclude ourselves.
    """
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except Exception:
        return []
    my_pid = os.getpid()
    pids: list[int] = []
    # Match ONLY a genuine bot process whose argv starts with a python
    # interpreter and runs `python -m pocket_agent` (or a path to __main__.py).
    # This excludes wrapper processes (caffeinate -i -m python -m pocket_agent,
    # zsh/bash -c "...") that merely contain the substrings: their first token is
    # not python, so they are not the bot and must not be "our other instance".
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == my_pid:
            continue
        cmd = parts[1]
        # First token must be a python interpreter (e.g. "python", "/usr/bin/python3",
        # ".../venv/bin/python") — a caffeinate/shell wrapper starts with something else.
        first = cmd.split(None, 1)[0].lower()
        if re.match(r"^(?:[^\s]*/)?python(?:3(?:\.\d+)?)?$", first):
            # and it must actually launch the bot module
            if re.search(rf"(?i)\b(?:-m\s+)?{re.escape(_BOT_MODULE)}(?:[\\/]__main__\.py)?\b|__main__\.py", cmd):
                pids.append(pid)
    return pids


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid still runs (os.kill(pid,0) probe)."""
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        # Signal unsupported — assume alive.
        return True


def _try_create_lock() -> bool:
    """Atomically create the lock file (O_CREAT|O_EXCL) with our PID.

    Returns True if we got the lock. False — if the file already exists and
    belongs to a LIVE process (another instance is starting right now), and we
    should exit. If the existing lock is ORPHANED (its pid is dead — e.g. the
    bot was killed hard and didn't clean up), we take it over instead of being
    blocked forever.
    """
    def _grab() -> bool:
        try:
            fd = os.open(_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return False
        try:
            os.write(fd, str(os.getpid()).encode())
        finally:
            os.close(fd)
        return True

    try:
        if _grab():
            return True
        # The lock exists. If its pid is dead — it's stale; remove and re-take it.
        # An empty or unreadable lock is treated as stale too (observed
        # 2027-01-01: a restart raced the old instance's cleanup and the new
        # one blocked on a lock nobody owned). The steal window is a few
        # microseconds — the real concurrent start still blocks below.
        try:
            owner = int(_LOCK_FILE.read_text().strip())
        except (OSError, ValueError):
            owner = 0
        if owner == 0 or not _pid_alive(owner):
            try:
                _LOCK_FILE.unlink(missing_ok=True)
            except OSError:
                pass
            return _grab()  # if another instance grabbed it meanwhile — False
        return False  # owner alive — a real concurrent start, block
    except OSError:
        # Could not create it — not critical, rely on the process check.
        return True


def _schedule_lock_expiry(delay: float = 2.0) -> None:
    """Remove the lock file in the background after `delay` seconds, so it doesn't linger."""
    def _rm():
        try:
            if _LOCK_FILE.exists() and _LOCK_FILE.read_text().strip() == str(os.getpid()):
                _LOCK_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        import threading
        threading.Timer(delay, _rm).start()
    except Exception:
        pass


def acquire_single_instance() -> bool:
    """Check whether the bot is already running (processes + atomic lock file).

    Returns True if we may start; False — if the bot already runs (or is starting
    in parallel), and we should exit.

    Double protection against two instances (both share one .session / SQLite):
      1) An atomic lock file (created O_EXCL, removed after 2 s) — neutralizes
         the INSTANT race when two bots start at the same time.
      2) Process scanning — catches an ALREADY-RUNNING bot.
    """
    if not _try_create_lock():
        print(i18n.t("process.already_starting", name=_LOCK_FILE.name))
        return False
    _schedule_lock_expiry()

    # Then check the processes: if the bot has been running a while, don't start.
    others = _get_bot_pids()
    if others:
        print(i18n.t("process.already_running", pids=", ".join(map(str, others))))
        return False
    return True


# pid-groups of agent clusters LAUNCHED BY THIS BOT. Needed by /kill to kill
# only our own hung sessions, not every the agent on the system.
# Maintained in run_agent via the proc_registry param (add on spawn / discard on exit).
_bot_proc_pids: set[int] = set()

# Background asyncio tasks (agent calls). Kept so /kill can cancel them.
_active_tasks: set["asyncio.Task"] = set()


# --- Per-chat run registry: /stop, /watch and /status read it ----------------

@dataclass
class ChatRun:
    """Live state of the chat's currently running agent call. Registered by
    handlers._run_and_reply right after it takes the per-chat lock, removed in
    its finally. /stop acts on it, /watch updates it, /status snapshots it."""
    task: "asyncio.Task"
    started_at: float                   # time.monotonic() at registration
    gen: int                            # chat-run generation at start (revival guard)
    project: str = ""                   # project name, for /watch and /status
    pid: Optional[int] = None           # agent process pid (set via run_agent's on_spawn)
    last_event: str = ""                # last tool/event description from the stream
    session_id: str = ""                # session id seen in the stream (init event)
    stopped: bool = False               # /stop had to interrupt the process
    stop_requested: bool = False        # /stop was pressed for this run (any case)
    watching: bool = False              # /watch heartbeat is on for this run
    watch_msg: object = None            # the chat message the heartbeat edits
    watch_task: Optional["asyncio.Task"] = None


_chat_runs: dict[str, ChatRun] = {}
# Tasks per chat key (running + queued), in creation order — /stop cancels them.
_chat_run_tasks: dict[str, list["asyncio.Task"]] = {}
# Per-chat generation counter: /switch, /new and /clear all bump it while a run
# is in flight; the run then skips writing its session back, so a forgotten
# session is not revived by the run that was already under way.
_chat_run_gen: dict[str, int] = {}


def register_run(chat_key: str, task, project: str = "", gen: int = 0) -> ChatRun:
    run = ChatRun(task=task, started_at=time.monotonic(), gen=gen, project=project)
    _chat_runs[chat_key] = run
    return run


def get_run(chat_key: str) -> Optional[ChatRun]:
    return _chat_runs.get(chat_key)


def unregister_run(chat_key: str, run: ChatRun) -> None:
    if _chat_runs.get(chat_key) is run:
        del _chat_runs[chat_key]


def current_run_gen(chat_key: str) -> int:
    return _chat_run_gen.get(chat_key, 0)


def bump_run_gen(chat_key: str) -> int:
    g = current_run_gen(chat_key) + 1
    _chat_run_gen[chat_key] = g
    return g


def fmt_dur(secs: float) -> str:
    """Human-readable duration as "m:ss"."""
    s = max(0, int(secs))
    return f"{s // 60}:{s % 60:02d}"


def proc_alive(pid: int) -> bool:
    """True if the process still exists (a not-yet-reaped zombie counts as
    alive — the runner reaps it shortly). Used by /stop to tell a run that
    already finished from one that still needs interrupting."""
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


async def stop_run_process(pid: int, grace: float) -> bool:
    """Stop an agent process group the way ESC does: SIGINT, a grace period,
    then SIGKILL if the process is still alive. Returns True if the process
    exited on its own within the grace, False if it had to be killed."""
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return True  # already gone — nothing to stop
    try:
        os.killpg(pgid, signal.SIGINT)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + max(0.0, grace)
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)  # liveness probe
        except OSError:
            return True      # exited on its own — graceful stop
        await asyncio.sleep(0.5)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    return False


def _count_group(gid: int) -> int:
    """How many processes are in group `gid` (for the /kill report). 0 if empty."""
    try:
        out = subprocess.run(
            ["ps", "-o", "pid=", "-g", str(gid)],
            capture_output=True, text=True, timeout=2,
        )
        return len([ln for ln in out.stdout.splitlines() if ln.strip()])
    except Exception:
        return 1  # couldn't count — assume at least the process itself


def kill_bot_procs() -> tuple[int, list[str]]:
    """Kill all hung agent clusters launched by this bot.

    Works ONLY over the _bot_proc_pids registry (the pid groups the bot itself
    registered in run_agent), so foreign/manual agent sessions are untouched.
    Returns (how many PROCESSES were closed, list of errors).
    """
    killed = 0
    errors: list[str] = []
    for pid in list(_bot_proc_pids):
        try:
            # Count processes in the group BEFORE killing (for an honest report).
            pgid = os.getpgid(pid)
            n = _count_group(pgid)
            # Kill the whole group (parent + children), not only the parent.
            os.killpg(pgid, signal.SIGKILL)
            killed += n if n else 1
        except ProcessLookupError:
            # The process already exited on its own — not an error, count it.
            _bot_proc_pids.discard(pid)
            killed += 1
        except Exception as e:
            errors.append(f"pid {pid}: {e}")
    # Drop the killed pids from the registry so a repeated /kill is idempotent.
    for pid in list(_bot_proc_pids):
        try:
            os.kill(pid, 0)  # probe: is it still alive
        except ProcessLookupError:
            _bot_proc_pids.discard(pid)
    return killed, errors


def _start_bg(coro):
    """Run a coroutine as a background task and remember it for cancel via /kill.

    Keep a reference to the task so /kill can abort a hung the agent call.
    On completion the task removes itself from _active_tasks.
    """
    task = asyncio.get_running_loop().create_task(coro)
    _active_tasks.add(task)

    def _done(t):
        _active_tasks.discard(t)
        # Don't let unhandled exceptions surface "silently" into the event loop
        if not t.cancelled():
            try:
                t.exception()
            except asyncio.CancelledError:
                pass

    task.add_done_callback(_done)
    return task