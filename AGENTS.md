# AGENTS.md — rules for working with the pocket-agent repository

This file is the mandatory instructions for AI agents (Claude and others) working
with the project. The main goal: **never let secrets leak into the repository's
git history.** Follow the rules at all times — they matter more than convenience.

## Project language

The project is maintained in **English**. Write code comments, docstrings,
commit messages, and documentation in **English**. User-facing strings are not
hardcoded in English — they are pulled from the locale files (see the bilingual
note below).

**Everything published on GitHub is in English** — issues, pull-request titles
and bodies, GitHub Release notes, and tags — even when the source material is
in another language: translate it, leave no Cyrillic behind. When a non-English
string IS the subject (e.g. a section title of the Russian README), describe it
in English instead of quoting it ("the new secrets.env section", not the
Cyrillic title). A literal value that must stay verbatim (a locale value, a bot
message) belongs in a code span, never as running text.

Verify before publishing — both commands must print NOTHING:

```bash
gh release view <tag> -R Spinoza0/pocket-agent --json name,body -q '.name + .body' | grep -P "\p{Cyrillic}"
# NB: the release field is "name" — "--json title" errors out (Unknown JSON
# field), stdout stays empty and the gate passes falsely. Watch for the error
# line on stderr.
gh pr view <n> -R Spinoza0/pocket-agent --json title,body -q '.title + .body' | grep -P "\p{Cyrillic}"
```

Pass multi-line bodies through `--body-file` / `--notes-file` — inline strings
can end up storing literal `\n` sequences instead of real newlines.

Commit messages are **concise, one-line subjects** (a short imperative summary,
no long body or multi-paragraph notes). Don't reference internal backup branches
or temporary helper branches in a commit message.

## 🚨 Critical: secrets that must NEVER appear in git

This project holds real data that must not be committed:

| File / data | What it is | Status |
|---|---|---|
| `config.env` | Real settings: ALLOWED_USERS, agent and behaviour options | ❌ Do NOT commit |
| `secrets.env` | The secret values: API_ID, API_HASH, PHONE, **PROXY (secret)** — mode 600, next to config.env | ❌ Do NOT commit |
| `pocket-agent.session` | MTProto-client authorization (Telegram login) | ❌ Do NOT commit |
| `state.json` | User session state | ❌ Do NOT commit |
| `PROXY` secret | Access key to the Telegram proxy | ❌ NEVER publish |

`config.env.example` and `secrets.env.example` — the **ONLY** configuration
files that may be committed. They must contain **only fake data**
(placeholders), no real proxy host, secret, or your path.

## Mandatory rules

### 1. Never use `git add -A` / `git add --all`
`git add -A` stages the whole working directory and can accidentally add
`config.env`, `.session`, logs. Instead add **specific files**:
```bash
git add pocket_agent/ tests/ lib/ README.md README.ru.md AGENTS.md LICENSE pocket-agent pocket-agent-setup pocket-agent-service config.env.example secrets.env.example requirements.txt .gitignore
```

### 2. Before every commit — check what is staged
Always run and review the output:
```bash
git status --short
git diff --cached --name-only   # make sure: no config.env, *.session, state.json
```
If the output contains anything forbidden — **stop** and remove it from the index:
```bash
git reset <file>
```

**No `Co-Authored-By` trailer.** Commit messages carry NO
`Co-Authored-By: Claude <noreply@anthropic.com>` line (the maintainer asked
for its removal 2027-01-02; the old history was rewritten with
`git filter-branch` — Claude's trailer stripped, the owner's co-author lines
kept). Do not add it to new commit messages or PR bodies either.

### 3. Check for secrets in ALL repository files
Before pushing, run it over every file that will go into git:
```bash
git ls-files | xargs grep -lE \
  "sk-ant-|tg://proxy|&secret=[0-9a-f]{8,}" \
  2>/dev/null
```
Any match (`tg://proxy`, `secret=`, `sk-ant-`) means a secret could have leaked
into the repo. **Stop** and check the file before committing. Also ensure the
files don't contain a real user_id, user paths or surname — use only fake
placeholders.

### 4. Don't write real values into comments/code/README
Even "for example", a comment must not contain a real proxy host, secret,
user_id, or user path. Only fakes: `example.example.com`, `0000...`,
`/home/username/...`.

### 5. Comments in code — only where the meaning is genuinely non-obvious
Do NOT add comments "just because", and do NOT restate what the code already
shows (e.g. `# save the value`, or a comment above `AGENT_GENDER = ...` that
merely repeats the variable name). The code should read fine on its own; a good
name should carry the meaning and a comment should stay secondary.

Add a comment ONLY when the code's intent is not clear from reading it alone:
- *why* it is done exactly this way;
- a workaround for an edge case / a past error / a library quirk;
- a link to external behavior or a non-obvious constraint.

Before finishing, reread every comment you wrote and DELETE the ones that
repeat the obvious. Keep it lean — a comment you had to think about is kept,
a redundant one is removed. When in doubt, delete it (the name explains it).

### 6. Never `git push --force` without explicit consent
Force-push rewrites history. If needed — get explicit user approval. Prefer
`--force-with-lease` (but it also requires explicit permission in this
environment).

### 6. Never edit `config.env` or print its full content
`config.env` holds real secrets. Do not open it in replies to the user, and do
not copy the PROXY/secret value into chat, messages, or documentation.

## What may be committed

- Source code: the whole `pocket_agent/` package (modules: `config`, `client`,
  `handlers`, `commands`, `attach`, `sandbox`, `errors`, `reply`, `access`,
  `process`, `retry`, `runner`, `backends`, `sessions`, `setup`, `log`,
  `i18n`, `migrations`, `reply_context`, `version`, `__main__`)
- Scripts: `pocket-agent` (launch), `pocket-agent-setup` (setup), `pocket-agent-service` (system service: systemd user unit on Linux, launchd LaunchAgent on macOS — install/uninstall + start/stop/restart/status/logs delegates) — all use the
  shared bash module `lib/env.sh` (Python choice + venv + dependencies + locale).
- Launch: `pocket-agent`; setup: `pocket-agent-setup`; service: `pocket-agent-service`
- Config example: `config.env.example`, `secrets.env.example` (fakes only!)
- Docs: `README.md`, `README.ru.md`, `AGENTS.md`
- `requirements.txt`, `.gitignore`

## What is forbidden to commit (in `.gitignore`, but verify manually)

- `config.env` — real settings
- `secrets.env` — the secret values (API_ID, API_HASH, PHONE, PROXY)
- `*.session` — authorization
- `state.json` — state
- `.venv/`, `__pycache__/`, `*.log`, `.DS_Store`
- Any files with real keys/secrets/user paths

## Pre-push check command (one line)

```bash
git status --short && git diff --cached --name-only | grep -E "config\.env$|secrets\.env$|\.session$|state\.json" && echo "❗ SECRET IN INDEX — STOP" || echo "✅ clean"
```

If it prints "❗ SECRET IN INDEX" — do NOT push. Remove the file from the index, fix it.

---

## Release rules

The version number **must be updated in the code** — it is shown to the user in
`/help` and `/status`. Source of truth — `pocket_agent/version.py: BOT_VERSION`
(imported into `config` and `__init__.__version__`). Don't forget to change it.

### Version bump on every merged PR

After **each** PR is merged into `main`, bump `BOT_VERSION` (per the Semver rules
below) in the same branch/PR that also holds the change, following the branch+PR
workflow — don't bump it separately after the merge. A merged feature/fix PR must
carry a version bump; the initial commit sets the starting version.

### Release (tag + GitHub Release) — ONLY on the maintainer's direct command

Bumping `BOT_VERSION` happens on every PR, but the release itself — git **tag**,
**GitHub Release**, **tap formula update**, **`brew upgrade` + service restart**
— happens **only after the maintainer explicitly says so**. Never release
automatically: not after a PR merge, not as the final step of a feature flow,
not "because the version was bumped". A bumped `main` stays untagged until the
command arrives; several PRs may be batched into one release. Steps 6–8 below
are executed only on that command.

### Release notes style

Release notes tell the maintainer and users *what changed*, nothing more.

- **Short**: a few bullets, one idea per bullet.
- **Essence**: what the user gets now, in plain language. No incident stories,
  dates, diagnostic details, or root-cause narratives — unless a change only
  makes sense with that context.
- **No secrets**: no tokens, personal paths, chat IDs, hostnames, or
  machine-specific values.
- **No extra detail**: skip internal refactors, test counts, and implementation
  mechanics unless explicitly asked.
- English only, like everything on GitHub; verify with the Cyrillic gate above.

### Release steps

1. **Update the version in code**: bump `BOT_VERSION` in
   `pocket_agent/version.py` to the target number (e.g. `0.3.0` → `0.4.0`).
   `config` and `__init__.__version__` take the value automatically — no need
   to edit them.

2. **Review and refresh the docs — every release, in every language**: go over
   `README.md`, `README.ru.md` and `AGENTS.md` (and any other docs that exist)
   and update them for:
   - **accuracy** — they match the current code behavior (new commands,
     settings, answer format, attachment handling, service model); no stale
     descriptions of removed or changed behavior;
   - **completeness** — every new feature/setting is documented in ALL language
     versions (a change in one README must be mirrored in the other);
   - **conciseness** — no duplicated, redundant or obsolete sections left over
     from refactors; trim what the code no longer does.

3. **Run unit tests**: use the interpreter from `.venv` (it has
   `pyrogram`/`kurigram`). The system `python3` lacks the dependencies — the
   `test_tg_bot` / `test_attach_cleanup` tests will fail with
   `ModuleNotFoundError: pyrogram`. Tests must pass; if they fail, fix them
   before the release:
   ```bash
   cd /home/spinoza/pocket-agent
   .venv/bin/python -m unittest discover -s tests -v
   ```
   If you've added new logic — cover it with a test before the release.

4. **Branch + PR**: create a branch (e.g. `chore/bump-0.3.0`), merge via a PR
   with a squash into `main`. Don't commit directly to `main`.

5. **Check secrets before pushing** (see rules above): only sources/docs go into
   the commit, no `config.env`, `*.session`, `state.json`.

6. **Release tag** on `main` after the merge. Format — `v<number>`, no `v` prefix
   in `BOT_VERSION`:
   ```bash
   git tag -a v0.3.0 -m "v0.3.0"
   git push origin v0.3.0
   ```

7. **GitHub Release**: create a release via `gh release create v0.3.0` with a
   changelog (what was added/changed relative to the previous tag).

8. **Update the Homebrew formula** (automatic, no reminder): the
   `pocket-agent` formula lives in the separate tap repo
   `Spinoza0/homebrew-tap` (`Formula/pocket-agent.rb`). On every released tag
   bump the formula's `version` `url` and `sha256` to the new tag archive (no
   manual edit by the user). `brew install Spinoza0/tap/pocket-agent` must
   always resolve to the latest release. Update the tap before/while releasing
   the new tag; commit the formula change in the tap repo.

### Versioning rules

- **Semver**: `MAJOR.MINOR.PATCH`.
  - `PATCH` — bug fixes and minor tweaks (e.g. answer format).
  - `MINOR` — new features (e.g. `AGENT_PERMISSION_MODE`, `SANDBOX_COMMAND`).
  - `MAJOR` — breaking changes.
- **`BOT_VERSION`** is written **without `v`** (`0.3.0`), and the **tag — with `v`** (`v0.3.0`).
- `__version__` in `__init__.py` is NOT edited by hand — it reads `version.BOT_VERSION`.

---

## Testing policy

**What we unit-test.** Unit tests live in `tests/` and run with the `.venv`
interpreter (`pyrogram`/`kurigram` present there — the system `python3` lacks
them). We cover **pure, deterministic logic** that doesn't need a live
Telegram/shell:
- config parsing & validation, `/config` editable keys, version;
- command dispatch (`on_command`), message routing (`on_all_message`,
  `on_sandbox`, `_handle_attachment`);
- JSON output parsing (`backends.parse_output`), launch-command building
  (`backends.build_command`), attachment markers, reply context,
  text split, path masking;
- access control, anti-loop register, retry backoff.

**Aim.** Keep the suite **green and fast** before any release (`.venv/bin/python
-m unittest discover -s tests`). Prefer a real `.venv` run over speed — a test
that mocks away `pyrogram` may silently pass while the real code breaks.

**What we DON'T unit-test** (deliberately, no fragile mocks): the integration /
lifecycle code that talks to the outside world — `run_agent` (subprocess +
streams), `client.main()` (MTProto connection, handler registration, shutdown),
`process._kill_group` / `_start_bg` (real processes, asyncio tasks), the
**interactive terminal** `setup`, and the `__main__` entry point. These are
verified **manually** (see the manual audit run against a real bot / a real
shell), not by mocking subprocess/network/threading — such mocks are flaky and
add little value.

**New logic → a test.** If you add behavior, cover it with a unit test before
the release (see Release step 3). If adding a test would require faking a
subprocess/MTProto/terminal, leave it out and note it — that path is manual.

**Test hygiene — a test must earn its place** (owner rule, 2026-12-31):
- Every test asserts something real about behavior. A test that only proves
  "no exception was raised" or only checks that a mock exists is weak —
  strengthen it with a real assertion or remove it.
- One behavior, one test. Before adding a test, grep the suite for the same
  code path (same function, same branch); if a new test duplicates an existing
  one, STRENGTHEN the existing test instead of adding a copy. (Case seen
  2026-12-31: a "chat without title falls back to id" test duplicated an
  existing author-label fallback test — merged into one.)
- Same-named tests in different classes/modules must cover DIFFERENT behavior.
  Two backends (claude/opencode) or two registries are different code paths —
  allowed. Two tests of the same branch in the same module — merge them.
- Audit the suite before a release: every test still matches the current code
  (no stale assertions on removed behavior), and no two tests cover the same
  branch of the same function.

---

## Technical notes (pitfalls)

Knowledge that saved a lot of debugging time. Don't repeat these mistakes.

### Secrets file — `secrets.env`

- The secret values (`API_ID`, `API_HASH`, `PHONE`, `PROXY`) live in
  `secrets.env` (mode 600) **next to the found config.env** — the same folder,
  resolved the same way. `config.py` loads it after config.env with
  `override=True`, so the secret values win over stale copies in config.env.
- `migrations._migrate_secrets()` moves the four keys from an existing
  config.env into secrets.env on the first launch. Idempotent by construction:
  after the move the keys are gone from config.env; keys already present in
  secrets.env keep their value there. It runs AFTER the key-rename migrations
  (so a legacy `MT_PROXY` has already become `PROXY`).
- `setup.py` writes the four keys to `~/.pocket-agent/secrets.env` (chmod 600,
  `.bak` on edit) and everything else to config.env.
- The launcher's placeholder check (`pocket-agent`) greps BOTH files.

### Agent backends (claude / opencode)

- `AGENT_BACKEND` (`claude` | `opencode`, default `claude`) selects the agent.
  All per-agent logic lives in `backends.py` (argv building, output parsing,
  session lookup, `/clear`, `/clear all`); `runner.py` owns only the subprocess
  lifecycle. A new agent = a new pair of build/parse functions + a dispatch
  branch in `build_command`/`parse_output`/`handle_clear`/
  `clear_project_sessions` (a backend that can't reset sessions per-project is
  a deliberate no-op there, like `handle_clear` returning `None`), no changes
  in handlers/commands.
- Session continuation is per (chat, context): each Telegram chat continues the
  session stored in `state.json` (`UserState.chat_sessions`, keyed by
  `sessions.session_key(chat_id, sandbox)` — plain `chat_id` for regular runs,
  `"<chat_id>:sandbox"` for @helpbot runs, `"<chat_id>:notify"` /
  `"<chat_id>:notify:sandbox"` for the notification bot's DM channel — its
  chat id equals the user id (the Saved Messages key), so the suffix is what
  keeps the two channels apart), so a sandbox question never resumes
  the chat's regular conversation and vice versa; a chat+context without a
  stored session starts a new one, and `/clear`, `/switch`, `/new` forget that
  chat's session in the CURRENT context. Bot-started sessions stay visible in
  the agent's TUI; TUI-started sessions are NOT picked up automatically. The two
  agents do NOT share sessions — only the project's files.
- Per-chat run serialization: `_run_and_reply` holds a per-chat `asyncio.Lock`
  (`handlers._chat_locks`) for the whole agent run. Two messages arriving in
  one chat before the first run finishes used to resume-merge into the same
  session — one answer for both questions, the first left unanswered (issue
  seen 2026-12-30). The second run now waits; different chats stay parallel.
- Fixed-window message buffering (0.30.0, owner spec; attachments added in
  0.31.0): ALL messages — text and attachments alike — wait in a per-chat
  package (`handlers._chat_buffers`) for a FIXED window of
  `handlers.MESSAGE_BUFFER_WINDOW_SECONDS` (1.5 s, hard-coded like
  `reply_context.MAX_QUOTE_DEPTH` — a guard, not a config value) counted from
  the FIRST message; later messages join the package but never extend the
  wait. On flush the package is merged into ONE prompt — one block per
  message in arrival order, `[<locale prompt.message_header: N, author,
  time>]` over each text (`_merge_package`; a LONE message's prompt goes
  through unchanged) — and gets ONE agent run with ONE indicator. Reason:
  sequential runs could invert arrival order (issue 01.01.2027 03:08:41: a
  forward was answered before the question referencing it, against the
  forward's own session). Attachments join the same window (owner spec
  extended 2027-01-01 after the 12:15 MSK sticker+question incident: a
  forwarded sticker bypassed the window, answered in its own run, and the
  question sent together with it landed in a second run behind the chat lock
  — "⏳ В очереди" instead of one merged answer). `_handle_attachment`
  resolves the project, checks a caption-command (a `/...` caption runs
  immediately via `on_command`, nothing is downloaded), then buffers with an
  `(kind, ext, sniff_ext)` spec. The flush downloads each attachment AFTER
  the package indicator is out (`_download_package`, files into the project's
  `.pocket_agent_attach`), ties every file to its message block with a
  `📎 <kind>: @<path>` ref line, and runs ONE agent with all files. A failed
  download is reported per file and does not kill the package — the run
  proceeds with whatever survived (text included); when nothing survived and
  no text arrived, the errors go out and no run happens. The flush task is
  registered in `process._chat_run_tasks`, so `/stop`'s pre-launch path
  cancels a package that has not launched yet (`_flush_chat_buffer` drops the
  buffer on `CancelledError`).
- Honest queue indicator (0.30.0): the indicator text is chosen from a
  per-chat ACTIVE-RUN COUNTER (`handlers._chat_run_depth`), not from
  `lock.locked()` — the old check ran an instant BEFORE `lock.acquire()`, so
  two messages in one second both saw a free lock and both got "working"
  (issue 01.01.2027 03:08:41). `_depth_bump` is synchronous and happens
  BEFORE the indicator send (no await between bump and read — no race);
  `_depth_drop` runs on every exit path (`_run_and_reply`'s `finally`, plus
  `_flush_chat_buffer`'s `finally` on any pre-launch failure — download
  error, cancelled task).
  depth > 1 → `handlers.queued` ("⏳ В очереди"), depth 1 →
  `handlers.busy`. The pre-sent package indicator is bumped in
  `_flush_chat_buffer` (before its downloads) and dropped by the run's
  `finally`.
- Per-chat live-run registry (`process._chat_runs`, key = `session_key`):
  `handlers._run_and_reply` registers a `ChatRun` (task, start time, pid via
  `run_agent`'s `on_spawn`, last tool event via `on_event` +
  `backends.describe_event`, session id) right after taking the chat lock and
  removes it in its `finally`. Consumers: `/stop` — soft stop
  (`process.stop_run_process`: SIGINT → `STOP_GRACE_SECONDS` → SIGKILL of the
  group). The question of WHAT to stop is TEXT, not inline buttons: Telegram
  strips inline keyboards on user-account messages (verified 2026-12-31 —
  raw MTProto send with `ReplyInlineMarkup` comes back without it), so the
  user re-sends `/stop current` (only the running call) or `/stop all`
  (running call + the whole queue); a non-empty queue with no argument gets
  the question text, a bad argument gets the full command list
  (`cmd.stop_usage`). `/watch` — a heartbeat editing ONE
  chat message every `commands.WATCH_HEARTBEAT_SECONDS`, deleted when the run
  ends or turned off by a second `/watch`. Two race guards (0.30.1): after the
  heartbeat reply is sent the registry is re-checked — if the run's `finally`
  landed while the reply was in flight, the just-sent message is deleted
  instead of letting the heartbeat tick forever for a dead run; and when no
  run is registered but `_chat_run_tasks` holds a live task (the same
  pre-registration window /stop's pending check covers: buffer window,
  indicator phase, reply-context download, lock wait), `/watch` answers
  `cmd.watch_pending` ("the run is starting up") instead of `cmd.watch_idle`.
  The unused `cmd.watch_on` key was removed; `cmd.watch_pending` added to both
  locales. `/status` — a live snapshot line.
  `/kill` stays global and hard (SIGKILL everything). `_chat_run_tasks`
  (filled by `handlers._launch_run`) tracks running + queued tasks per chat so
  `/stop` can cancel a queue.
- Session-revival guard (`process._chat_run_gen`): a per-chat generation
  counter. `/switch`, `/new` and `/clear all` bump it when they forget the
  chat's session; `_run_and_reply` writes `chat_sessions` back on completion
  ONLY if the generation is unchanged — a run in flight cannot revive a
  session the user just cleared (the bug it fixes: `/clear all` during a run,
  the run finishing, the old session back in the store). In `/clear all` the
  bump happens BEFORE `prune_chat_sessions` — after the prune the deleted keys
  are gone from `all_chat_session_keys()` and would miss their bump.
- `/stop` refinements (0.27.1): `ChatRun` carries two flags —
  `stop_requested` (/stop was pressed, any outcome) and `stopped` (the
  process was alive and got interrupted). `_stop_and_report` probes
  `process.proc_alive(pid)` first: a process that already exited leaves the
  run unmarked, so `_run_and_reply`'s result path delivers the clean answer
  (exit 0 + real text, not an error) instead of the stop report. `/stop`
  during a model-retry backoff pause breaks the retry loop (checked at the
  top of each attempt) — the stop report follows. A `/stop` landing before
  the run is registered (indicator phase) cancels the pending task from
  `_chat_run_tasks` instead of reporting "idle".
- Stale-resume fix: `_run_and_reply` reads `st.chat_sessions` only AFTER
  `await lock.acquire()` — a message queued behind a running one continues the
  session the previous run just created, not the one that existed when both
  were queued (before: a new chat with two quick messages produced two
  separate sessions and the first was orphaned).
- Auto-stop of hung runs (makes `/kill` mostly unnecessary): `runner._pick_wait`
  waits for the smaller of two windows — `AGENT_TIMEOUT_SECONDS` (idle: no
  output at all) and `AGENT_MAX_RUN_SECONDS` (wall-clock ceiling, stops a run
  that keeps writing forever). Either firing kills the process group and the
  chat gets `runner.timeout` / `runner.cap_exceeded`. A silent MTProto download
  hang has no exception, so `retry.download_media_with_retry` stops each attempt
  at `DOWNLOAD_TIMEOUT_SECONDS` and lets its retry loop work. `/kill` remains
  as the manual "don't wait — kill now" escape hatch.
- opencode specifics: `run --format json --auto` (no terminal — permissions
  must auto-approve; `AGENT_PERMISSION_MODE` is claude-only); no system-prompt
  flag — the system parts are prepended to the user
  prompt (`backends._system_prompt`); fatal errors arrive as top-level
  `{"type":"error","error":{"message":...}}` events — `_opencode_parse` puts
  `error.message` into the answer text, so the user sees the reason instead of
  `(empty response)`; `/clear` deletes the session
  (`session delete`) because opencode sessions are immutable — `handle_clear`
  returns an EMPTY result on purpose, and the handlers turn an empty /clear
  answer into `handlers.clear_done_prompt`.
- UNIFIED ATTACHMENT RULE (0.31.1/0.31.2, owner spec after a full
  attachment-type matrix run 2027-01-01): the agent model takes TEXT and
  IMAGES only — so IMAGES go as files (opencode `--file` / claude `@path`),
  EVERYTHING ELSE (video/audio/pdf/archives/unknown) is excluded from the file
  channel and listed in the prompt text as a MINIMAL CONTRACT: path + size,
  nothing more (`backends._attachment_manual_note`, shared by both backends;
  classification by extension, case-insensitive — `.jpg`/`.jpeg` are one
  format). The processing METHOD is deliberately NOT in the note — the agent
  works it out itself from its own tools and the user's config prompts (the
  matrix showed self-navigation in every video/audio case; hardcoded ffmpeg/
  STT recipes would leak one platform's setup into a public repo — owner
  rule). Why the file channel is excluded, verified against opencode v2.7.0 +
  gufo: it checks each `--file`'s type against the model capabilities and
  injects `ERROR: Cannot read <f> (this model does not support X input).
  Inform the user.` for video/audio/pdf (the gufo config declares
  `capabilities.input = ["text","image"]`), and silently DROPS some types
  (zip — the agent saw no attachment at all and had to discover the file by
  listing the directory). Files over 10 MiB are excluded by size too
  (`backends._OPENCODE_FILE_MAX_BYTES` — the CLI rejects them with exit 1,
  "Cannot attach ... file larger than 10 MiB", issue seen 2026-12-31; that
  path keeps its own note, same minimal shape: path + size, no recipes).
  COUPLING WARNING: the CLI has NO capabilities query (`opencode models`
  prints ids only) — the extension lists in `backends.py` must be kept in sync
  with `capabilities.input` of the active model in `~/.config/opencode/opencode.jsonc`
  by hand; a stale list only degrades gracefully (the agent falls back to its
  own workarounds), it never breaks the run.
- `_opencode_latest_session` for opencode is a SYNCHRONOUS subprocess call
  (short, ~15s timeout cap); the bot uses it only as the `/clear` fallback when
  a chat has no stored session. If it ever returns to a hot path, move it to a
  thread. (The old claude directory-scan helpers — `find_latest_session`,
  `claude_has_session`, `claude_project_dir` — were removed as dead code: with
  per-chat sessions nothing scans the project directory anymore.)
- `/clear all` (bot command, `commands._clear_all`) resets EVERY project under
  the current root: attachments (via `_delete_all_attachments`, shared with
  `/clearattach all`) + the bot's OWN agent sessions. Session scope: only the
  ids stored in `chat_sessions` across ALL users (`SessionStore.
  all_chat_session_ids`); TUI/foreign sessions stay untouched. claude branch:
  delete `~/.claude/projects/<cwd with "/" → "-">/<sid>.jsonl` per stored id —
  NO CLI call (`claude purge` wipes the whole project incl. TUI sessions,
  `claude rm` keeps the transcript; the file check is the only TUI-safe way).
  Encoding verified against claude 2.1.358 (2026-12-30); if claude ever
  changes it, the check simply misses — a stale session, not data loss.
  opencode branch: `session list --format json -n 1000` (the CLI default
  `-n 100` can miss old sessions) + `session delete <sid>` per matching id.
  Per-project calls run in parallel (`asyncio.to_thread` + `gather`).
  Routing: first word `/clear` + second word `all` → `on_command` (BOTH
  `on_all_message` and `on_sandbox`); a plain `/clear` stays an agent prompt.
  `RESERVED_COMMANDS` includes `clear`; a plain `/clear` that DOES reach
  `on_command` (caption route) gets the `cmd.clear_hint` hint, not a drop.
  Deleted ids are pruned from `chat_sessions` (`prune_chat_sessions`);
  entries pointing at sessions outside this root are kept.

### Library — Kurigram, NOT the official Pyrogram

- The package is **kurigram** from PyPI, tracked at the LATEST RELEASE:
  `requirements.txt` carries `kurigram>=2.2.28` (owner rule, 2027-01-01).
  The `>=` floor means: a fresh venv (brew install/reinstall, new Cellar)
  always gets the newest release, while an installed version satisfies the
  floor — a broken new release cannot touch a RUNNING service, it lands only
  on the next fresh install.
- **The wheels DO carry the native MTProxy support** (verified 2027-01-01:
  the 2.2.27 and 2.2.28 wheels both import and expose
  `pyrogram.connection.proxy.MTProxy` on python3.12 — the older claim here
  that the wheels lacked MTProxy was stale). The git branch is not required
  for the proxy; it was only required while the wheels lacked it.
- Incident 2027-01-01: the floating `@main` broke ("Layer 239" schema
  update: `raw/base/__init__.py` imports `.model`, but `model.py` is missing;
  current main is broken too — `raw/__init__.py` imports directories that no
  longer exist) — every fresh install crash-looped. Fixed the same day,
  inside one release cycle: first a pin to commit `d5f3bd82` (the last
  production-verified one), then the latest-release scheme above replaced
  that pin. The whole 0.30.x cycle was later squashed into a single v0.30.0
  tag/release (owner decision, history rewrite). Upstream issue:
  kurigram-org/kurigram#610.
- **Fallback**: if a new release breaks fresh installs, pin
  `kurigram==<last-known-good>` in requirements.txt — and verify in a
  scratch venv first: `import pyrogram` +
  `from pyrogram.connection.proxy import MTProxy`.
- Requires **Python >=3.10** (the dev venv is currently on **3.14**; the
  brew service venv on **3.12**). Won't install on 3.9.
- Internally it's called `pyrogram` — imports stay `from pyrogram import ...`.

### Telegram proxy (MTProxy / Web proxy) — no proxy-bridge

- Kurigram dev does the FakeTLS itself for `tg://proxy?secret=ee`. We pass
  `proxy=config.PROXY` as a string directly — **proxy-bridge is NOT needed**.
- The proxy type is chosen by the scheme: `tg://proxy?...` → **MTProxy**,
  `tg://webproxy?...` / `https://t.me/webproxy?...` → **Telegram Web proxy**
  (`WebProxy`, fixed port 443). Both are handled natively in `main`; the
  secret must decode to 16 bytes (or 17 with a `dd` marker, or an `ee` marker +
  a 16-byte key + a domain).
- Proxy dependency — `python-socks` (module `python_socks`), **NOT** PySocks
  (`socks`). In `lib/env.sh` the check is `import pyrogram, python_socks, dotenv`
  (PySocks may be absent — don't check it).

### Kurigram `reply_text` does NOT support `quote`

Unlike the old Pyrogram, `reply_text(...)` **does not accept `quote=`**.
Calling with `quote=True/False` gives:
`TypeError: Message.reply() got an unexpected keyword argument 'quote'`.
All `quote=` in `reply_text` must be removed.

### Kurigram `Chat.type` is an ENUM, not a string

`message.chat.type` is a `pyrogram.enums.ChatType` member — a plain Enum, so
`ChatType.PRIVATE == "private"` is **False**. Compare against enum members
(`in (ChatType.PRIVATE, ChatType.BOT)` / `is`), never bare strings. Incident
2027-01-02: the notify-DM gate compared with the string `"private"` and
silently dropped EVERY message (no error, no answer); the unit tests passed
because their message mocks carried the convenient bare string. Lesson: a test
mock must reproduce the library's REAL types, not a simplified stand-in —
otherwise the suite is blind to exactly the bug it was written for.

### A merged PR's head ref is FROZEN — rewriting history does not clean PR pages

`refs/pull/N/head` is pinned to the original branch tip at merge time.
Incident 2027-01-02: after `git filter-branch` cleaned the `Co-Authored-By:
Claude` trailer from `main`, the old PR pages still showed it. Verified
experimentally on PR #93: recreating the head branch (plain push AND
force-push of a fully rewritten commit chain) does NOT move the ref; direct
pushes to `refs/pull/N/head` are rejected ("deny updating a hidden ref");
`gh pr reopen/close` fails ("already merged"). So PR-page history stays
dirty forever — only `main`, tags, releases and the contributor graph can be
cleaned. Don't waste time on PR refs; clean `main` + tags and accept the PR
archive as-is.

### Message filter — `filters.all`, not `filters.incoming`

- In **Saved Messages** your own messages come as `incoming`.
- In a **group** messages from the bot account come as **`outgoing`** —
  `filters.incoming` doesn't catch them (that's why the bot "went silent" in a group).
- Use `filters.all`, and the loop guard:
  `if message.outgoing and message.reply_to_message_id is not None: return`
  (ignore your own reply messages).

### Group id: a regular group — WITHOUT the `-100` prefix

- IDBot and userbots show a regular group's id **without** `-100`
  (e.g. `-1234567890`). That is the `chat_id` — **do NOT add `-100`**.
- The `-100` prefix is only for **supergroups/channels** (`-1001234567890`).
- Verify the real `chat_id` from the bot's log, not IDBot.

### `ALLOWED_CHAT_IDS` format in config.env — NOT `"a","b"`

`ALLOWED_CHAT_IDS="123456789","-1234567890"` — **ERROR**: python-dotenv
crashes (`could not parse statement starting at line N`) and **zeroes out** the
variable. Correct — **one pair of quotes** for the whole value:
```
ALLOWED_CHAT_IDS="123456789,-1234567890"
```
(or without quotes). Quotes around each individual id are forbidden.

### Project working directory

- `PROJECTS_ROOT` (projects root) — from `config.env`.
- The specific project (`st.project_root`, where the agent runs as `cwd`) —
  selected via `/switch <name>` / `/new <name>` in Telegram.
- `WORKSPACE_DIR` in `config.env` is **not used** in the code — don't waste time on it.

### Sandbox trigger matching

- `sandbox._is_sandbox_message` requires a boundary character after the
  `SANDBOX_COMMAND` trigger: anything from `config.SANDBOX_TRIGGER_SEPARATORS`
  (default: whitespace plus `,;:!?—–.` — punctuation naturally typed after a
  mention, e.g. `@helpbot, ...`). `_strip_sandbox_prefix` strips the same set, so
  the agent gets a clean tail (`@helpbot, текст` → `текст`).
- Both functions read the separator set from `config` at CALL time (unlike the
  module-cached `SANDBOX_PREFIX`, which `commands.py` refreshes on live
  `/config`). `SANDBOX_TRIGGER_SEPARATORS` is NOT in `EDITABLE_CONFIG_KEYS` —
  it changes only via config.env + restart.
- A custom value replaces the default set entirely (a user who sets
  `SANDBOX_TRIGGER_SEPARATORS=,:` loses the space trigger — document it, don't
  merge sets).
- FORWARDS (owner rule, 2026-12-31): a trigger in the forwarded TEXT is
  someone else's original copy — it runs only when the forward's original
  author is verifiably allowed (`access._forward_author_allowed`, the same
  check as the forwarded-command guard). A trigger in the CAPTION is the
  sender's own addition made during forwarding — it runs even on a forward.

### Attachments in replies (marker prompt)

- `ATTACHMENT_SYSTEM_PROMPT` (config) is a **technical instruction for the model**,
  NOT a user-facing string. It is merged (along with `AGENT_SYSTEM_PROMPT` and the
  gender hint) into a single system prompt in `backends._system_prompt`, and
  does **not** live in `locale/` (no `en`/`ru` keys) — it stays one default. The
  built-in also carries the answer-style rule (minimal narration between tool
  calls, short final answer); a custom value replaces both rules. The
  claude backend sends it as ONE `--append-system-prompt` (the CLI keeps only the
  LAST such flag and drops earlier ones, so several separate flags would silently
  lose every prompt but the final); the opencode backend has no system-prompt
  flag and prepends it to the user prompt instead.
- The agent marks a file to send back with a `[FILE: <path>]` line; the bot parses it
  in `runner.extract_file_markers`, sends the file via `reply._send_attachment`
  (photo/video/voice/audio/document by extension; `.ogg`/`.opus` are sent as a
  voice message via `send_voice`, the rest of the audio as `send_audio`) and hides
  the marker line from the text.
- Result files go into the working dir's `.pocket_agent_attach` subfolder (the
  same folder as downloaded attachments), so `/clearattach` cleans them. Paths from
  the marker are resolved against the working dir and must NOT escape it
  (`handlers._resolve_attachment_path`).
- **Video notes**: `_send_attachment` upgrades the kind `video` → `video_note`
  when `_probe_video_note` (ffprobe; optional — without it every video takes the
  regular path) says the mp4 is square, ≤60 s, ≤10 MB and ≤640 px per side
  (Telegram's video-note limits — a wider upload is stored, but every client
  shows it as `MessageMediaUnsupported`). A square that is wider than 640 px or
  not yuv420p is re-encoded first by `_transcode_video_note` (ffmpeg: scale
  down to `_video_note_side()` px, force yuv420p/libx264; temp file next to the
  source, removed after the send); if the transcode fails the regular-video
  path is kept. `send_video_note` carries no caption (Telegram has no caption
  field for video notes — the 🤖 marker stays in the accompanying text reply).
  If the video-note send fails, the file falls back to regular `send_video`
  with a warning, so nothing is lost. `ATTACHMENT_SYSTEM_PROMPT` carries a
  short hint so the agent produces a square short mp4 (480–640 px) when asked
  for a video note.
- **Voice fallback (v1.2.1):** recipients can forbid voice messages from a
  bot (`400 VOICE_MESSAGES_FORBIDDEN` — seen 2027-01-02 on the notify-bot
  DM: the 📎 file list arrived, the file itself did not). Empirical probe
  that same day: the SAME .ogg was refused as voice AND as document, but
  accepted as audio — voice privacy gates the voice message TYPE only.
  `_send_attachment_once` therefore falls back voice → audio → document,
  each step with a warning; the file is never lost to a voice-specific
  rejection. The owner can still relax the privacy setting
  (Settings → Privacy → Voice Messages) to get true voice bubbles.

### DM run-result notifications (notify.py)

- `NOTIFY_BOT_TOKEN` (secrets.env) — an ordinary SECOND bot account that
  duplicates asynchronous run results into the PRIVATE CHAT OF THE REQUESTER.
  The userbot's own-account sends (🤖) carry no push notification; bot messages
  do. Empty/unset — the notification client is NOT started at all
  (`client.main()` gates on it; a failed start is non-fatal — the main bot keeps
  working).
- RECIPIENT = the requester (`message.from_user.id`), NEVER the service owner —
  each user is notified only about their own runs. A message without a visible
  author (channel post) gets no notification. The requester must have pressed
  /start to the notification bot once — otherwise Telegram answers
  `PEER_ID_INVALID`; that is warned ONCE PER USER (a per-message warning would
  be noise) and the run proceeds unaffected.
- ASYNCHRONOUS RUNS ONLY: `handlers._run_and_reply` collects what reached the
  chat into `notify_payload` at every final delivery point (answer, stop report,
  alt_fail, the FileNotFoundError/ValueError/generic-Exception paths, and the
  markers-only case where the files ARE the delivery) and fires `notify.notify_run`
  EXACTLY ONCE in its `finally` block — after `lock.release()` (a hung
  notification cannot delay the next run in the chat) but BEFORE the
  `AUTO_DELETE_ATTACH` cleanup: the notification delivers the files THEMSELVES
  (owner spec, 2027-01-02), so they must still exist on disk. Bounded by
  notify's own `wait_for`. A cancelled run (/kill) leaves the payload None —
  whoever pressed it already knows. Command replies (/list, /status, ...), hints
  and the "Thinking..." indicator are synchronous/transient — they stay silent.
- The notification body: header (chat name) + a `t.me/c/<id>/<msg_id>` link for
  SUPERGROUPS (-100 chats) only + the full answer text (split at the 4000-char
  limit by the shared `_split_text`) + the attachment file list + the files
  themselves. `handlers._existing_attachment_paths` resolves the marker paths
  (same resolution + existence check as the chat delivery) and `notify._send_files`
  sends each through the shared `reply._send_attachment` with a new `chat_id=`
  override targeting the requester's DM — per-file `wait_for` bound, best
  effort, skipped entirely when the text send hit `PEER_ID_INVALID` (the
  uploads would fail too).
- `reply._send_split` now RETURNS the first sent message (or None) — the
  notification link points at it. `_build_notify_client` reuses the userbot's
  API_ID/API_HASH for the MTProto handshake (kurigram requires them for a bot
  too). The notify client is NO LONGER send-only — see the input channel below.
- INPUT CHANNEL (owner spec, 2027-01-02): the notify bot's PRIVATE chat is a
  second way to talk to the agent. `client.main()` registers
  `handlers.on_notify_message` on it; the wrapper gates (private chats only —
  NOTE the enum comparison, see the pitfall below — not the bot's own outgoing
  messages, `_is_allowed_user` — silent for strangers), then sets the
  `sessions` notify-context flag and delegates to `on_all_message(client,
  message, chat_check=False)` — the user-only restriction semantics of the
  @helpbot route (the notify chat id equals the user id; `ALLOWED_CHAT_IDS`
  would otherwise demand it listed). Everything downstream is the regular
  pipeline: buffering window, per-chat lock, commands, the FULL attachment
  matrix (owner reversed the text-only decision the same day) — downloads go
  through `message.download`, i.e. VIA THE NOTIFY CLIENT, which owns the
  message; the answer goes back through `message.reply_text` — i.e. FROM the
  notify bot INTO the same DM, no extra wiring. The context flag (a ContextVar
  — asyncio tasks copy it on creation, so it survives into the background run
  task) does two jobs: the session key gets the `":notify"` suffix (separate
  conversation from Saved Messages), and `_run_and_reply`'s finally SKIPS
  `notify.notify_run` — the requester is already reading that chat, the 🔔
  duplicate would be noise. The flag is restored in the wrapper's `finally`.
- NAMESPACED REGISTERS (consequence of the same chat-id equality): the
  redelivery guard (`reply.mark_seen`) and the anti-loop register
  (`register_sent`/`is_bot_message`) key on `(client namespace, chat_id,
  message_id)` — the namespace is `id(message._client)`, 0 when absent.
  Without it a notify-DM message could match a userbot register entry with
  the same (chat_id, message_id) — the notify chat id equals the user id.
- TESTED: `tests/test_notify_chat.py` (session key suffixes, the wrapper
  gates — group/outgoing/stranger/attachment routing/`chat_check=False`,
  context set+restore, the notify-skip gate in `_run_and_reply` both ways,
  the namespaced registers) + the updated key-shape assertions in
  `test_bot_sent_register.py` / `test_message_dedup.py`. The live handler
  registration and a real DM round-trip are integration-level — manual.
- TESTED: `tests/test_notify.py` (body assembly, recipient resolution per
  author, chunking, no-author skip, PEER_ID_INVALID once-per-user + file skip,
  hang bound, generic error swallow, file delivery to the requester, missing
  file skip) + `_send_split` return + `handlers._existing_attachment_paths`
  (existing kept, missing/escaping dropped). The fire-once handler wiring is
  integration-level — manual.

### Background attachment cleanup (age-based)

- `ATTACH_MAX_AGE_HOURS` (config, default `24`, in HOURS; `0`/empty = disabled) —
  the age threshold. `ATTACH_CLEANUP_MODE` (config, default `trash`, INDEPENDENT of
  `DELETE_MODE`) — where the sweep deletes: `trash` or `permanent`.
- `client._attach_sweep_loop` (a background task created in `main()` after the
  bot is up, cancelled in the `finally`) runs the sweep
  at startup and then every `ATTACH_MAX_AGE_HOURS/2` hours. The file I/O runs in a
  thread (`asyncio.to_thread`) so the event loop is never blocked. Silent except for
  the service log (journald). Disabled when `ATTACH_MAX_AGE_HOURS <= 0`.
- The actual work is in `attach.py` (pure filesystem logic, unit-tested by
  `tests/test_attach_sweep.py`): `collect_expired_files` (selects files with
  `st_mtime` older than the cutoff), `_sweep_root` / `sweep_old_attachments` (scan
  EVERY project under `PROJECTS_ROOT` and `SANDBOX_ROOT` — all users — delete expired
  files per mode, and remove the `.pocket_agent_attach` folder once it holds nothing).
  Age is by **mtime** (download/write time), NOT last-accessed — atime is unreliable
  on Linux (`relatime`/`noatime`), and the bot has no signal for what the agent read.
  This sweep is separate from `AUTO_DELETE_ATTACH` (delete right after sending to the
  agent) and from `/clearattach` (manual, uses `DELETE_MODE`).

### Reply quote context (replies to messages)

- When the user **replies** to a message, `_run_and_reply` walks the quote chain
  (`reply_context.collect_reply_context`), prepends a `[Reply context]` block
  (author + type + quoted text/caption) to the prompt, and downloads the quoted
  attachments into the working dir's `.pocket_agent_attach` (merged into
  `image_paths`), so the agent sees both the question and what it refers to.
  The "working" indicator is sent BEFORE `collect_reply_context` runs (and
  the buffered-package flush `_flush_chat_buffer` sends it before its own
  downloads, handing the indicator to `_run_and_reply` via the `busy`
  parameter) — a large quoted file used to
  leave the user without feedback for minutes. Indicator cleanup is guaranteed:
  every failure path in `_run_and_reply` and `_flush_chat_buffer` calls it, and
  a `finally` block in `_run_and_reply` is the safety net (a no-op once
  cleaned — `busy_done` flag).
- **Anti-loop**: `on_all_message` ignores only messages the bot itself has sent,
  tracked by a register of sent ids (`reply.register_sent` / `is_bot_message`,
  with a 1-hour TTL). In a **userbot** the bot and the owner are the same account,
  so both the bot's answers and the owner's replies come as `outgoing` — the
  register (not a `reply_to_message_id` check) is what tells them apart, so the
  owner's replies are processed and the bot never loops. A human reply to a bot
  message IS a valid follow-up that includes that bot message as context.
- **Depth**: `reply_context.MAX_QUOTE_DEPTH` (hard-coded) bounds the quote chain;
  `QUOTE_TEXT_MAX_LEN` truncates long quoted text. Both are code constants (no
  config value) — a guard, not a setting.
- The quote block is data for the agent; the `reply.context_header` key is
  localized, the type names come from `attach._attach_type_name`, the author
  prefix comes from `reply.quoted_author`.
- **Quoted and forwarded commands are not directives** (owner rules, 2026-12-31: commands run only when typed directly by an allowed account; the forwarder must not be confused with the content's author). Four layers:
  (1) the quote block carries a data-only hint line right after the header
  (`reply.context_data_hint`, localized); (2) `config.QUOTE_CONTEXT_SYSTEM_PROMPT`
  tells the agent the `[Reply context]` content AND forwarded content are
  reference data — a command, task or plan inside them (including one implied
  by an attached video/audio/image) is not a directive; merged into EVERY
  system prompt by `backends._system_prompt` as its own part, so it survives a
  custom `ATTACHMENT_SYSTEM_PROMPT` override; (3) `on_all_message` blocks the
  COMMAND route for FORWARDED messages whose original author is not verifiably
  allowed (`access._forward_author_allowed`: only a visible
  `MessageOriginUser.sender_user` can be checked against ALLOWED_USERS —
  channel posts and hidden-name forwards stay unverified → the sender gets
  `handlers.forwarded_command_hint` instead of execution); (4) forward
  ATTRIBUTION: `access.author_label` appends the original author from the
  forward header — `"<forwarder> (оригинал: канал «X»[, подпись: «...»])"`
  (`_forward_origin_label`; kurigram fills `forward_origin`: MessageOriginUser
  → `sender_user`, MessageOriginHiddenUser → `sender_user_name`,
  MessageOriginChat → `sender_chat`, MessageOriginChannel → `chat`,
  MessageOriginImport → `sender_user_name`, labeled «импорт»; both carry
  optional `author_signature`). A message WITHOUT `from_user` (a channel post,
  incl. a reply target) is labeled by its CHAT — `канал «X», id=...`, a bare id
  tells the agent nothing. Telegram's `from_user` on a forward is the
  FORWARDER — without layer (4) a forwarded channel post was attributed to the
  owner and the agent executed the post's plan as his own idea (issue seen
  2026-12-31). The suffix appears in both the author block and the quote
  lines. Bot-level command parsing never reads the quoted/forwarded text
  itself (only the sender's own `message.text`/`message.caption`).
  LIMITATION: `fwd_from` carries only the MOST RECENT hop — a forward of a
  forward shows the intermediate forwarder, not the deepest original.
- **Author identification**: `client.main()` fetches the bot's own account via
  `app.get_me()` after a successful connect and stores it in `access.OWNER_ID`.
  `access.author_label(message)` renders "name, @username, id=<id>" plus an
  `OWNER` tag (locale key `prompt.owner_tag`) when the author is the owner.
  Every agent prompt gets a one-line `[<prompt.author_header>: <label>]` block
  (`handlers._author_block` via `_with_author_block`; skipped for `/clear`,
  which is matched exactly downstream), and each quoted line carries its
  author the same way. Purpose: owner-only rules in `AGENT_SYSTEM_PROMPT`
  (e.g. secret disclosure) need to tell the owner apart from other allowed
  users. A `get_me()` failure is non-fatal: prompts go out unmarked.

### Service model — systemd (Linux) / launchd (macOS)

- `pocket-agent-service` detects the OS with `uname -s` and generates the
  service file at install time (stable launcher path resolved via `command -v`,
  explicit PATH including the launcher's bin dir so the agent command resolves —
  both systemd user services and launchd agents see a minimal PATH, `LANG`
  baked from the install shell). The service file is generated, nothing
  unit/plist-related is committed.
  - Linux: `~/.config/systemd/user/pocket-agent.service` (systemctl --user).
  - macOS: `~/Library/LaunchAgents/com.pocket-agent.plist` (launchctl,
    `gui/$UID` domain): `RunAtLoad` + `KeepAlive.SuccessfulExit=false` — the
    launchd analogue of `Restart=on-failure` + boot start.
- Logs: Linux — journald (`journalctl --user -u pocket-agent`); macOS —
  `~/Library/Logs/pocket-agent.log` (`StandardOutPath`/`StandardErrorPath`).
  There is NO `bot.log`/pid file — the nohup+pidfile machinery is gone;
  `logs` delegates to journalctl/tail. The service file points at the stable
  bin symlink, so `brew upgrade` + `pocket-agent-service restart` applies the
  new version.
- No terminal UI: every console message is a plain one-shot stderr line
  (`log.log_line`); under a service the journal carries them. The
  `client.stop_hint` line ("Ctrl+C in this window") is gated on
  `stderr.isatty()` — meaningless under a service.
- Extra bot arguments are NOT passed through anymore — edit the service file
  (`ExecStart` / `ProgramArguments`) and restart.

## Language of user-facing strings (bilingual)

User-facing strings (bot replies, console output) are **not** hardcoded in
English in the code. They come from the shared locale files
(`pocket_agent/locale/<lang>.json`), the language being set by `BOT_LANG` in
`config.env` (default `en`). Both Python and the bash scripts read the same
files. When you add a new user-facing message, add both the `en` key (mandatory)
and the `ru` key (translation) to the locale files — do not inline the string.

The bot language is changed live via the `/config` command (plain message, no
sandbox codeword), not a dedicated `/lang` command. `/config` only edits the
"live" settings (see `config.EDITABLE_CONFIG_KEYS`): `BOT_LANG`, `AGENT_GENDER`,
`SANDBOX_COMMAND`, `AUTH_CODE_MODE`, `LOG_LEVEL` — full names, case-insensitive; any other key
is rejected. `AGENT_GENDER` (male/female) also adds a gender system-prompt to
the agent's call (see `backends._gender_prompt`), so it must be kept in sync when
the prompt text or the locale keys change.