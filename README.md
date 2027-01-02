# pocket-agent

**English** · [Русский](README.ru.md)

A Telegram bot for managing **coding agents** — [Claude Code](https://docs.anthropic.com/en/docs/claude-code) or [OpenCode](https://opencode.ai) (`AGENT_BACKEND`, one per installation). The bot runs as a **userbot (MTProto client)**, optionally through a **Telegram proxy** (MTProxy or Web proxy) — so it needs **no access to `api.telegram.org` (Bot API)**. The agent runs through its command line (`AGENT_COMMAND`; any wrapper works, extra flags via `COMMAND_ARGS`).

## Agent backends

| | `claude` (default) | `opencode` |
|---|---|---|
| Launch | `claude --print ... --output-format stream-json` | `opencode run --format json --auto` |
| Continue a session | `--resume <id>` | `--session <id>` |
| Where sessions live | `~/.claude/projects/<slug>/<id>.jsonl` | the shared OpenCode database |
| Terminal-started sessions | not picked up automatically | not picked up automatically |
| Bot-started sessions | visible in `claude --resume` / the CLI | visible in the OpenCode TUI |
| Attachments in | `@path` mentions in the prompt | `--file <path>` |
| Permissions | `AGENT_PERMISSION_MODE` (default `bypassPermissions`) | always `--auto` |
| `/clear` | the CLI resets the context; the bot forgets THIS CHAT's session too | the bot deletes THIS CHAT's session; the next message starts a new one |

**Sessions are per chat and per context** (regular vs sandbox `@helpbot` — separate keys), so the two never mix. `/clear`, `/switch`, `/new` forget that chat's session in the current context. Two messages in one chat run sequentially — the second waits for the first.

## How it works

```
Telegram account  (userbot)
     │  MTProto client [via PROXY, if set]
     ▼
 pocket_agent/  — handlers, commands, attachments, backends, runner
     ▼
 runner.py — subprocess: <AGENT_COMMAND> ...
     ▼
 the result is parsed and sent back to Telegram
```

- **Uniform answer format** — every bot message starts with `🤖`; attachment files carry the same caption. A markers-only answer sends the files alone; an explicit agent error goes out as the answer instead of a bare `(empty response)`.
- **"Thinking..." indicator** — sent immediately, before any download, so a large file never leaves you without feedback; a message arriving while the chat is busy shows "⏳ In queue" instead.
- **Simultaneous messages are merged** — everything arriving in one chat within a fixed 1.5 s window becomes ONE prompt (one block per message, with author and time) and ONE agent run. Attachments join the window; a failed download is reported per file. `/stop` cancels a package that has not launched yet.
- **Attachments: images as files, everything else as a prompt note** — the agent model takes text and images only, so images go as files (opencode `--file`, claude `@path`); video, audio, PDFs, archives and unknown types are named in the prompt with path and size — the agent works with them from disk itself. Files over 10 MiB are excluded the same way.
- **Attachments in replies** — the agent marks result files with `[FILE: <path>]`; the bot parses the markers and sends the files back (`.ogg`/`.opus` as voice; a square short mp4 automatically as a video note, re-encoded if needed).
- **Replies** — replying to a message feeds its content (text, author, attachments) to the agent as reference context. A command found inside a quote or a forward is data, not a directive — it is not executed.
- **Foreign commands do not run** — bot commands execute only when typed directly by an allowed account. Forwards are labeled with the original author; a caption you add to a forwarded post is treated as yours.
- **Author identification** — every prompt carries a `[Message from: ..., OWNER]` header, so owner-only rules in `AGENT_SYSTEM_PROMPT` apply reliably.
- **Run-result notifications** — a finished run is duplicated into the REQUESTER's private chat by a second, ordinary bot (`NOTIFY_BOT_TOKEN`): the chat name, the full answer, the attached files themselves and a link back. Bot messages push a notification; the userbot's own sends don't. Each requester presses /start to that bot once; command replies and hints stay silent.
- **Chatting through the notification bot** — the notification bot's private chat is a second input channel: a message typed there runs the agent, and the answer comes back into the SAME chat — no 🔔 duplicate, you are already there. Attachments work too: they are downloaded and sent to the agent, and the result files come back to that chat (a voice message rejected by your privacy settings arrives as a regular file). The conversation keeps its OWN session per user (separate from Saved Messages). Access follows `ALLOWED_USERS`.

## Install and setup

```bash
brew install Spinoza0/tap/pocket-agent
pocket-agent-setup   # asks parameters by groups, creates config.env + secrets.env
pocket-agent         # launch the bot (creates the venv and installs dependencies)
```

The setup writes the secrets (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) to `secrets.env` (mode 600, typed without echo) and edits existing files in place (`.bak` backup); `NOTIFY_BOT_TOKEN` is added there manually. Both scripts pick a suitable Python (≥3.10) via `lib/env.sh`.

### Migrating from claude-tg-bot

The data directory moved from `~/.claude-tg-bot` to `~/.pocket-agent`. Copy your `config.env` over — the `CLAUDE_*` keys are renamed automatically and the secrets move into `secrets.env` on first launch. The Telegram login session does not migrate: log in once more, or rename the old session file to `pocket-agent.session`.

## Configuring

`config.env` is looked up in two places: `~/.pocket-agent/config.env` first, then `<pocket-agent directory>/config.env`. The file is mandatory; without the secrets (`API_ID`/`API_HASH`/`PHONE`) the bot won't start.

### Secrets: `secrets.env`

The secret values live in `secrets.env` — next to `config.env`, mode 600, loaded after it and overriding it. A `config.env` still holding them is migrated automatically.

**Mandatory** — the bot exits without them:

- `API_ID`, `API_HASH` (secrets) — from [my.telegram.org/apps](https://my.telegram.org/apps)
- `PHONE` (secrets) — the Telegram account number
- `PROJECTS_ROOT` — the projects root the bot may work in

**Recommended** — the bot starts without them but restricts access:

- `ALLOWED_USERS` — Telegram user ids (how to find them below)
- `ALLOWED_CHAT_IDS` — the chat ids where the bot answers

**Optional** (defaults in `config.env.example`):

- `AGENT_BACKEND` — `claude` (default) or `opencode`.
- `PROXY` (secrets) — `tg://proxy?...` (MTProxy) or `tg://webproxy?...` (Web). Unset — direct connection.
- `NOTIFY_BOT_TOKEN` (secrets) — the notification bot (@BotFather); empty — notifications off. Every user who should receive them presses /start to it once.
- `AUTH_CODE_MODE` — login code channel: `auto` (default), `sms` or `call`. A userbot never receives an app-delivered code.
- `LOG_LEVEL` — journal verbosity: `error` | `warning` (default) | `info` | `debug`.
- `AGENT_COMMAND` / `COMMAND_ARGS` — the agent launch command and extra command-line arguments.
- `COMMAND_ARGS_ALTERNATIVE` — an alternative argument set for the model-switch fallback when the main model is unavailable; the bot alternates sets up to `RETRY_LIMIT` and notifies in chat.
- `AGENT_PERMISSION_MODE` — claude-only `--permission-mode` (default `bypassPermissions`; `acceptEdits` for caution).
- `AGENT_SYSTEM_PROMPT` — the agent's system prompt; merged with the built-in attachment/quote rules and the gender hint into one.
- `ATTACHMENT_SYSTEM_PROMPT` — overrides the built-in attachment/formatting rules entirely.
- `QUOTE_CONTEXT_SYSTEM_PROMPT` — overrides the quote/forward reference-data rule.
- `BOT_LANG` — `en` or `ru`.
- `AGENT_GENDER` — `male` | `female`.
- `SANDBOX_COMMAND` — the trigger string for the sandbox in any chat (default `@helpbot`).
- `SANDBOX_TRIGGER_SEPARATORS` — characters allowed right after the trigger (default: whitespace + `,;:!?—–.`).
- `SANDBOX_ROOT` — the sandbox directory (default `~/.pocket-agent/sandbox`).
- `AUTO_DELETE_ATTACH` — delete an attachment right after sending it to the agent (default `false`).
- `DELETE_MODE` — `trash` (default) or `permanent` for `/clearattach` and auto-deletion.
- `ATTACH_MAX_AGE_HOURS` — background cleanup age (default `24`; `0` = off).
- `ATTACH_CLEANUP_MODE` — where the background sweep deletes: `trash` or `permanent` (independent of `DELETE_MODE`).
- `AGENT_TIMEOUT_SECONDS` / `AGENT_MAX_RUN_SECONDS` — idle timeout (default 600) and wall-clock cap (default 10800) per run; 0 = no limit.
- `DOWNLOAD_TIMEOUT_SECONDS` — per-attempt Telegram download ceiling (default 120).
- `RETRY_LIMIT` / `RETRY_BASE_DELAY` / `RETRY_MAX_DELAY` / `RETRY_MULTIPLIER` — the connection-level retry scheme (default: 5 attempts, growing pauses up to a cap).
- `MESSAGE_RETRY_LIMIT` / `MESSAGE_RETRY_DELAY` — short-pause retries for message sends.

`BOT_LANG`, `AGENT_GENDER`, `SANDBOX_COMMAND`, `AUTH_CODE_MODE` and `LOG_LEVEL` are live — change them via `/config KEY=VALUE` (see Commands).

## How to find your user_id and chat id

**`ALLOWED_USERS`** — send @userinfobot any message; it replies with the `Id:` field.

**`ALLOWED_CHAT_IDS`** — in Saved Messages the `chat_id` equals the `user_id`. In a regular group @userinfobot shows the id without `-100` — enter it as is; for a supergroup/channel add the `-100` prefix. Several ids — comma-separated inside ONE pair of quotes:

```
ALLOWED_USERS="123456789"
ALLOWED_CHAT_IDS="-1001234567890,-1009876543210"
```

Empty `ALLOWED_CHAT_IDS` → the bot answers only in Saved Messages; filled → only in the listed chats.

## Launch and service

```bash
pocket-agent    # launch (creates .venv, installs dependencies, checks config)
```

If `KEEP_AWAKE=true`, the machine stays awake (`KEEP_AWAKE_COMMAND`, default `caffeinate -i -m`; on Linux set a working equivalent or leave it off).

`pocket-agent-service` installs the bot as a systemd user unit (Linux) or launchd LaunchAgent (macOS) — the same commands on both:

```bash
pocket-agent-service install      # preflight checks, write the service file, start
pocket-agent-service status|logs|stop|restart|uninstall
```

`install` refuses when `config.env` is missing, `AGENT_COMMAND` is not found on `PATH`, or the Telegram session is absent (run `pocket-agent` once interactively to log in). The service file points at the stable `pocket-agent` launcher, so `brew upgrade` + `pocket-agent-service restart` applies a new version. Boot start on Linux requires `sudo loginctl enable-linger $USER`.

**Logging** goes to the system journal (Linux: journald; macOS: `~/Library/Logs/pocket-agent.log`) — there are no log files, the journal is rotated by the system. Verbosity: `LOG_LEVEL` (default `WARNING`), `--log[=level]` for one run, `/config LOG_LEVEL=...` live. `pocket-agent --no-proxy` forces a direct connection, ignoring `PROXY` — a diagnostic switch.

On first login the client asks for a Telegram confirmation code (and the 2FA password, if enabled); afterwards `pocket-agent.session` is created.

## Commands

| Command | What it does |
| --- | --- |
| `/start` `/help` | Greeting + help |
| `/list` | List of projects (subfolders of `PROJECTS_ROOT`) |
| `/switch <name>` | Switch to an existing project |
| `/new <name>` | Create and activate a project |
| `/status` | Current project / path / session / live-run snapshot |
| `/config KEY=VALUE ...` | Change a live setting (BOT_LANG, AGENT_GENDER, SANDBOX_COMMAND, AUTH_CODE_MODE, LOG_LEVEL); no args — show them |
| `/kill` | Kill stuck runs now (rarely needed — hung runs stop automatically) |
| `/stop` | Stop THIS chat's running call (SIGINT → grace → SIGKILL); with a queue it asks in text: `/stop current` or `/stop all` |
| `/watch` | Live progress of THIS chat's run — one editable message, every minute; press again to turn off |
| `/clear` | `/clearattach` + forget THIS CHAT's session in the current context |
| `/clear all` | Reset EVERY project under the root: attachments + the bot's sessions (TUI untouched) |
| `/clearattach` | Delete the current project's attachments (per `DELETE_MODE`); `all` — all projects |
| `/attachsize` | Count and size of the current project's attachments; `all` — all projects |
| `@helpbot <text>` | Work in `SANDBOX_ROOT` from any chat (see below) |

**Hung runs stop automatically** — no agent output for `AGENT_TIMEOUT_SECONDS`, endless output past `AGENT_MAX_RUN_SECONDS`, or a silent download hang (`DOWNLOAD_TIMEOUT_SECONDS`). The chat always gets a report; `/kill` remains the manual "now" switch.

**`/stop` and `/watch` are per chat.** Telegram strips inline keyboards on user-account messages, so the stop flow is text-only by design. `/watch` shows how long the run has been going, which tool the agent uses now and its session id; it is deleted when the run ends. Both work in the sandbox context too.

A plain message launches the agent in the active project; an attachment is downloaded and sent with it (video notes as video, stickers as images, polls/geo/contacts as text descriptions).

## Sandbox in any chat (`@helpbot`)

Prefacing a message with the sandbox trigger routes it into the sandbox mode: its own project choice under `SANDBOX_ROOT`, separate from `PROJECTS_ROOT`. The sender must be in `ALLOWED_USERS`, but `ALLOWED_CHAT_IDS` does not apply — any chat works. Everything else (commands, attachments) behaves the same as in the regular mode.

## Limitations

- Single-pass mode (`claude -p` / `opencode run`) — no interactive TUI; code edits are request-response.
- One backend per installation; the agents share only the project's files, not sessions.
- The permission mode is a launch setting, not a chat command.
- `workers=1` — messages are processed sequentially; a long task may delay the next message.
- The tool set and the model come from the agent's own settings, not the bot.
- The opencode backend needs the OpenCode background service (the one the TUI uses); if it is unhealthy, session lookup fails and a new session starts.

## License

[MIT](LICENSE) © 2026 [Spinoza](https://github.com/Spinoza0). Third-party libraries keep their own licenses — see `LICENSE`.