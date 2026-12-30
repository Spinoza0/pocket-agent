"""Error-text cleanup and agent-run result classification.

The bot has no terminal UI: every console message is an ordinary line on
stderr (under a service, systemd/launchd carry it to the journal). This module
only converts raw Pyrogram error messages into user-friendly text and
classifies agent-run results (launch error / model unavailable).
"""

from . import i18n


def _friendly(record: str) -> str:
    """Turn a raw Pyrogram message into a user-friendly error.

    Pyrogram writes like: 'Retrying "updates.GetState" due to: Request timed out'
    or 'Connection failed: gaierror [...]'. We show the essence, not the internals.
    """
    r = record.lower()
    if "timed out" in r or "timeout" in r:
        return i18n.t("err.timeout")
    if "gaierror" in r or "nodename" in r or "no host" in r:
        return i18n.t("err.no_network")
    if "connection" in r or "connect" in r:
        return i18n.t("err.no_connection")
    if "internal server" in r or "interdc" in r or "500" in r:
        return i18n.t("err.temp_telegram")
    # Unknown — show the whole message as plain text without quotes, no cut-off.
    return record.strip().strip('"')


# A agent launch error (model/wrapper went down): nonzero exit code or an
# error-like text. Used to surface the reason in the log (not silently).
_RUN_ERR_MARKERS = ("API Error", "Cannot connect", "502", "503")


def _is_run_error(result) -> bool:
    return result.exit_code != 0 or result.text.lstrip().startswith(_RUN_ERR_MARKERS)


# Markers that indicate the MODEL/provider itself is unavailable (not a launch
# crash, a too-long prompt, etc.). Based on these the bot decides to switch the
# model to COMMAND_ARGS_ALTERNATIVE (issue #5). These are wrapper answers like
# "API Error: 502 Cannot connect ..." or "model not found"/"rate limit".
_MODEL_UNAVAILABLE_MARKERS = (
    "API Error", "Cannot connect", "502", "503",
    "model not found", "model unavailable", "rate limit", "upstream",
)


def _is_model_unavailable(result) -> bool:
    """True if the answer indicates the model is unavailable (switch it)."""
    text = result.text.lstrip()
    return any(m in text for m in _MODEL_UNAVAILABLE_MARKERS)