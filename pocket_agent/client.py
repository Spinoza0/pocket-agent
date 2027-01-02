"""Telegram client creation, the main() entry point, and retrying connections."""

import asyncio
import logging
import os
import signal
import sys
from types import MethodType

import pyrogram
from pyrogram import Client, filters
from pyrogram import raw
from pyrogram.errors import AuthKeyUnregistered, SessionPasswordNeeded
from pyrogram.types import PhoneNumberAuthenticationSettings

from . import access, config, i18n, log, notify
from .log import log_line, parse_log_level, parse_no_proxy, setup_journal_logging
from .attach import _fmt_bytes, sweep_old_attachments
from .errors import _friendly
from .process import _active_tasks, acquire_single_instance
from .handlers import on_all_message, on_notify_message


def _restore_terminal() -> None:
    """Put stdin back into the canonical (line-buffered, echoed) mode.

    A previous run killed while it owned the terminal (raw mode) can leave it
    that way, which makes input() echo control chars (e.g. "y^M") and the
    prompt look shifted. Reset only if stdin is a real tty, and never raise.
    """
    if not sys.stdin.isatty():
        return
    try:
        import termios

        attrs = termios.tcgetattr(sys.stdin.fileno())
        attrs[3] |= termios.ICANON | termios.ECHO
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, attrs)
    except Exception:
        pass


# Bot events (start/stop, commands, agent launch, errors) — to the log file.
logger = logging.getLogger("pocket_agent")


async def _attach_sweep_loop(stop: asyncio.Event) -> None:
    """Background: periodically delete attachments older than ATTACH_MAX_AGE_HOURS.

    Runs once at startup, then every ATTACH_MAX_AGE_HOURS/2 hours (tied to the
    threshold). Scans every project under PROJECTS_ROOT and SANDBOX_ROOT (all
    users), deleting files by age (mtime) per ATTACH_CLEANUP_MODE. Silent except
    for the log. Disabled when ATTACH_MAX_AGE_HOURS <= 0. The file I/O runs in a
    thread (to_thread) so the event loop is never blocked.
    """
    max_age = config.ATTACH_MAX_AGE_HOURS
    if max_age <= 0:
        return
    interval = max(1.0, max_age / 2) * 3600  # seconds; never below 1 h
    mode = config.ATTACH_CLEANUP_MODE
    roots = [config.PROJECTS_ROOT, config.SANDBOX_ROOT]
    while True:
        try:
            count, size = await asyncio.to_thread(
                sweep_old_attachments, roots, max_age, mode)
            if count:
                logger.info("Attachment sweep: deleted %s file(s), freed %s",
                            count, _fmt_bytes(size))
        except Exception as e:  # never let a sweep error kill the bot
            logger.warning("Attachment sweep failed: %s", e)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            break  # stop signalled — exit
        except asyncio.TimeoutError:
            continue  # interval elapsed — sweep again


def _immediate_sigint_exit():
    """Temporarily turn Ctrl+C into an instant exit while a login code is read.

    Pyrogram's authorize() reads the code with ainput(), which runs input() in a
    worker thread. A KeyboardInterrupt lands in the main loop but the worker stuck
    on input() keeps asyncio.run() from finishing, so the first Ctrl+C appears to
    do nothing and several presses are needed. Replacing the SIGINT handler with
    a hard _exit() for the duration makes one Ctrl+C quit immediately.
    """
    class _Ctx:
        def __enter__(self):
            self._prev = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, lambda *_: os._exit(130))
            return self

        def __exit__(self, *exc):
            signal.signal(signal.SIGINT, self._prev)
            return False

    return _Ctx()


async def _sms_first_send_phone_number_code(self, phone_number, *args, **kwargs):
    """Request a deliverable login code channel based on config.AUTH_CODE_MODE.

    Kurigram's default send_phone_number_code uses an empty CodeSettings, so
    Telegram routes the login code to a Telegram app wherever the phone number
    already has an active session (SentCodeTypeApp). A userbot never receives
    that app code — only a "login attempt" notice shows up. AUTH_CODE_MODE=auto
    (default) leaves it as-is; sms forces an SMS and call allows a call that
    dictates the code, so one of them is actually deliverable. A caller-supplied
    settings object is left untouched.
    """
    mode = config.AUTH_CODE_MODE
    if mode != "auto" and "settings" not in kwargs:
        kwargs["settings"] = PhoneNumberAuthenticationSettings(
            is_current_phone_number=False,
            allow_flash_call=False,
            allow_missed_call=(mode == "call"),
        )
    kwargs.pop("current_number", None)
    return await Client.send_phone_number_code(self, phone_number, *args, **kwargs)


def _build_client(use_proxy: bool = True) -> Client:
    """Build a Pyrogram Client (Kurigram, dev branch) with native Telegram-proxy support.

    Kurigram (dev) supports MTProxy and Telegram Web proxy out of the box: we pass
    the configured proxy as a string "tg://proxy?server=...&port=...&secret=..."
    (MTProxy) or "tg://webproxy?server=...&secret=..." (Web proxy). Kurigram picks
    the proxy type and transport from the scheme, does the FakeTLS handshake and,
    for MTProxy, recognizes the secret (ee → FakeTLS with an SNI-domain, dd/plain →
    random padding). No external proxy-bridge is needed.

    use_proxy=False (the --no-proxy flag) forces a direct connection, ignoring the
    configured proxy — a diagnostic/fallback switch.

    If PROXY is unset (empty string) — we pass None: the bot connects to Telegram
    directly, without a proxy (the proxy is no longer mandatory). An empty string
    is NOT a valid proxy and would make kurigram raise "not a recognized proxy
    URL", so it must be mapped to None here.

    Returns the configured Client.
    """
    client = Client(
        name=config.SESSION_NAME,
        # Keep the .session in ~/.pocket-agent (not cwd), so it survives a
        # brew upgrade / a different launch directory.
        workdir=str(config.DATA_DIR),
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        phone_number=config.PHONE,
        # The 2FA cloud password is not in config.env — the user enters it at login.
        hide_password=True,
        # An empty PROXY means "no proxy": map it to None so kurigram connects
        # directly instead of rejecting the empty string as a malformed proxy.
        proxy=(config.PROXY or None) if use_proxy else None,
        # workers=1 — messages are processed SEQUENTIALLY. Otherwise Pyrogram
        # spawns several agent processes in parallel; on a network failure that
        # multiplies hung processes and yields a mess of answers instead of a clear
        # timeout.
        workers=1,
    )
    # A userbot never receives a Telegram-app login code, so let
    # send_phone_number_code pick a deliverable channel per AUTH_CODE_MODE.
    client.send_phone_number_code = MethodType(
        _sms_first_send_phone_number_code, client
    )
    return client


def _build_notify_client(use_proxy: bool) -> Client:
    """The notification bot client: token-only sign-in.

    A bot account needs no phone number; the app-level API_ID/API_HASH are
    reused from the userbot config — kurigram requires them for a fresh
    session handshake even for bots. Same proxy and single-worker discipline
    as the userbot client. DUAL PURPOSE: it writes the run-result
    notifications to the requesters' DMs (notify.py) AND receives messages
    typed into its private chat — that chat is a second input channel for
    the agent (on_notify_message in handlers.py; owner spec, 2027-01-02).
    """
    return Client(
        name="pocket-agent-notify",
        workdir=str(config.DATA_DIR),
        bot_token=config.NOTIFY_BOT_TOKEN,
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        proxy=(config.PROXY or None) if use_proxy else None,
        workers=1,
    )


async def _with_timeout(coro, timeout):
    """Run a coroutine but give up after `timeout` seconds.

    asyncio.wait_for would hang here: Pyrogram's connect()/start() to an
    unreachable Telegram DC does not respond to task cancellation, so wait_for
    waits forever for the cancel to finish. asyncio.wait returns on timeout and
    we abandon (cancel, do not await) the stuck coroutine, so the caller gets a
    TimeoutError instead of a freeze.
    """
    task = asyncio.ensure_future(coro)
    done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        task.cancel()  # abandon; do not wait for the cancel to take effect
        raise asyncio.TimeoutError
    return task.result()  # re-raises any exception from the coroutine


async def _ensure_authorized(app):
    """Make sure the Telegram session is valid before starting.

    A dead session (AUTH_KEY_UNREGISTERED — Telegram rejected the stored key) is
    not a network problem: retrying won't help. Here we detect it, clear the
    stale record and let Pyrogram re-authorize interactively (the login code is
    read from stdin in _start_with_retry).

    On a network failure we do NOT block here — the caller reports it and stops,
    not hangs. We only act when the session itself is invalid.
    """
    auth_needed = False
    has_user_id = False
    try:
        await _with_timeout(app.connect(), config.CONNECT_TIMEOUT)
        has_user_id = bool(await app.storage.user_id())
        if has_user_id:
            # A stored user id means Pyrogram thinks it's authorized; a real
            # auth-probe (GetState) reveals whether Telegram actually accepts the
            # key. Raises AuthKeyUnregistered if the session was revoked.
            await app.invoke(raw.functions.updates.GetState())
    except AuthKeyUnregistered:
        # The stored key is no longer registered on Telegram. Drop it here while
        # the storage is still open — `disconnect()` below closes the sqlite DB,
        # and writing to it after that raises sqlite3.ProgrammingError, which
        # would crash the bot instead of re-authorizing.
        await app.storage.user_id(None)
        await app.storage.auth_key(None)
        await app.storage.is_bot(None)
        await app.storage.save()
        auth_needed = True
    except (asyncio.TimeoutError, ConnectionError, OSError) as e:
        # Network unreachable (e.g. a hung proxy, or Telegram's own DC down).
        # We can't even reach Telegram, so there is no session to authorize — and
        # retrying won't help. Report the cause and let main() stop, not hang.
        if app.is_connected and app.session is not None:
            await app.disconnect()
        raise

    # Close the probe so a stale session can be discarded cleanly. We do NOT call
    # `authorize()` here: after `disconnect()` the client is connected but not
    # "started", so `authorize()`'s internal `invoke()` would fail with
    # `ConnectionError: Client has not been started yet` (which main() used to
    # misreport as a network failure). Authorization is left to `start()` in
    # `_start_with_retry`, which brings the client up correctly from a clean
    # session.
    if app.is_connected and app.session is not None:
        await app.disconnect()

    if auth_needed or not has_user_id:
        # The stored session is revoked (auth_needed) or never fully authorized
        # (no user_id — e.g. a key without an identity, which a partial/old
        # session can leave behind). Delete the whole `.session` file, not just
        # the key inside it, so the next start() begins from a genuinely empty
        # session and re-authorizes cleanly instead of tripping over a
        # half-initialized storage.
        session_file = config.DATA_DIR / (config.SESSION_NAME + ".session")
        try:
            session_file.unlink(missing_ok=True)
            logger.info("Removed stale Telegram session: %s", session_file)
        except OSError as e:
            logger.warning("Could not remove stale session %s: %s", session_file, e)

    return auth_needed or not has_user_id


async def _start_with_retry(app, *, needs_auth: bool = False):
    """Connect to Telegram and stop on a network failure.

    _ensure_authorized has already confirmed the network is reachable and the
    session is valid, so app.start() should succeed. If it stalls or fails, the
    Telegram server is gone — retrying won't help, so we report the cause and
    stop (the caller exits), not retry for many minutes.

    Pyrogram's FakeTLS/proxy handshake can stall silently (no exception) when
    the proxy hangs mid-handshake, so app.start() never returns. We cap it with
    CONNECT_TIMEOUT and, on timeout, raise so the caller shows a clear error.

    When `needs_auth` is True the session was just discarded and `start()` runs
    `authorize()`, which waits for the user to type a login code from stdin. That
    must NOT be cut off by CONNECT_TIMEOUT, so the timeout is skipped in that
    case — `_ensure_authorized` already proved the network is reachable.

    Ctrl+C propagates: KeyboardInterrupt/CancelledError are BaseException and we
    don't catch them, so the app closes as usual.
    """
    try:
        if needs_auth:
            # Authorization prompts for the login code interactively; no timeout
            # on it. One Ctrl+C must quit the bot instantly, not stall on the
            # input() worker thread (see _immediate_sigint_exit) — otherwise it
            # takes several presses.
            with _immediate_sigint_exit():
                await app.start()
        else:
            await _with_timeout(app.start(), config.CONNECT_TIMEOUT)
        logger.info("Connected to Telegram")
    except KeyboardInterrupt:
        raise
    except (AuthKeyUnregistered, SessionPasswordNeeded) as e:
        # Login/session is no longer valid (401). Retrying won't fix it; the
        # main() handler shows the re-authenticate message. Exiting cleanly.
        logger.error("Telegram authorization failed: %s", _friendly(str(e)))
        raise
    except (asyncio.TimeoutError, ConnectionError, TimeoutError, OSError) as e:
        # Telegram unreachable (hung proxy, or direct DC down). We already know
        # the network was up a moment ago, so it just died — retrying won't help.
        logger.error("Could not connect to Telegram: %s", _friendly(str(e)))
        log_line(i18n.t("client.connect_fail", friendly=_friendly(str(e))))
        raise


async def _shutdown(app):
    """Cancel background tasks and stop Pyrogram so the bot exits cleanly."""
    # 1. Cancel all background tasks (agent calls) without waiting for them
    #    forever — they kill their processes and clean up files in finally.
    tasks = list(_active_tasks)
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    # 2. Stop Pyrogram (turns off its internal workers/retries).
    #    block=False — don't wait for workers hung on retries to finish,
    #    otherwise Ctrl+C "doesn't interrupt" the bot.
    try:
        await app.stop(block=False)
    except Exception:
        pass


async def main():
    # Fail fast if no locale file at all is available (neither the configured
    # language nor English): we can't produce readable strings, so stop instead
    # of silently emitting bare i18n keys.
    i18n.ensure_available()
    config.validate()
    # A previous run (a killed curses/rich process) can leave the terminal in
    # raw mode, so an interactive input() echoes "y^M" instead of a line. Reset
    # the terminal to canonical mode before we ever prompt the user.
    _restore_terminal()
    # Second-instance guard: if the bot is already running — exit without
    # starting. Exit code 1, not 0: under a service (Restart=on-failure or a
    # manual restart) a lock-blocked exit must look like a failure, otherwise
    # systemd considers the service stopped normally and never retries.
    if not acquire_single_instance():
        sys.exit(1)

    # Logging: every log record — bot events and Pyrogram connection errors/
    # retries — goes to stderr, which under a service the system journal
    # carries. There are no log files. Verbosity: config.LOG_LEVEL (default
    # WARNING), overridable for one run by the --log[=level] flag.
    _level = parse_log_level(sys.argv)
    if _level is None:
        _level = log.level_by_name(config.LOG_LEVEL) or log._DEFAULT_LEVEL
    setup_journal_logging(_level)

    use_proxy = not parse_no_proxy(sys.argv)
    if not use_proxy and config.PROXY:
        logger.warning("--no-proxy: ignoring configured proxy, connecting directly")
        log_line(i18n.t("client.no_proxy"))

    app = None
    try:
        app = _build_client(use_proxy)
    except ValueError as e:
        # A malformed proxy string (bad secret length/format) makes Client()
        # raise before any connection attempt. Report it clearly, don't crash
        # with a traceback and an empty log.
        friendly = _friendly(str(e))
        logger.error("Invalid Telegram proxy: %s", friendly)
        log_line(i18n.t("client.connect_proxy_bad", friendly=friendly))
        return

    # Important: use filters.all, not filters.INCOMING.
    #  - In Saved Messages our own messages come as incoming, but IN A GROUP your
    #    messages (you = the bot account) come as outgoing. So filters.incoming
    #    doesn't catch them in groups → filters.all is needed.
    #  - To avoid the bot feeding back on its own answers, on_all_message ignores
    #    messages whose id is in the bot-sent register (its own replies/attachments),
    #    while still processing the owner's genuine replies.
    # workers=1 — we process messages SEQUENTIALLY. Otherwise Pyrogram runs
    # several agent processes in parallel; on a network failure that multiplies
    # hung processes and yields a mess of answers instead of a clear timeout.
    app.on_message(filters.all & ~filters.service)(on_all_message)

    # run.sh already showed the config.env path (==> config.env). Here we print the
    # projects root and the sandbox directory in a row, so it's clear what's where.
    log_line(i18n.t("client.root", path=config.PROJECTS_ROOT))
    log_line(i18n.t("client.sandbox_dir", cmd=config.SANDBOX_COMMAND, path=config.SANDBOX_ROOT))
    mt_state = i18n.t("client.proxy_set") if config.PROXY else i18n.t("client.proxy_unset")
    log_line(i18n.t("client.proxy", state=mt_state))
    log_line(i18n.t("client.agent_cmd", cmd=f"{config.AGENT_COMMAND} {config.COMMAND_ARGS}".strip()))

    # Re-authorize a dead session (a dead key is not fixable by retrying): the
    # login code is prompted interactively if needed. Ctrl+C here (while
    # connecting or waiting for the code) exits cleanly, not with a traceback.
    try:
        needs_auth = await _ensure_authorized(app)
    except KeyboardInterrupt:
        return
    except (AuthKeyUnregistered, SessionPasswordNeeded, EOFError) as e:
        # Re-authorization did not succeed (e.g. the user aborted or the code was
        # wrong), or the login code could not be read (EOFError — stdin closed,
        # e.g. a non-interactive launch). Show the reason and exit, not silently.
        msg = i18n.t("client.connect_auth", friendly=_friendly(str(e)))
        logger.error("Telegram authorization failed: %s", _friendly(str(e)))
        log_line(msg)
        return
    except (TimeoutError, OSError, ConnectionError):
        # Telegram's server is unreachable (hung proxy, or the DC down with
        # --no-proxy). We couldn't even connect, so there is no session to
        # authorize; retrying won't help. Show a clear message and stop.
        msg = i18n.t("client.connect_no_server", secs=round(config.CONNECT_TIMEOUT))
        logger.error("Telegram server unreachable after %ss", round(config.CONNECT_TIMEOUT))
        log_line(msg)
        return

    # start() — connect to Telegram (incl. login). On a failure we don't crash
    # with a traceback, but log a short message and exit cleanly.
    try:
        await _start_with_retry(app, needs_auth=needs_auth)
    except (TimeoutError, OSError, ConnectionError):
        # All attempts were exhausted (e.g. a dead proxy, or direct connection
        # unavailable with --no-proxy). The reason was already printed by
        # _start_with_retry; exit cleanly, not with a traceback.
        return
    except Exception as e:
        # Any other Telegram-side failure (e.g. a dead session). The right
        # guide depends on the cause: auth -> re-authenticate, else a generic
        # unexpected-stop message. Either way the reason is shown, not silent.
        if isinstance(e, (AuthKeyUnregistered, SessionPasswordNeeded)):
            msg = i18n.t("client.connect_auth", friendly=_friendly(str(e)))
        else:
            msg = i18n.t("client.connect_unexpected", friendly=_friendly(str(e)))
        logger.error("Bot stopped: unexpected Telegram error: %s", _friendly(str(e)))
        log_line(msg)
        return

    # Identify the owner account (the one the bot runs under). Prompt headers
    # and quote lines mark the owner's messages (access.author_label), so the
    # agent can apply owner-only rules (e.g. secret disclosure). Not fatal:
    # on failure the bot keeps working as before, just without the OWNER tag.
    try:
        me = await app.get_me()
        access.OWNER_ID = me.id
        logger.info("Owner account identified: id=%s", me.id)
    except Exception as e:
        logger.warning("Could not identify the owner account: %s", _friendly(str(e)))

    logger.info("Bot running and working (in %s)", config.SANDBOX_ROOT)
    log_line(i18n.t("client.running"))
    # The hint says "Ctrl+C in this window" — meaningless under a service,
    # where stderr is a pipe to the service log (stop = `pocket-agent-service stop`).
    if sys.stderr.isatty():
        log_line(i18n.t("client.stop_hint"))

    # The notification bot: a SECOND client that starts ONLY when
    # NOTIFY_BOT_TOKEN is set (no token — no client, no notifications). A failed
    # start is non-fatal: the main bot keeps working exactly as before.
    notify_app = None
    if config.NOTIFY_BOT_TOKEN:
        try:
            notify_app = _build_notify_client(use_proxy)
            # The notify bot's private chat is a second input channel: the
            # messages typed there run the agent (on_notify_message gates by
            # user, answers in the same chat and suppresses the 🔔 duplicate).
            notify_app.on_message(filters.all & ~filters.service)(on_notify_message)
            await _start_with_retry(notify_app)
            notify.set_client(notify_app)
            log_line(i18n.t("client.notify_started"))
        except Exception as e:
            notify_app = None
            logger.warning("Notify bot failed to start: %s", _friendly(str(e)))
            log_line(i18n.t("client.notify_start_failed", friendly=_friendly(str(e))))
    else:
        log_line(i18n.t("client.notify_disabled"))

    # Background attachment cleanup (no-op when ATTACH_MAX_AGE_HOURS <= 0).
    stop = asyncio.Event()
    sweep_task = asyncio.create_task(_attach_sweep_loop(stop))

    # idle() — keep the process alive until SIGINT/SIGTERM.
    try:
        await pyrogram.idle()
    finally:
        sweep_task.cancel()
        # Clean shutdown: cancel the background tasks (they may be stuck on
        # the agent) and silence Pyrogram. Otherwise asyncio.run can't finish the
        # event loop while those tasks are alive, and Ctrl+C "doesn't work".
        logger.info("Bot stopped")
        await _shutdown(app)
        if notify_app is not None:
            try:
                await notify_app.stop()
            except Exception:
                logger.warning("Notify bot shutdown error", exc_info=True)