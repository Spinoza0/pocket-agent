"""Logging: everything goes to stderr — the system journal carries it.

The bot writes no log files: every log record — bot events (launch, stop,
owner identification) and Pyrogram connection errors/retries — goes to stderr,
which under a service is carried by the system journal (journald on Linux,
~/Library/Logs/pocket-agent.log on macOS). `--log[=level]` only changes the
journal's verbosity (default WARNING). `log_line` writes plain one-shot console
messages the same way.
"""

from __future__ import annotations

import logging
import sys

# Log levels available via --log[=level]. The key is lowercased, so both 'info'
# and 'INFO' are accepted.
_LEVELS = {"error": logging.ERROR, "warning": logging.WARNING,
           "warn": logging.WARNING, "info": logging.INFO, "debug": logging.DEBUG}

# Default verbosity: warnings and errors only — the journal stays quiet.
# `--log=info` adds the connection lifecycle (connect/disconnect, session init);
# `--log=debug` adds per-packet noise.
_DEFAULT_LEVEL = logging.WARNING


def log_line(line: str) -> None:
    """Write an ordinary one-line message to stderr.

    The bot has no terminal UI: every console message is a plain line. Under a
    service (systemd/launchd) stderr goes to the journal / log file.
    """
    sys.stderr.write(line.rstrip("\n") + "\n")
    sys.stderr.flush()


def parse_no_proxy(argv: list[str]) -> bool:
    """Parse argv for the --no-proxy flag.

    Returns True when the bot must ignore the configured proxy even if one is
    set (a diagnostic/fallback switch — connect to Telegram directly).
    """
    return "--no-proxy" in argv


def parse_log_level(argv: list[str]) -> int | None:
    """The journal verbosity from the --log[=level] flag, or None if absent.

    `--log=X` sets the level (case-insensitive; unknown values fall back to the
    default); a bare `--log` — the default. None means "no flag": the caller
    falls back to config.LOG_LEVEL (the CLI flag overrides the config for one
    run).
    """
    for arg in argv:
        if arg == "--log":
            return _DEFAULT_LEVEL
        if arg.startswith("--log="):
            return _LEVELS.get(arg[len("--log="):].strip().lower(), _DEFAULT_LEVEL)
    return None


def level_by_name(name: str) -> int | None:
    """The logging level for a level name ('error'/'warning'/'warn'/'info'/
    'debug', case-insensitive), or None when unknown. The single source for
    LOG_LEVEL validation — config parsing, /config and the CLI all use it."""
    return _LEVELS.get((name or "").strip().lower())


def apply_level(name: str) -> bool:
    """Set the root logger's level live — no restart needed. False if unknown."""
    level = level_by_name(name)
    if level is None:
        return False
    logging.getLogger().setLevel(level)
    return True


def setup_journal_logging(level: int) -> None:
    """Route every log record (bot + Pyrogram) to stderr.

    basicConfig attaches the handler to the ROOT logger and only when root has
    none — Pyrogram's loggers propagate to root, so their warnings/errors reach
    the journal too. Under a service stderr is the journal; there are no files.
    """
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )