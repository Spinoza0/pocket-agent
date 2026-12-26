"""Interactive setup: create/edit config.env + secrets.env (issue #4).

Run by the setup.sh wrapper from the project root. Asks for settings by group
(mandatory and optional) and creates ~/.pocket-agent/config.env. The secret
values (API_ID, API_HASH, PHONE, PROXY) go into ~/.pocket-agent/secrets.env
(mode 600) next to it. If the files already exist they are not overwritten but
edited: a .bak copy is made, the current value shown (Enter — keep), replaced on
new input.
"""

from __future__ import annotations

import getpass
import shutil
import sys
from pathlib import Path
from typing import Callable, Optional

from . import i18n

from .commands import RESERVED_COMMANDS

# Config directory and config.env file (live in ~/.pocket-agent/, next to sandbox).
_CFG_DIR = Path.home() / ".pocket-agent"
_CFG_PATH = _CFG_DIR / "config.env"
# Secret values live here (mode 600), next to config.env — see SECRET_KEYS.
_SECRETS_PATH = _CFG_DIR / "secrets.env"

# Keys stored in secrets.env instead of config.env (the same list the
# one-time migration in migrations.py moves out of an existing config.env).
SECRET_KEYS = frozenset({"API_ID", "API_HASH", "PHONE", "PROXY"})

# Each setting: (key, mandatory?, default, hint for the prompt).
# required=True — the bot won't work without it (API_ID/API_HASH/PHONE/
# ALLOWED_USERS); the prompt marks it "(mandatory)". required=False may be left
# empty (Enter). Settings are grouped by meaning.
# Language codes offered for BOT_LANG — the actual available files in locale/.
BOT_LANG_CHOICES = i18n.available_langs()

# Valid values for the choice settings — validated against these (Enter keeps
# the current value if it's among them, else the default).
DEFAULT_CHOICES = {
    "KEEP_AWAKE": ["true", "false"],
    "AUTO_DELETE_ATTACH": ["true", "false"],
    "DELETE_MODE": ["trash", "permanent"],
    "AGENT_BACKEND": ["claude", "opencode"],
    "AGENT_PERMISSION_MODE": ["bypassPermissions", "acceptEdits", "plan", "default"],
    "AGENT_GENDER": ["male", "female"],
    "AUTH_CODE_MODE": ["auto", "sms", "call"],
}

GROUPS = [
    ("Language", [
        ("BOT_LANG", True, "en", "Bot language (Telegram + console)"),
        ("AGENT_GENDER", False, "male", "Agent's grammatical gender (male/female)"),
    ]),
    ("Telegram (mandatory)", [
        ("API_ID", True, "", "App ID (my.telegram.org/apps)"),
        ("API_HASH", True, "", "App hash (my.telegram.org/apps)"),
        ("PHONE", True, "", "Telegram account number, e.g. +79991234567"),
        ("PROXY", False, "", "Telegram proxy: tg://proxy?server=..&port=..&secret=.. (MTProxy) or tg://webproxy?server=..&secret=.. (Web proxy). Empty — direct connection"),
        ("AUTH_CODE_MODE", False, "auto", "Login code channel: auto (Telegram decides), sms, call"),
    ]),
    ("Access", [
        ("ALLOWED_USERS", True, "", "user_id of those the bot answers (comma-separated). Empty — bot is closed"),
        ("ALLOWED_CHAT_IDS", False, "", "chat_id where the bot answers. Empty — only Saved Messages"),
    ]),
    ("Agent launch", [
        ("AGENT_BACKEND", True, "claude", "Agent backend: claude or opencode (one per installation)"),
        ("AGENT_COMMAND", True, "claude", "Agent launch command (claude, opencode, or a wrapper, e.g. claude-cline)"),
        ("COMMAND_ARGS", False, "", "Extra args for AGENT_COMMAND (e.g. --provider openai-compatible)"),
        ("COMMAND_ARGS_ALTERNATIVE", False, "", "Alternative args to switch the model when it is unavailable"),
        ("AGENT_PERMISSION_MODE", False, "bypassPermissions", "Permission mode, claude backend only (bypassPermissions/acceptEdits/plan/default)"),
        ("AGENT_SYSTEM_PROMPT", False, "", "System prompt. Empty — default"),
    ]),
    ("Sandbox and projects", [
        ("SANDBOX_COMMAND", False, "@helpbot", "Trigger to run the sandbox in any chat, e.g. @helpbot"),
        ("SANDBOX_ROOT", False, "", "Sandbox folder (@helpbot). Empty — ~/.pocket-agent/sandbox"),
        ("PROJECTS_ROOT", True, "", "Root of projects the bot is allowed to work in"),
    ]),
    ("Behavior / cleanup", [
        ("AUTO_DELETE_ATTACH", False, "false", "Auto-delete an attachment after sending to the agent (true/false)"),
        ("DELETE_MODE", False, "trash", "Where to delete an attachment (trash/permanent)"),
        ("KEEP_AWAKE", False, "false", "Keep the laptop awake while the bot runs (true/false). Prevents sleep dropping the network and making the bot stop answering"),
        ("KEEP_AWAKE_COMMAND", False, "caffeinate -i -m", "Command + args to keep the system awake when KEEP_AWAKE is true. Empty or not on PATH — the bot runs without it"),
    ]),
]

# Settings not asked about (they have sensible defaults) — written as-is.
DEFAULTS = {
    "AGENT_TIMEOUT_SECONDS": "600",
    "MAX_PROMPT_LENGTH": "8000",
    "RETRY_LIMIT": "5",
    "RETRY_BASE_DELAY": "60",
    "RETRY_MAX_DELAY": "300",
    "RETRY_MULTIPLIER": "2.0",
    "MESSAGE_RETRY_LIMIT": "3",
    "MESSAGE_RETRY_DELAY": "2.0",
}


def _strip_inline_comment(val: str) -> str:
    """Strip a trailing ' # ...' comment from a value if it's outside quotes."""
    in_quote = False
    quote_char = ""
    for i, ch in enumerate(val):
        if ch in ('"', "'"):
            if not in_quote:
                in_quote, quote_char = True, ch
            elif ch == quote_char:
                in_quote = False
        elif ch == "#" and not in_quote and (i == 0 or val[i - 1].isspace()):
            return val[:i].rstrip()
    return val


def _reserved_collision(value: str) -> bool:
    """Whether a SANDBOX_COMMAND value shadows a reserved bot command.

    Strips leading '@' and '/', lowercases, and compares against RESERVED_COMMANDS
    (e.g. '/status', '@status', 'status' all collide with the '/status' command).
    """
    norm = value.strip().lstrip("@").lstrip("/").lower()
    return norm in RESERVED_COMMANDS


def _read_env_file(path: Path) -> dict[str, str]:
    """Read KEY=value pairs from an env file (if it exists)."""
    # Legacy configs stored the proxy under MT_PROXY and the agent settings
    # under CLAUDE_*; map them to the new keys here so the setup flow carries
    # the values over without the user re-entering them.
    legacy_keys = {
        "MT_PROXY": "PROXY",
        "CLAUDE_COMMAND": "AGENT_COMMAND",
        "CLAUDE_SYSTEM_PROMPT": "AGENT_SYSTEM_PROMPT",
        "CLAUDE_PERMISSION_MODE": "AGENT_PERMISSION_MODE",
        "CLAUDE_TIMEOUT_SECONDS": "AGENT_TIMEOUT_SECONDS",
    }
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not key:
            continue
        val = _strip_inline_comment(val.strip()).strip().strip('"').strip("'")
        result[legacy_keys.get(key, key)] = val
    return result


def _load_existing() -> dict[str, str]:
    """Read current values from config.env, overridden by secrets.env."""
    result = _read_env_file(_CFG_PATH)
    result.update(_read_env_file(_SECRETS_PATH))
    return result


def _sanitize(value: str) -> str:
    """Prepare a value for writing: wrap in quotes when it contains special chars."""
    value = value.strip()
    if value and any(ch in value for ch in ' "#\''):
        return f'"{value}"'
    return value


def _ask(key: str, hint: str, current: str, default: str, required: bool,
         choices: Optional[list[str]] = None) -> str:
    """Ask for a setting and return the value.

    key — the variable name (e.g. API_ID) shown in the prompt; hint — a
    description. current — the current value (editing), default — on creation.
    Enter — keep current (if any) or default. Returns the value.

    Secret keys (SECRET_KEYS) are typed without echo (like a password) when
    stdin is a terminal, and their current value is shown masked, so the
    secrets never appear on screen.

    If ``choices`` is given (e.g. available languages), it's shown as
    "(en, ru)" and the answer is validated to be one of them; Enter keeps the
    current value if it's one of the choices.
    """
    secret = key in SECRET_KEYS
    shown = current if current else default
    tag = i18n.t("setup.required_tag") if required else i18n.t("setup.optional_tag")
    if choices:
        header = i18n.t("setup.choices", options=", ".join(choices))
    else:
        header = ""
    shown_display = "••••" if secret and shown else shown
    if shown_display:
        prompt = header + i18n.t("setup.prompt_current", name=key, hint=hint, tag=tag, shown=shown_display)
    else:
        prompt = header + i18n.t("setup.prompt_empty", name=key, hint=hint, tag=tag)
    while True:
        try:
            # getpass only on a real terminal — piped input (tests, automation)
            # keeps using input().
            if secret and sys.stdin.isatty():
                inp = getpass.getpass(prompt).strip()
            else:
                inp = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print(i18n.t("setup.aborted"))
            raise SystemExit(1)
        if inp == "":
            return shown
        if choices and inp.lower() not in [c.lower() for c in choices]:
            print(i18n.t("setup.invalid_choice", options=", ".join(choices)))
            continue
        return inp


def _render_lines(values: dict[str, str]) -> list[str]:
    """Build config.env lines by group, with hint comments (secrets excluded)."""
    lines = [
        "# config.env — generated by the setup script (pocket_agent/setup.py).",
        "# Secret values (API_ID, API_HASH, PHONE, PROXY) — in secrets.env.",
        "# Full list of options and explanations — see config.env.example.",
        "",
    ]
    for title, settings in GROUPS:
        lines.append(f"# --- {title} " + "-" * max(1, 48 - len(title)))
        for key, _req, default, hint in settings:
            if key in SECRET_KEYS:
                continue
            val = _sanitize(values.get(key, default))
            lines.append(f"# {hint}")
            lines.append(f"{key}={val}")
        lines.append("")
    lines.append("# --- Other (defaults) " + "-" * 30)
    for key, val in DEFAULTS.items():
        lines.append(f"{key}={_sanitize(val)}")
    lines.append("")
    return lines


def _render_secrets_lines(values: dict[str, str]) -> list[str]:
    """Build secrets.env lines: only the SECRET_KEYS, with their hint comments."""
    lines = [
        "# secrets.env — generated by the setup script (pocket_agent/setup.py).",
        "# Secret values only — keep this file private (mode 600).",
        "",
    ]
    for _title, settings in GROUPS:
        for key, _req, default, hint in settings:
            if key not in SECRET_KEYS:
                continue
            val = _sanitize(values.get(key, ""))
            lines.append(f"# {hint}")
            lines.append(f"{key}={val}")
    lines.append("")
    return lines


def _write(path: Path, values: dict[str, str],
           renderer: Callable[[dict[str, str]], list[str]] = _render_lines,
           mode: Optional[int] = None) -> None:
    """Write an env file, making a .bak if it already exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        bak = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, bak)
        print(i18n.t("setup.bak_created", path=bak))
    path.write_text("\n".join(renderer(values)) + "\n", encoding="utf-8")
    if mode is not None:
        path.chmod(mode)
    print(i18n.t("setup.written", path=path))


def main() -> None:
    print(i18n.t("setup.title") + "\n")

    existing = _load_existing()
    if existing:
        print(i18n.t("setup.existing", path=_CFG_PATH) + "\n")
    else:
        print(i18n.t("setup.new", path=_CFG_PATH) + "\n")

    values: dict[str, str] = {}
    lang_choices: dict[str, list[str]] = {"BOT_LANG": BOT_LANG_CHOICES}
    for title, settings in GROUPS:
        print(i18n.t("setup.group_title", title=title))
        for key, required, default, hint in settings:
            current = existing.get(key, "")
            choices = lang_choices.get(key) or DEFAULT_CHOICES.get(key)
            # The launch-command default follows the chosen backend.
            if key == "AGENT_COMMAND":
                default = ("opencode"
                           if values.get("AGENT_BACKEND", "claude") == "opencode"
                           else "claude")
            values[key] = _ask(key, hint, current, default, required,
                               choices=choices)
            if key == "BOT_LANG" and values[key]:
                i18n.set_lang(values[key])
            if key == "SANDBOX_COMMAND":
                while values[key] and _reserved_collision(values[key]):
                    print(i18n.t("setup.invalid_sandbox_command"))
                    values[key] = _ask(key, hint, current, default, required)

    # KEEP_AWAKE=true requires a non-empty KEEP_AWAKE_COMMAND, otherwise the bot
    # can't keep the system awake and refuses to start — so re-prompt it.
    if values.get("KEEP_AWAKE", "").strip().lower() in ("true", "1", "yes"):
        ka = next((s for g in GROUPS for s in g[1] if s[0] == "KEEP_AWAKE_COMMAND"), None)
        if ka:
            _kk, _kreq, kdefault, khint = ka
            while not values.get("KEEP_AWAKE_COMMAND", "").strip():
                print(i18n.t("setup.need_keep_awake_command"))
                values["KEEP_AWAKE_COMMAND"] = _ask(
                    _kk, khint, existing.get(_kk, ""), kdefault, False)

    values.update(DEFAULTS)

    # Check mandatory params: if any is empty we don't save, but ask to fill it
    # in (otherwise the bot won't start).
    missing = [k for g in GROUPS for k, req, _d, _h in g[1]
               if req and not values.get(k)]
    if missing:
        print(i18n.t("setup.missing", missing=", ".join(missing)))
        print(i18n.t("setup.not_saved"))
        raise SystemExit(1)

    # Secrets go to secrets.env (mode 600), everything else to config.env.
    secrets_values = {k: v for k, v in values.items() if k in SECRET_KEYS}
    config_values = {k: v for k, v in values.items() if k not in SECRET_KEYS}
    print(i18n.t("setup.result", path=_CFG_PATH))
    _write(_CFG_PATH, config_values)
    _write(_SECRETS_PATH, secrets_values, renderer=_render_secrets_lines, mode=0o600)
    print(i18n.t("setup.done1"))
    print(i18n.t("setup.done2"))
    print(i18n.t("setup.done3"))


if __name__ == "__main__":
    main()