"""One-time config.env migrations.

Each migration rewrites config.env in place when the launched version first reads
it. New migrations are appended to MIGRATIONS (in order) — the caller just invokes
run_migrations() and never needs to change main code. A migration runs once when
its marker is absent from the file; the marker is written back so it doesn't rerun.

Beyond the line rewrites, run_migrations() also moves the secret keys (API_ID,
API_HASH, PHONE, PROXY) from config.env into a separate secrets.env next to it
(mode 600) — see SECRET_KEYS and _migrate_secrets().
"""

import os
from pathlib import Path
from typing import Callable

# A migration's marker line we drop from the file once applied, so it turns the
# legacy key into the new one and never runs again.
_MARKER_PREFIX = "# migrated:"


def _rewrite(env_file: Path, rewrite: Callable[[list[str]], list[str]]) -> None:
    """Replace the file lines via rewrite(); leave it untouched on any error."""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    try:
        new_lines = rewrite(lines)
    except Exception:
        return
    try:
        env_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def _rename_key(lines, old: str, new: str, marker: str) -> list[str]:
    """Map a legacy KEY=... line to NEW_KEY=... once (checked by marker)."""
    if any(line.startswith(marker) for line in lines):
        return lines
    renamed = []
    done = False
    for line in lines:
        if line.split("#", 1)[0].strip().startswith(f"{old}=") and not done:
            renamed.append(line.replace(old, new, 1))
            renamed.append(marker)
            done = True
        else:
            renamed.append(line)
    return renamed


# Ordered list of one-time migrations. Each is (marker, apply(lines) -> lines).
MIGRATIONS: list[tuple[str, Callable[[list[str]], list[str]]]] = [
    # Legacy key MT_PROXY -> PROXY (kept for any old config from before the rename).
    ("# migrated: mt_proxy_to_proxy",
     lambda lines: _rename_key(lines, "MT_PROXY", "PROXY",
                               "# migrated: mt_proxy_to_proxy")),
    # Legacy CLAUDE_* keys -> AGENT_* (the bot drives claude or opencode, so the
    # agent settings are no longer named after claude).
    ("# migrated: claude_command_to_agent_command",
     lambda lines: _rename_key(lines, "CLAUDE_COMMAND", "AGENT_COMMAND",
                               "# migrated: claude_command_to_agent_command")),
    ("# migrated: claude_system_prompt_to_agent_system_prompt",
     lambda lines: _rename_key(lines, "CLAUDE_SYSTEM_PROMPT", "AGENT_SYSTEM_PROMPT",
                               "# migrated: claude_system_prompt_to_agent_system_prompt")),
    ("# migrated: claude_permission_mode_to_agent_permission_mode",
     lambda lines: _rename_key(lines, "CLAUDE_PERMISSION_MODE", "AGENT_PERMISSION_MODE",
                               "# migrated: claude_permission_mode_to_agent_permission_mode")),
    ("# migrated: claude_timeout_to_agent_timeout",
     lambda lines: _rename_key(lines, "CLAUDE_TIMEOUT_SECONDS", "AGENT_TIMEOUT_SECONDS",
                               "# migrated: claude_timeout_to_agent_timeout")),
]


def run_migrations(env_file: Path | None) -> None:
    """Apply any pending config.env migrations to env_file (no-op if None/absent)."""
    if env_file is None:
        return
    for marker, apply_fn in MIGRATIONS:
        _rewrite(env_file, apply_fn)
    # Last: the secret keys are moved out of config.env (after the renames above,
    # so a legacy MT_PROXY has already become PROXY by this point).
    _migrate_secrets(env_file)


# The secret keys that live in secrets.env (mode 600), not in config.env.
SECRET_KEYS = ("API_ID", "API_HASH", "PHONE", "PROXY")


def _migrate_secrets(env_file: Path) -> None:
    """Move the SECRET_KEYS lines from config.env into secrets.env (mode 0600).

    Idempotent by construction: after the move the keys are gone from config.env,
    so the migration never reruns. Keys already present in secrets.env keep their
    value there (the existing secrets.env wins). No-op when config.env holds none
    of the secret keys.
    """
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    kept: list[str] = []
    moved: list[tuple[str, str]] = []  # (key, original line)
    for line in lines:
        body = line.split("#", 1)[0].strip()
        key = body.split("=", 1)[0].strip() if "=" in body else ""
        if key in SECRET_KEYS:
            moved.append((key, line))
        else:
            kept.append(line)
    if not moved:
        return

    secrets_file = env_file.parent / "secrets.env"
    existing_keys: set[str] = set()
    out: list[str] = []
    if secrets_file.is_file():
        try:
            out = secrets_file.read_text(encoding="utf-8").splitlines()
            for ln in out:
                body = ln.split("#", 1)[0].strip()
                if "=" in body:
                    existing_keys.add(body.split("=", 1)[0].strip())
        except OSError:
            out, existing_keys = [], set()
    if out and out[-1].strip():
        out.append("")
    for key, line in moved:
        if key not in existing_keys:
            out.append(line)
    try:
        secrets_file.write_text("\n".join(out) + "\n", encoding="utf-8")
        secrets_file.chmod(0o600)
        env_file.write_text("\n".join(kept) + "\n", encoding="utf-8")
    except OSError:
        pass


def promote_env_legacy() -> None:
    """Mirror a legacy MT_PROXY env var into PROXY when PROXY is not set.

    For configs loaded before this rename the file is rewritten by run_migrations,
    but the in-process os.environ may still hold MT_PROXY only (e.g. variables set
    by hand, not from the file). Ensure the code reads PROXY.
    """
    old = os.getenv("MT_PROXY")
    if old and not os.getenv("PROXY"):
        os.environ["PROXY"] = old
        os.environ.pop("MT_PROXY", None)


if __name__ == "__main__":
    # Called from the launch script before the bot starts: python -m
    # pocket_agent.migrations <config.env>. Keeps config.env migration out of the
    # main code path so new migrations are added here, not in config.
    import sys

    if len(sys.argv) > 1:
        run_migrations(Path(sys.argv[1]))