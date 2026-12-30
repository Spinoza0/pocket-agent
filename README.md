# pocket-agent

**English** · [Русский](README.ru.md)

A Telegram bot for managing **coding agents** — [Claude Code](https://docs.anthropic.com/en/docs/claude-code) or [OpenCode](https://opencode.ai). The agent is a configuration choice (`AGENT_BACKEND`), one per installation.

The bot runs as a **userbot (MTProto client)** via a **Telegram proxy** — an **MTProxy proxy** (`tg://proxy?...`) or a **Telegram Web proxy** (`tg://webproxy?...`) — so it **requires no access to `api.telegram.org` (Bot API)**. This lets you run the bot where the Bot API is blocked but an MTProto/Web proxy is a working channel.

Interaction with the agent goes through its **command line**. The exact command is configured in `config.env` (`AGENT_COMMAND`): the standard `claude` or `opencode` works, as does any wrapper — your own or a third-party one. Wrapper-specific flags are passed via `COMMAND_ARGS`.

## Agent backends

`AGENT_BACKEND` selects the agent: **`claude`** (default) or **`opencode`**. Everything else in the bot — Telegram transport, commands, attachments, sandbox, retries, console — is backend-independent.

| | `claude` | `opencode` |
|---|---|---|
| Launch | `claude --print ... --output-format stream-json` | `opencode run --format json --auto` |
| Continue a session | `--resume <id>` | `--session <id>` |
| Where sessions live | `~/.claude/projects/<slug>/<id>.jsonl` (CLI storage) | the shared OpenCode database (`~/.local/share/opencode/opencode.db`) |
| Session started in the terminal | NOT picked up automatically | NOT picked up automatically |
| Session started by the bot | visible in `claude --resume` / the CLI | visible in the OpenCode TUI session list |
| Attachments in | `@path` mentions in the prompt | `--file <path>` |
| Permissions | `AGENT_PERMISSION_MODE` (`bypassPermissions` by default) | always `--auto` (the setting is ignored) |
| System prompt | `--append-system-prompt` | prepended to the message (`opencode run` has no such flag) |
| `/clear` | the CLI resets the context itself; the bot forgets THIS CHAT's session too | the bot deletes THIS CHAT's session; the next message starts a new one |

**Session continuation is per chat and per context.** Each Telegram chat continues its own session stored in the bot's state (`state.json`, key: chat_id → session id). Sandbox (`@helpbot`) runs get a SEPARATE session per chat (key `chat_id:sandbox`) — a sandbox question never resumes the chat's regular conversation, and vice versa. A chat without a stored session starts a new one. `/clear`, `/switch`, `/new` forget that chat's session in the current context. Sessions started in the terminal are NOT picked up automatically. Bot-started sessions stay visible in the agent's TUI. The two agents do NOT share sessions — only the project's files. Two messages in one chat run sequentially — the second waits for the first agent run, so they can't merge into a single session.

## How it works

```
Telegram account  (userbot)
     │  MTProto client [via PROXY (MTProxy or Web proxy), if set]
     ▼
 pocket_agent/  — package: handlers (handlers), commands (commands), attach (attach),
                  status (status), backends (claude/opencode), runner (subprocess),
                  sessions (projects)
     ▼
 runner.py — subprocess: <AGENT_COMMAND> ... (per-backend argv)
     ▼
 the result is parsed and sent back to Telegram
```

- **Context** — each chat continues its own stored session (a new chat starts a new one); the bot resumes by id (claude: `--resume <id>`, not `--continue` — `claude -c` misses sessions created via `-p`; opencode: `--session <id>`). The current `session_id` is visible in `/status` and can be reused locally.
- **Uniform answer format** — every bot message starts with the «robot head» `🤖` and a space, then the text itself (`🤖 ...`). This visually separates any bot reply (the agent result, `/status`, `/help`, the "Thinking..." indicator) from ordinary messages in the chat. Attachment files (photo/video/voice/audio/document) carry the `🤖` caption — the same marker, so a file is never mistaken for a human's either. When an answer consists of attachment markers only, the files are sent alone — no empty text message.
- **Attachments in replies** — the agent works non-interactively and writes its result files to the working directory. Through `ATTACHMENT_SYSTEM_PROMPT` we ask it to save an image/video/audio/document it created into `.pocket_agent_attach` and mark it with a `[FILE: <path>]` line. The bot parses those markers, hides them from the visible text and sends the files back (photo/video/voice/audio/document by extension; `.ogg`/`.opus` go as a voice message). The files land in the same folder as downloaded attachments, so `/clearattach` cleans them too.
- **Replies** — when you reply to a message, the bot feeds the quoted message's content (its text, author and any attachments) to the agent as context, alongside your own text. It works in an allowed chat (regular project) or in any chat when you use the sandbox trigger (`@helpbot`). Replying to the bot's own answer continues the dialogue (the bot's answer becomes context); the bot never loops on its own messages.
- **Author identification** — every prompt the agent receives starts with a one-line identity header `[Message from: <name>, @<username>, id=<id> — OWNER]`; each quoted message in a reply context carries its author the same way. The `OWNER` tag marks the account the bot runs under (fetched via `get_me()` after connect), so owner-only rules in `AGENT_SYSTEM_PROMPT` (e.g. "disclose secrets only when the owner explicitly asks") can be applied reliably — the agent sees whose words are whose. If identification fails, prompts go out unmarked and the bot works as before.

## Install and setup

Install via [Homebrew](https://brew.sh) from the tap:

```bash
brew install Spinoza0/tap/pocket-agent
```

Then run the interactive setup (asks parameters by groups, creates or updates `~/.pocket-agent/config.env` and `secrets.env`) and launch the bot:

```bash
pocket-agent-setup   # setup: prompt for parameters, create or update config.env + secrets.env
pocket-agent         # launch the bot (creates venv and installs dependencies itself)
```

`pocket-agent-setup` — interactive setup: it asks parameters by groups (mandatory and optional) and creates `~/.pocket-agent/config.env`. The secret values (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) are written to `~/.pocket-agent/secrets.env` next to it, with mode 600; they are typed without echo (like a password) and their current values are shown masked. If the files already exist they are edited instead (a `.bak` copy is made and the current values shown; Enter — keep, a new value — replace). The setup asks for `AGENT_BACKEND` (claude or opencode) and defaults the launch command to it.

`pocket-agent` — launch: it creates the virtual environment (`venv`), installs the dependencies from `requirements.txt` and runs the bot. Both scripts pick a suitable Python (≥3.10) and prepare the environment automatically via the shared module `lib/env.sh` — nothing needs to be run manually.

### Migrating from claude-tg-bot

The data directory moved from `~/.claude-tg-bot` to `~/.pocket-agent`. Copy your `config.env` over — the `CLAUDE_*` keys are renamed automatically (one-time migrations: `CLAUDE_COMMAND` → `AGENT_COMMAND`, etc.), and the secret keys (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) are moved into `secrets.env` (mode 600) on the first launch. The Telegram login session does not migrate: either log in once more, or copy/rename the old `claude-tg-bot.session` to `pocket-agent.session` in the new directory.

## Configuring `config.env`

`config.env` is looked up in **two places** (by priority):

1. `~/.pocket-agent/config.env` — the directory that holds the `sandbox` folder;
2. `<pocket-agent directory>/config.env` — next to the launch command.

**The file is mandatory.** If it's absent in both places the bot exits at startup (crashes with a message saying where to put `config.env`), and `pocket-agent` reports this and exits. Without the secrets (`API_ID`/`API_HASH`/`PHONE`) the bot won't start either — `validate()` reports it.

### Secrets: `secrets.env`

The secret values (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) live in a separate file — `secrets.env` — **next to `config.env`** (same folder: `~/.pocket-agent/` or the pocket-agent directory), with mode 600. It is loaded after `config.env` and **overrides** it, so a stale copy of a secret in `config.env` never wins. Copy `secrets.env.example` to `secrets.env` and fill it in, or let `pocket-agent-setup` create it. An existing `config.env` that still holds these keys is migrated into `secrets.env` automatically on the first launch. Everything else (access lists, agent settings, behaviour) stays in `config.env`.

Mandatory values — the bot exits without them:

- `API_ID`, `API_HASH` (in `secrets.env`) — from [https://my.telegram.org/apps](https://my.telegram.org/apps)
- `PHONE` (in `secrets.env`) — the Telegram account number
- `PROJECTS_ROOT` — the projects root where the bot is allowed to work (see below)

Also set — the bot starts without them but warns and restricts access:

- `ALLOWED_USERS` — Telegram user_id (see below)
- `ALLOWED_CHAT_IDS` — the id of the chat where the bot answers (see below)

Optional:

- `AGENT_BACKEND` — the agent CLI: `claude` (default) or `opencode`. One per installation. Sessions are per chat — see the backend table above.
- `PROXY` (in `secrets.env`) — a Telegram proxy string: `tg://proxy?server=..&port=..&secret=..` (MTProxy) or `tg://webproxy?server=..&secret=..` (Web proxy). The client picks the type from the scheme. If **not set** — the bot connects to Telegram **directly, without a proxy**. A proxy is needed only if direct access is unavailable (e.g. `api.telegram.org` is blocked).
- `AUTH_CODE_MODE` — how the Telegram login code is requested: `auto` (default — Telegram picks), `sms` or `call`. A userbot never receives an app-delivered code — if the first login hangs, set `sms` or `call`.
- `AGENT_COMMAND` — the command that launches the agent. Default depends on `AGENT_BACKEND` (`claude` / `opencode`). You can specify another wrapper.
- `COMMAND_ARGS` — additional command-line arguments appended to `AGENT_COMMAND`. Specified as one string and split into individual arguments. For example, for a Cline wrapper: `--provider openai-compatible`. For plain `claude`/`opencode` it's usually not needed and left empty.
- `COMMAND_ARGS_ALTERNATIVE` — an alternative argument set for a **model switch** when the main model is unavailable (an `API Error` / `Cannot connect` / `502`/`503` answer). It's substituted **instead of** `COMMAND_ARGS` when retrying — usually pointing at a different provider/model (for opencode e.g. `-m provider/model`). The bot alternates the base and alternative sets up to a `RETRY_LIMIT` chain, with a growing pause. If empty — the request retries with the base arguments without changing the model. On switching to the fallback set the bot notifies the user in Telegram (once on the switch and once when the fallback model answered).
- `AGENT_PERMISSION_MODE` — the permission mode (`--permission-mode`) for the **claude backend only** (the opencode backend always runs with `--auto`). Default `bypassPermissions` (full auto, otherwise Claude asks "What do you allow?" and hangs). Can be changed to `acceptEdits` (auto for file edits) for caution.
- `AGENT_SYSTEM_PROMPT` — the system prompt for the agent. Merged (with the attachment rule and the gender hint) into a single system prompt: the claude backend passes it as one `--append-system-prompt`; the opencode backend prepends it to the message (it has no system-prompt flag). If set — it's appended to every call; if empty — the agent uses its own standard system prompt.
- `ATTACHMENT_SYSTEM_PROMPT` — the built-in instruction merged into the same system prompt: how to mark result files with `[FILE: <path>]`, the answer-style rule (minimal narration, short final answer), and the Telegram formatting rule (output is plain text: row-based tables, emoji section headings). Empty — the built-in is used. A custom text replaces ALL built-in rules.
- `BOT_LANG` — the bot's message language (Telegram + console): `en` or `ru`. One language = one file in `pocket_agent/locale/`. Empty/unknown → `en`.
- `AGENT_GENDER` — the agent's grammatical gender (`male` | `female`), so the bot refers to itself in the right form. The agent gets the gender hint via the system prompt (writes correctly in any language), and the bot's own Russian messages agree in gender. Empty → `male`.
- `SANDBOX_COMMAND` — the trigger string to run the sandbox in any chat, e.g. `@helpbot`. Must not collide with a reserved bot command.
- `SANDBOX_TRIGGER_SEPARATORS` — characters allowed directly after `SANDBOX_COMMAND` for the message to count as a sandbox launch. Default (unset or empty): whitespace plus `,;:!?—–.`, so natural addressing like `@helpbot, ...` works. A custom value replaces the default entirely — quote it if it contains spaces.
- `SANDBOX_ROOT` — the directory (sandbox) where sandboxing runs for `SANDBOX_COMMAND` messages. If unset — the `~/.pocket-agent/sandbox` sandbox is used.

`BOT_LANG`, `AGENT_GENDER`, `SANDBOX_COMMAND` and `AUTH_CODE_MODE` are **live** — they can be changed on the fly from an allowed chat (plain message, without the sandbox codeword) via `/config KEY=VALUE ...` (full setting names, case-insensitive). With no arguments `/config` shows them and their current values.

- `AUTO_DELETE_ATTACH` — whether to auto-delete an attachment after sending it to the agent. `true` — delete, `false` (default) — don't delete, clean only manually: via `/clearattach`, or automatically on `/clear` (see below).
- `DELETE_MODE` — where to delete: `trash` (system trash — macOS Trash / Linux XDG trash, default) or `permanent` (forever). Works both for `/clearattach` (incl. when auto-called from `/clear`) and for auto-deletion.
- `ATTACH_MAX_AGE_HOURS` — background cleanup: delete files in `.pocket_agent_attach` older than this many **hours**. The sweep runs at startup and then every `ATTACH_MAX_AGE_HOURS/2` hours, over **every** project under `PROJECTS_ROOT` and `SANDBOX_ROOT` (all users), deleting by file age (mtime). `0` or empty — disabled. Default `24`.
- `ATTACH_CLEANUP_MODE` — where the background sweep deletes the old attachments: `trash` (default, same as `DELETE_MODE`) or `permanent` (frees disk space at once). **Independent** of `DELETE_MODE` (which governs the manual `/clearattach`).
- `AGENT_TIMEOUT_SECONDS` — timeout of a single agent call (sec). 0 = no limit. Default 600. Fires only when the agent produces NO output (a stalled process).
- `AGENT_MAX_RUN_SECONDS` — hard wall-clock ceiling on one agent run (sec), regardless of output. Cuts a run that keeps writing forever (retry loop, toolchain loop) — the idle timeout never trips on it. 0 = no limit. Default 3600.
- `DOWNLOAD_TIMEOUT_SECONDS` — per-attempt ceiling on a Telegram media download (sec). MTProto can hang silently (no exception) and the retry loop fires only on exceptions — without this a hung download would wait forever. 0 = no limit. Default 120.
- `RETRY_LIMIT` — how many retries (including the first attempt) are made on a Telegram connection failure, message send, or agent call before giving up. Default `5`.
- `RETRY_BASE_DELAY` / `RETRY_MAX_DELAY` / `RETRY_MULTIPLIER` — the shared pause scheme between retries: start pause (sec), cap (sec, default 300 = 5 min) and growth multiplier. Pause after the n-th failure — `base * multiplier^(n-1)` up to the cap.
- `MESSAGE_RETRY_LIMIT` / `MESSAGE_RETRY_DELAY` — retry count and pause (sec) for sending messages/indicators to Telegram (transient inter-DC errors — short pauses, not the minutes used for the connection).

## How to find your user_id and chat id

The bot runs under an account and answers **only in a configured chat**. For that, two fields:

### `ALLOWED_USERS` — user_id (who may reach out)

Send the bot **@userinfobot** any message — it replies with the `Id:` field. That is your `user_id` (e.g. `123456789`).

### `ALLOWED_CHAT_IDS` — chat id (where the bot answers)

If you work in **Saved Messages** — the `chat_id` equals the `user_id`, just enter the same id.

If it's a **group/channel** — the `-100` prefix matters:

- @userinfobot shows a regular group's id **without** `-100` (e.g. `-1234567890`) — enter as is.
- For a **supergroup/channel** add the `-100` prefix (`-1001234567890`).

Format: several ids — **comma-separated inside one pair of quotes** (python-dotenv doesn't parse quotes around each id separately). A negative `chat_id` — also in quotes.

```
ALLOWED_USERS="123456789"
ALLOWED_CHAT_IDS="-1001234567890"
ALLOWED_CHAT_IDS="-1001234567890,-1009876543210"   # several — in one pair of quotes
```

### Behavior

- `ALLOWED_CHAT_IDS` **empty** → the bot answers only in Saved Messages.
- `ALLOWED_CHAT_IDS` filled → the bot answers **only** in the listed chats, and nowhere else.

## Launch

```bash
pocket-agent    # launch the bot (from PATH, after brew install — no path needed)
```

The command creates `.venv`, installs the dependencies (if absent), checks `config.env` and runs the bot. No manual Python launch needed. If `KEEP_AWAKE=true` is set in `config.env`, it keeps the machine awake using `KEEP_AWAKE_COMMAND` (the default is `caffeinate -i -m` — a built-in value, so you don't have to type it; the interactive setup pre-fills it and it's also in `config.env.example`), so sleep doesn't drop the network and the bot keeps receiving/answering messages. `caffeinate -i -m` prevents idle sleep (both system and disk); note it does not control clamshell (lid-close) sleep, which is a separate system setting. On Linux set `KEEP_AWAKE_COMMAND` to a working equivalent (e.g. `caffeine` or a `systemd-inhibit` wrapper) or leave it off.

### Running as a service

`pocket-agent-service` installs the bot as a systemd **user** service: the bot's output goes to journald (the system rotates and caps it automatically — there is no log file to grow), the service restarts after a crash and starts at boot:

```bash
pocket-agent-service install      # preflight checks, write ~/.config/systemd/user/pocket-agent.service, enable + start
pocket-agent-service status       # systemctl --user status
pocket-agent-service logs         # journalctl --user -u pocket-agent -f
pocket-agent-service stop         # stop
pocket-agent-service restart      # stop + start — applies a new version after brew upgrade
pocket-agent-service uninstall    # stop, disable and remove the unit
```

`install` runs the preflight checks and reports the problem WITHOUT installing when: `config.env` is missing (run `pocket-agent-setup`); `AGENT_COMMAND` is empty or not found on `PATH` (the agent is not set up); or the Telegram session file is missing, i.e. the bot is not authorized yet (run `pocket-agent` in a terminal once and enter the confirmation code — a background service cannot answer the login prompt). If a bot already runs outside the service, `install` stops it first (a second instance would be refused).

The unit points at the stable `pocket-agent` launcher, so `brew upgrade` + `pocket-agent-service restart` applies the new version. To pass extra bot arguments (e.g. `--log=info`), add them to `ExecStart` in the unit file and restart. Starting at boot requires user lingering, enabled once: `sudo loginctl enable-linger $USER`.

**Logging** is enabled by the `--log[=level]` flag at launch (default off; without a value — only errors):

```bash
pocket-agent --log          # only ERROR
pocket-agent --log=info     # INFO + errors (launch, commands, session id)
pocket-agent --log=debug    # everything, incl. debug
```

Logs are written to `~/.pocket-agent/logs/pocket-agent-<date>.log`. On an interactive launch without `--log`, but with existing logs — the bot offers to delete them (default — don't delete).

**`--no-proxy`** forces a direct Telegram connection, ignoring the configured `PROXY` even if it is set. It's a diagnostic / fallback switch — for example, when the proxy is unreachable or hangs on the handshake and you want to verify the bot works without it:

```bash
pocket-agent --no-proxy          # ignore PROXY, connect directly
pocket-agent --no-proxy --log    # both switches together
```

The bot logs and prints a note when the proxy is skipped.

On the first login the MTProto client requests a confirmation code (arrives in Telegram) and once the 2FA password, if enabled. After that a `pocket-agent.session` is created — a repeat launch doesn't ask to log in.

## Console status

In an interactive terminal the bot runs a small **rich** live console: the bot's info/errors scroll in the upper area, and a **status line** (`🟢 Working` normally, or `❌ Error: <text>` on a failure — Telegram link or model drop) is pinned on the bottom row. The status is redrawn in place and never erases the log output. The status line is active **from startup**, so a slow/hung connection (e.g. a non-responding proxy, detected by `CONNECT_TIMEOUT`) is reported on screen while the bot retries — not left blank. The live console reflows itself on a terminal resize, so text isn't lost or left blank. Because it uses the terminal's alternative screen, prior terminal history (e.g. a brew log) is hidden while the bot runs and restored on exit.

When stdout is not a TTY (piped, or `--log` in the background) the live console is disabled and the bot falls back to plain one-shot lines without an in-place redraw, so nothing is ever erased. Status text carries a date/time; the `🟢`/`❌` icon reflects only the up-to-date state.

## Commands

| Command | What it does |
| --- | --- |
| `/start` `/help` | Greeting + help |
| `/list` | List of projects (subfolders of `PROJECTS_ROOT`) |
| `/switch <name>` | Switch to an existing project |
| `/new <name>` | Create and activate a project |
| `/status` | Current project / path / session / active-task counter |
| `/config KEY=VALUE ...` | Change a live setting (BOT_LANG, AGENT_GENDER, SANDBOX_COMMAND, AUTH_CODE_MODE); with no args — show them and their values |
| `/kill` | Kill the bot's stuck agent runs right now. Usually NOT needed — hangs are cut automatically (no output for `AGENT_TIMEOUT_SECONDS`, or the wall-clock cap `AGENT_MAX_RUN_SECONDS`; see below); use only to skip the wait |
| `/clear` | Calls `/clearattach` automatically, then clears THIS CHAT's session (other chats keep theirs; the next message starts a new one) |
| `/clear all` | Reset EVERY project under the current root: attachments + the bot's agent sessions (TUI/terminal sessions untouched); no agent call |
| `/clearattach` | Delete the current project's downloaded attachments (per `DELETE_MODE`); `all` — of ALL projects |
| `/attachsize` | Show the count and size of the current project's downloaded attachments; `all` — across ALL projects |
| `@helpbot <command/text>` | Work in `SANDBOX_ROOT` in any chat (see below) |

**Hung runs are cut automatically — `/kill` is rarely needed.** A run with no agent output for `AGENT_TIMEOUT_SECONDS` (default 10 min) is killed; a run that keeps writing forever is cut at the wall-clock cap `AGENT_MAX_RUN_SECONDS` (default 60 min); a silent Telegram download hang is cut per attempt (`DOWNLOAD_TIMEOUT_SECONDS`). The chat always receives a report (`⏱️ Timeout exceeded` / `⏱️ The run exceeded the overall time limit`). A message arriving while the chat is busy is queued behind the running one, and its indicator says "in queue" instead of "working". `/kill` remains only as a manual "kill now without waiting" escape hatch.

A plain message in the chat → launches the agent in the active project. An attachment → is downloaded and sent to the agent with a caption-prompt (or without it). Each type — a separate handler (`on_photo` / `on_video` / `on_video_note` / `on_audio` / `on_document` / `on_sticker`), the file extension matched to the type (for photos — by content, for the rest — by name/mime). A video-note (`video_note`) is treated as a video, a sticker — as an image. A poll/geo/contact (no file, but there is data) is passed to the agent as a textual description. If the attachment type isn't recognized at all — the bot replies "Can't process: <type>".

## Running the sandbox in any chat (`@helpbot`)

Prefacing a message with the sandbox trigger (default `@helpbot`, set by `SANDBOX_COMMAND` in `config.env`) routes it into the sandbox mode instead of the active regular project. The sandbox has its own project choice stored under `SANDBOX_ROOT`, separate from `PROJECTS_ROOT`, so both can run in parallel without overlapping context. Here the sender must be in `ALLOWED_USERS`, but the chat restriction (`ALLOWED_CHAT_IDS`) does not apply — the sandbox can be invoked from any chat.

Just like the regular mode, the sandbox **requires a chosen project**: if none is selected, the bot answers `No active project.` and asks you to `/new` or `/switch` one. Result files stay inside a concrete project's `.pocket_agent_attach`, so `/clearattach` can find them.

Everything else works the same as described above — the same commands (`/status`, `/list`, `/new foo`, `/switch foo`, `/clearattach`, `/attachsize`) and attachment handling, just applied to the sandbox root and its project choice.

## Limitations

- Both backends work in a single-pass mode (claude `-p`, `opencode run`) — without an interactive TUI. Code edits are performed "request-response", not step-by-step in a live terminal.
- One backend per installation (`AGENT_BACKEND`). The two agents don't share sessions with each other — only the same project's files.
- The claude permission mode is set globally via `AGENT_PERMISSION_MODE` (default `bypassPermissions` — full auto); the opencode backend always runs `--auto`. Neither can be switched "on the fly" from a chat command — they're launch settings.
- `workers=1` — the MTProto client processes messages sequentially. Background agent calls run concurrently, but the handlers don't parallelize, so a long task may delay the next message.
- The tool set and model are determined by the chosen agent's settings (`AGENT_COMMAND` / `COMMAND_ARGS`), not by the bot.
- The opencode backend talks to the OpenCode background service (the same one the TUI uses). If it is stopped or unhealthy, session lookup fails and the bot starts a new session instead of continuing; `opencode service status` diagnoses it.

## License

Released under the [MIT License](LICENSE). © 2026 [Spinoza](https://github.com/Spinoza0). The project depends on several third-party libraries (e.g. `kurigram`, `TgCrypto`) that carry their own licenses — see `LICENSE` for the full list and their terms.
