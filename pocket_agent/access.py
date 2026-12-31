"""Access control: who may write to the bot and in which chats."""

from typing import Optional

from pyrogram.types import Message

from . import config, i18n


# The bot's own account id, set after a successful connect in client.main()
# (app.get_me()). In a userbot this is the owner's account. Prompt headers and
# quote lines use it to mark WHO wrote a message, so the agent can apply
# owner-only rules (e.g. secret disclosure) and tell the owner apart from
# other allowed users. None — identification failed; prompts stay unmarked.
OWNER_ID: Optional[int] = None


def is_owner(user_id: int) -> bool:
    """Whether the message author is the owner (the account the bot runs under)."""
    return OWNER_ID is not None and user_id == OWNER_ID


def author_label(message: Message) -> str:
    """Human-readable author label for agent prompts: name, @username, id,
    OWNER tag when the author is the owner.

    The agent needs to know WHO wrote a message (the current one or a quoted
    one) — names can collide, the id cannot. The OWNER tag lets owner-only
    rules (e.g. secret disclosure) be applied reliably.
    """
    fu = getattr(message, "from_user", None)
    if fu is not None:
        name = " ".join(x for x in (getattr(fu, "first_name", None),
                                    getattr(fu, "last_name", None)) if x)
        username = getattr(fu, "username", None)
        uid = fu.id
    else:
        name = ""
        username = None
        uid = message.chat.id
    parts = [p for p in (name, f"@{username}" if username else "") if p]
    # The id always goes in — names and @usernames can collide; the id cannot.
    label = ", ".join(parts + [f"id={uid}"])
    if is_owner(uid):
        label += i18n.t("prompt.owner_tag")
    return label


def _is_allowed_user(user_id: int) -> bool:
    return user_id in config.ALLOWED_USERS


def _forward_author_allowed(message) -> bool:
    """Whether a forwarded message's ORIGINAL author is verifiably allowed.

    A forwarded command was typed by someone else; only a visible original user
    (MessageOriginUser.sender_user) can be checked against ALLOWED_USERS.
    Channel posts and hidden-name forwards stay unverified → treated as NOT
    allowed, so their commands do not execute (owner rule, 2026-12-31).
    """
    origin = getattr(message, "forward_origin", None)
    sender = getattr(origin, "sender_user", None) if origin is not None else None
    return sender is not None and _is_allowed_user(sender.id)


def _is_allowed_chat(user_id: int, chat_id: int) -> bool:
    """Whether the chat is allowed for regular messages.

    - If ALLOWED_CHAT_IDS is empty, only the chat where chat_id equals your
      own user_id is allowed (Saved Messages).
    - If ALLOWED_CHAT_IDS is set, the chat must be in that list.
    """
    if config.ALLOWED_CHAT_IDS:
        return chat_id in config.ALLOWED_CHAT_IDS
    # Empty list: allow only the chat matching the user_id
    # (in Saved Messages the chat_id equals your account id).
    return chat_id == user_id


def _allowed(user_id: int, chat_id: int) -> bool:
    """Whether to reply: sender allowed AND chat allowed.

    The bot runs under your account and must not reply everywhere you write.
    Regular messages require both an allowed user and an allowed chat
    (see _is_allowed_chat). For @helpbot the chat is NOT restricted — only
    the user (see on_sandbox).
    """
    return _is_allowed_user(user_id) and _is_allowed_chat(user_id, chat_id)


def _author(message: Message) -> int:
    """The message sender's user_id (more reliable than chat.id in groups)."""
    if message.from_user is not None:
        return message.from_user.id
    # sender not determined (e.g. channel) — fall back to chat.id
    return message.chat.id