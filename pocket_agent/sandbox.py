"""Sandbox detection: the SANDBOX_COMMAND trigger and message recognition.

The sandbox handling itself (on_sandbox) lives in handlers.py — it launches the
other handlers. Here we only keep pure predicates over the message.
"""

from . import config

# Trigger string for the sandbox. Taken from config.SANDBOX_COMMAND (default
# "@helpbot" — a mention of the bot). A message must start with it, followed by
# a separator (whitespace or punctuation, see config.SANDBOX_TRIGGER_SEPARATORS)
# and then a command/text (with or without an image).
SANDBOX_PREFIX = config.SANDBOX_COMMAND


def _is_sandbox_message(text: str) -> bool:
    """Whether a message starts with the SANDBOX_COMMAND trigger (word boundary).

    We require a separator after the trigger — any character listed in
    config.SANDBOX_TRIGGER_SEPARATORS (whitespace + punctuation by default) —
    so that similar strings (@helpbotxyz etc.) don't match, while natural
    addressing like "@helpbot, ..." does. An empty trigger is treated as "not
    for the sandbox" (in practice SANDBOX_COMMAND is never empty — default
    @helpbot, see config).
    """
    if not SANDBOX_PREFIX:
        return False
    t = text.lstrip()
    if not t.startswith(SANDBOX_PREFIX):
        return False
    tail = t[len(SANDBOX_PREFIX):]
    return tail == "" or tail[0] in config.SANDBOX_TRIGGER_SEPARATORS


def _strip_sandbox_prefix(text: str) -> str:
    """Strip the leading trigger and any separator characters after it.

    Returns the "tail" — the command/text handed to the sandbox. If the result is
    an empty string (and there's no image) the message is ignored.
    """
    t = text.lstrip()
    rest = t[len(SANDBOX_PREFIX):]
    return rest.lstrip(config.SANDBOX_TRIGGER_SEPARATORS)


def _is_forward(message) -> bool:
    """Whether the message is a forwarded copy (its forward header is set).

    A forward keeps the original text, so a forwarded '@helpbot ...' would
    otherwise reach the sandbox as if it were a fresh request. Kurigram fills
    forward_origin from the message's forward header; it stays None for
    messages that were not forwarded.
    """
    return getattr(message, "forward_origin", None) is not None