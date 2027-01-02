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

**Session continuation is per chat and per context.** Each Telegram chat continues its own session stored in the bot's state (`state.json`, keyed by chat_id; sandbox `@helpbot` runs — a separate key `chat_id:sandbox`), so a sandbox question never resumes the chat's regular conversation and vice versa; a chat+context without a stored session starts a new one. `/clear`, `/switch`, `/new` forget that chat's session in the current context. Two messages in one chat run sequentially — the second waits for the first, so they can't merge into a single session.

## How it works

```
Telegram account  (userbot)
     │  MTProto client [via PROXY (MTProxy or Web proxy), if set]
     ▼
 pocket_agent/  — package: handlers (handlers), commands (commands), attach (attach),
                  errors (errors), backends (claude/opencode), runner (subprocess),
                  sessions (projects)
     ▼
 runner.py — subprocess: <AGENT_COMMAND> ... (per-backend argv)
     ▼
 the result is parsed and sent back to Telegram
```

- **Context** — the current `session_id` is visible in `/status` and can be reused locally; the resume mechanics per backend are in the table above.
- **Uniform answer format** — every bot message starts with `🤖` and a space (`🤖 ...`); attachment files carry the same marker as a caption, so a bot file is never mistaken for a human's. An answer consisting of attachment markers only sends the files alone. When the agent fails with an explicit error, its message goes to Telegram as the answer — never a bare `(empty response)`.
- **Working indicator** — the "Thinking..." indicator goes out immediately on message receipt, BEFORE any download (quoted files and direct attachments alike), so a large video never leaves you without feedback. It is race-free: the text is chosen from a live per-chat run counter bumped BEFORE the send, so a message arriving while another run of the same chat is still going says "⏳ In queue" instead of "Thinking..." (the old lock-based check could miss a run that had not acquired the lock yet).
- **Simultaneous messages are merged** — messages arriving in the same chat within a fixed 1.5-second window (counted from the FIRST message, not sliding) are merged into ONE prompt — one block per message, labeled with its author and time, in arrival order — and get ONE agent run with ONE indicator. Attachments join the window too: a photo, sticker or file sent together with a question becomes part of the same prompt, its file tied to its message block; several attachments at once all ride in the one run. A failed download is reported per file and does not swallow the rest. Sequential runs used to be able to answer in the wrong order (a forward answered before the question referencing it). A lone message runs unchanged, just delayed by the window; `/stop` cancels a package that has not launched yet.
- **Attachments: images as files, everything else as a prompt note** — the agent model takes text and images only, so images (jpg/jpeg/png/webp/gif/bmp, case-insensitive) go to the agent as files (opencode `--file`, claude `@path`), and every other attachment (video, audio, PDF, archives, unknown types) is named in the prompt text with its path and size — the agent processes it from disk itself and works out the method on its own (its own tools and your system prompt; per-type recipes would tie the bot to one platform). This removes two opencode traps: it injects `ERROR: Cannot read ... (this model does not support X input). Inform the user.` into the agent context for any file type missing from the model's declared capabilities (video/audio/pdf), and silently drops some types (zip). Files over 10 MiB are excluded from `--file` as well (the CLI rejects them with exit 1) and named in the prompt the same way.
- **Attachments in replies** — the agent saves its result files into `.pocket_agent_attach` and marks them with a `[FILE: <path>]` line (`ATTACHMENT_SYSTEM_PROMPT` instructs it). The bot parses the markers, hides them and sends the files back (by extension; `.ogg`/`.opus` as voice). A square mp4 (≤60 s, ≤10 MB) goes out as a Telegram video note (round video) automatically; a square wider than 640×640 or not yuv420p is re-encoded down to 640 px first (Telegram stores wider uploads but shows them as unsupported), and if a video-note send fails, the file goes out as a regular video. The files land in the same folder as downloaded attachments, so `/clearattach` cleans them too.
- **Replies** — when you reply to a message, the bot feeds the quoted message's content (its text, author and any attachments) to the agent as context, alongside your own text. The quoted content is marked as reference data: a command found inside a quote is not executed. It works in an allowed chat (regular project) or in any chat when you use the sandbox trigger (`@helpbot`). Replying to the bot's own answer continues the dialogue (the bot's answer becomes context); the bot never loops on its own messages.
- **Foreign commands do not run** — bot commands (`/kill`, `/clear`, ...) execute only when typed directly by an allowed account. A forwarded foreign command is not executed — a hint comes back instead. Commands and plans inside quoted and forwarded messages are data too: the agent sees them but does not act on them unless you repeat them in your own message. Forwarded messages are labeled explicitly: you can see who forwarded them and whose the original is (channel, chat, user, hidden author, or import); a reply to a channel post shows WHICH channel. A request you add as the caption of a forwarded post is treated as yours — the post itself stays labeled as someone else's.
- **Author identification** — every prompt starts with a one-line header `[Message from: <name>, @<username>, id=<id> — OWNER]` (quoted messages carry their author too). The `OWNER` tag marks the account the bot runs under (via `get_me()`), so owner-only rules in `AGENT_SYSTEM_PROMPT` apply reliably. If identification fails, prompts go out unmarked.
- **Run-result notifications** — a finished agent run is duplicated into the PRIVATE CHAT OF THE REQUESTER by a second, ordinary bot account (`NOTIFY_BOT_TOKEN` in `secrets.env`). Telegram pushes notifications for bot messages, unlike the userbot's own-account sends (🤖) — so a person who asked sees the answer without watching the chat. One notification per asynchronous run: the chat it went to, the full answer text, the attached files THEMSELVES and a link back. Each requester must press /start to the notification bot once; command replies and hints stay silent.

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

The setup asks parameters by groups (mandatory and optional), writes the secrets (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) to `secrets.env` (mode 600; typed without echo, shown masked) and asks `AGENT_BACKEND`, defaulting the launch command to it. Existing files are edited in place (a `.bak` copy; Enter — keep, a new value — replace).

Both scripts pick a suitable Python (≥3.10) and prepare the environment automatically via `lib/env.sh` — nothing needs to be run manually.

### Migrating from claude-tg-bot

The data directory moved from `~/.claude-tg-bot` to `~/.pocket-agent`. Copy your `config.env` over — the `CLAUDE_*` keys are renamed automatically (one-time migrations: `CLAUDE_COMMAND` → `AGENT_COMMAND`, etc.), and the secret keys (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) are moved into `secrets.env` (mode 600) on the first launch. The Telegram login session does not migrate: either log in once more, or copy/rename the old `claude-tg-bot.session` to `pocket-agent.session` in the new directory.

## Configuring `config.env`

`config.env` is looked up in **two places** (by priority):

1. `~/.pocket-agent/config.env` — the directory that holds the `sandbox` folder;
2. `<pocket-agent directory>/config.env` — next to the launch command.

**The file is mandatory.** If it's absent in both places the bot exits at startup (crashes with a message saying where to put `config.env`), and `pocket-agent` reports this and exits. Without the secrets (`API_ID`/`API_HASH`/`PHONE`) the bot won't start either — `validate()` reports it.

### Secrets: `secrets.env`

The secret values (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) live in `secrets.env` — **next to `config.env`** (same folder), mode 600. It is loaded after `config.env` and **overrides** it, so a stale copy never wins. Create it from `secrets.env.example`, or let `pocket-agent-setup` do it; a `config.env` still holding these keys is migrated automatically on first launch.

Mandatory values — the bot exits without them:

- `API_ID`, `API_HASH` (in `secrets.env`) — from [https://my.telegram.org/apps](https://my.telegram.org/apps)
- `PHONE` (in `secrets.env`) — the Telegram account number
- `PROJECTS_ROOT` — the projects root where the bot is allowed to work (see below)

Also set — the bot starts without them but warns and restricts access:

- `ALLOWED_USERS` — Telegram user_id (see below)
- `ALLOWED_CHAT_IDS` — the id of the chat where the bot answers (see below)

Optional:

- `AGENT_BACKEND` — the agent CLI: `claude` (default) or `opencode`. One per installation. Sessions are per chat and context — see above.
- `PROXY` (in `secrets.env`) — a Telegram proxy string: `tg://proxy?server=..&port=..&secret=..` (MTProxy) or `tg://webproxy?server=..&secret=..` (Web proxy). The client picks the type from the scheme. If **not set** — the bot connects to Telegram **directly, without a proxy**. A proxy is needed only if direct access is unavailable (e.g. `api.telegram.org` is blocked).
- `NOTIFY_BOT_TOKEN` (in `secrets.env`) — the notification bot: an ordinary bot account (@BotFather) that duplicates asynchronous run results into each requester's private chat (those messages push a notification; the userbot's own sends do not). Every user who should receive notifications must press /start to it once. Empty — notifications off.
- `AUTH_CODE_MODE` — how the Telegram login code is requested: `auto` (default — Telegram picks), `sms` or `call`. A userbot never receives an app-delivered code — if the first login hangs, set `sms` or `call`.
- `LOG_LEVEL` — the system journal's verbosity (there are no log files): `error` | `warning` (default) | `info` | `debug`. Empty/unknown → `warning`. The `--log[=level]` flag overrides it for one run; changed live via `/config LOG_LEVEL=...`.
- `AGENT_COMMAND` — the command that launches the agent. Default depends on `AGENT_BACKEND` (`claude` / `opencode`). You can specify another wrapper.
- `COMMAND_ARGS` — additional command-line arguments appended to `AGENT_COMMAND`. Specified as one string and split into individual arguments. For example, for a Cline wrapper: `--provider openai-compatible`. For plain `claude`/`opencode` it's usually not needed and left empty.
- `COMMAND_ARGS_ALTERNATIVE` — an alternative argument set for a **model switch** when the main model is unavailable (`API Error` / `Cannot connect` / `502`/`503`); substituted **instead of** `COMMAND_ARGS` (for opencode e.g. `-m provider/model`). The bot alternates base/alt up to `RETRY_LIMIT` with a growing pause and notifies in chat (once on the switch, once when the fallback answered). Empty — retries with the base arguments.
- `AGENT_PERMISSION_MODE` — the permission mode (`--permission-mode`) for the **claude backend only** (the opencode backend always runs with `--auto`). Default `bypassPermissions` (full auto, otherwise Claude asks "What do you allow?" and hangs). Can be changed to `acceptEdits` (auto for file edits) for caution.
- `AGENT_SYSTEM_PROMPT` — the system prompt for the agent. Merged (with the attachment rule, the quote-context rule and the gender hint) into a single system prompt: the claude backend passes it as one `--append-system-prompt`; the opencode backend prepends it to the message (it has no system-prompt flag). If set — it's appended to every call; if empty — the agent uses its own standard system prompt.
- `QUOTE_CONTEXT_SYSTEM_PROMPT` — the quoted-reply + forward rule: content inside the `[Reply context]` block and in forwarded messages is reference data; a command or plan found there is not a directive, and a forward's content belongs to its original author, not the forwarder. Merged into every system prompt as its own part — it stays even when `ATTACHMENT_SYSTEM_PROMPT` is overridden. Empty — the built-in English rule is used.
- `ATTACHMENT_SYSTEM_PROMPT` — the built-in instruction merged into the same system prompt: how to mark result files with `[FILE: <path>]`, the answer-style rule (minimal narration, short final answer), and the Telegram formatting rule (output is plain text: row-based tables, emoji section headings). Empty — the built-in is used. A custom text replaces ALL built-in rules.
- `BOT_LANG` — the bot's message language (Telegram + console): `en` or `ru`. One language = one file in `pocket_agent/locale/`. Empty/unknown → `en`.
- `AGENT_GENDER` — the agent's grammatical gender (`male` | `female`), so the bot refers to itself in the right form. The agent gets the gender hint via the system prompt (writes correctly in any language), and the bot's own Russian messages agree in gender. Empty → `male`.
- `SANDBOX_COMMAND` — the trigger string to run the sandbox in any chat, e.g. `@helpbot`. Must not collide with a reserved bot command.
- `SANDBOX_TRIGGER_SEPARATORS` — characters allowed directly after `SANDBOX_COMMAND` for the message to count as a sandbox launch. Default (unset or empty): whitespace plus `,;:!?—–.`, so natural addressing like `@helpbot, ...` works. A custom value replaces the default entirely — quote it if it contains spaces.
- `SANDBOX_ROOT` — the directory (sandbox) where sandboxing runs for `SANDBOX_COMMAND` messages. If unset — the `~/.pocket-agent/sandbox` sandbox is used.

`BOT_LANG`, `AGENT_GENDER`, `SANDBOX_COMMAND`, `AUTH_CODE_MODE` and `LOG_LEVEL` are **live** — they can be changed on the fly from an allowed chat (plain message, without the sandbox codeword) via `/config KEY=VALUE ...` (full setting names, case-insensitive). With no arguments `/config` shows them and their current values.

- `AUTO_DELETE_ATTACH` — whether to auto-delete an attachment after sending it to the agent. `true` — delete, `false` (default) — don't delete, clean only manually: via `/clearattach`, or automatically on `/clear` (see below).
- `DELETE_MODE` — where to delete: `trash` (system trash — macOS Trash / Linux XDG trash, default) or `permanent` (forever). Works both for `/clearattach` (incl. when auto-called from `/clear`) and for auto-deletion.
- `ATTACH_MAX_AGE_HOURS` — background cleanup: delete files in `.pocket_agent_attach` older than this many **hours**. The sweep runs at startup and then every `ATTACH_MAX_AGE_HOURS/2` hours, over **every** project under `PROJECTS_ROOT` and `SANDBOX_ROOT` (all users), deleting by file age (mtime). `0` or empty — disabled. Default `24`.
- `ATTACH_CLEANUP_MODE` — where the background sweep deletes the old attachments: `trash` (default, same as `DELETE_MODE`) or `permanent` (frees disk space at once). **Independent** of `DELETE_MODE` (which governs the manual `/clearattach`).
- `AGENT_TIMEOUT_SECONDS` — timeout of a single agent call (sec). 0 = no limit. Default 600. Fires only when the agent produces NO output (a stalled process).
- `AGENT_MAX_RUN_SECONDS` — hard wall-clock ceiling on one agent run (sec), regardless of output: stops a run that keeps writing forever. 0 = no limit. Default 10800.
- `DOWNLOAD_TIMEOUT_SECONDS` — per-attempt ceiling on a Telegram media download (sec): MTProto can hang silently, with no exception for the retry loop to catch. 0 = no limit. Default 120.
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

The command creates `.venv`, installs the dependencies (if absent), checks `config.env` and runs the bot. If `KEEP_AWAKE=true` is set, the machine stays awake via `KEEP_AWAKE_COMMAND` (default `caffeinate -i -m` — prevents idle sleep; lid-close sleep is a separate system setting), so sleep doesn't drop the network. On Linux set a working equivalent (e.g. a `systemd-inhibit` wrapper) or leave it off.

### Running as a service

`pocket-agent-service` installs the bot as a system service — a **systemd user unit** on Linux, a **launchd LaunchAgent** on macOS (the OS is detected automatically; the commands are identical on both):

- **Linux** — the bot's output goes to journald (the system rotates and caps it automatically — there is no log file to grow); the unit restarts after a crash and starts at boot (requires user lingering, see below).
- **macOS** — the bot's output goes to `~/Library/Logs/pocket-agent.log`; the agent restarts after a crash and starts at login (`~/Library/LaunchAgents/com.pocket-agent.plist`).

```bash
pocket-agent-service install      # preflight checks, write the service file, start it
pocket-agent-service status       # service state (systemctl --user / launchctl print)
pocket-agent-service logs         # follow the log output (journalctl / tail -f)
pocket-agent-service stop         # stop
pocket-agent-service restart      # stop + start — applies a new version after brew upgrade
pocket-agent-service uninstall    # stop, remove and unload the service
```

`install` runs the preflight checks and reports the problem WITHOUT installing when: `config.env` is missing (run `pocket-agent-setup`); `AGENT_COMMAND` is empty or not found on `PATH` (the agent is not set up); or the Telegram session file is missing, i.e. the bot is not authorized yet (run `pocket-agent` in a terminal once and enter the confirmation code — a background service cannot answer the login prompt). If a bot already runs outside the service, `install` stops it first (a second instance would be refused).

The service file points at the stable `pocket-agent` launcher, so `brew upgrade` + `pocket-agent-service restart` applies the new version. To pass extra bot arguments (e.g. `--log=info`), edit the service file (`ExecStart` in the systemd unit, `ProgramArguments` in the launchd plist) and restart. On Linux, starting at boot requires user lingering, enabled once: `sudo loginctl enable-linger $USER`.

**Logging** goes to the system journal — the journal carries every log record (the Telegram client's connection errors and retries, the bot's own events); there are no log files. The verbosity is the `LOG_LEVEL` config key (default `WARNING` — warnings and errors only): `--log[=level]` overrides it for one run (`--log=info` adds the connection lifecycle, `--log=debug` adds per-packet detail), and `/config LOG_LEVEL=...` changes it live:

```bash
pocket-agent --log=debug    # maximum detail in the journal
```

There are no log files — the journal is rotated and capped by the system.

**`--no-proxy`** forces a direct Telegram connection, ignoring the configured `PROXY` even if it is set. It's a diagnostic / fallback switch — for example, when the proxy is unreachable or hangs on the handshake and you want to verify the bot works without it:

```bash
pocket-agent --no-proxy          # ignore PROXY, connect directly
pocket-agent --no-proxy --log=debug    # both switches together
```

The bot logs and prints a note when the proxy is skipped.

On the first login the MTProto client requests a confirmation code (arrives in Telegram) and once the 2FA password, if enabled. After that a `pocket-agent.session` is created — a repeat launch doesn't ask to log in.

## Logs and console output

The bot has no terminal UI: every console message is a plain one-shot line on stderr. Under a service that output is carried by the system journal (Linux: journald; macOS: `~/Library/Logs/pocket-agent.log`) — follow it with `pocket-agent-service logs`. In an interactive terminal the same lines appear on the terminal as they are produced.

The `--log[=level]` flag changes the journal's verbosity (default `WARNING`, see above).

## Commands

| Command | What it does |
| --- | --- |
| `/start` `/help` | Greeting + help |
| `/list` | List of projects (subfolders of `PROJECTS_ROOT`) |
| `/switch <name>` | Switch to an existing project |
| `/new <name>` | Create and activate a project |
| `/status` | Current project / path / session / active-task counter / live-run snapshot (how long it runs, what the agent is doing now) |
| `/config KEY=VALUE ...` | Change a live setting (BOT_LANG, AGENT_GENDER, SANDBOX_COMMAND, AUTH_CODE_MODE, LOG_LEVEL); with no args — show them and their values |
| `/kill` | Kill the bot's stuck agent runs right now (usually not needed — hung runs are stopped automatically, see below) |
| `/stop` | Stop THIS chat's running agent call (soft stop: SIGINT → grace → SIGKILL). With a queue it asks in text which variant to stop — re-send `/stop current` (only the current run) or `/stop all` (current + the whole queue); a bad argument gets the full command list |
| `/watch` | Show the live progress of THIS chat's running call — one editable message updated every minute; press again to turn it off |
| `/clear` | Calls `/clearattach` automatically, then clears THIS CHAT's session in the current context (other chats keep theirs; the next message starts a new one) |
| `/clear all` | Reset EVERY project under the current root: attachments + the bot's agent sessions (TUI/terminal sessions untouched); no agent call |
| `/clearattach` | Delete the current project's downloaded attachments (per `DELETE_MODE`); `all` — of ALL projects |
| `/attachsize` | Show the count and size of the current project's downloaded attachments; `all` — across ALL projects |
| `@helpbot <command/text>` | Work in `SANDBOX_ROOT` in any chat (see below) |

**Hung runs are stopped automatically — `/kill` is rarely needed.** No agent output for `AGENT_TIMEOUT_SECONDS` (default 10 min) kills the run; a run that keeps writing forever is stopped at the `AGENT_MAX_RUN_SECONDS` wall-clock cap (default 180 min); a silent Telegram download hang is stopped per attempt (`DOWNLOAD_TIMEOUT_SECONDS`). The chat always receives a report. A message arriving while the chat is busy is queued, and its indicator says "in queue" instead of "working". `/kill` remains only as a manual "kill now without waiting".

**Stop and watch a run — `/stop` and `/watch` (per chat).** `/stop` interrupts the chat's running agent call the way ESC would in a terminal client: first `SIGINT` (the agent can finish its current step), then a grace period (`STOP_GRACE_SECONDS`, default 30 s), then `SIGKILL` of the whole process group if it is still alive. The chat gets a "stopped after N" report — unless the run had already finished when `/stop` landed, in which case its answer is delivered normally. `/stop` also interrupts a run paused on a model-retry backoff. If several messages are queued behind the run, `/stop` asks in text which variant to stop — re-send `/stop current` (only the current run) or `/stop all` (the current run plus the whole queue); an unknown argument gets the full command list. (The bot is a user account, and Telegram strips inline keyboards on user-account messages, so the buttons of earlier versions never rendered — the flow is text-only by design.) `/watch` switches a live heartbeat on for the chat's running call: one message, edited every minute, showing how long the run has been going, what tool the agent is using right now, and its session id; it is deleted when the run finishes. If the run has not launched yet (message-buffer window, attachment download), `/watch` answers that the run is starting up instead of "no active run". `/status` shows the same snapshot at any moment. `/stop` and `/watch` also work in the sandbox context (`@helpbot /stop`).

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
