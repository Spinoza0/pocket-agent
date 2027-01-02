"""Project management.

For each telegram user_id the bot stores a state: the active working directory
(project_root) and, separately, the sandbox directory (sandbox_project_root).
The state is serialized to state.json so it survives a bot restart. The agent
session itself lives in the agent's own storage (see backends.py); here we only
keep, per chat AND context, the id of the agent session that chat continues
(chat_sessions) so two chats never share one conversation, and a chat's sandbox
(@helpbot) runs never mix with its regular conversation.
"""

from __future__ import annotations

import json
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from . import config

# The notify bot's DM is a second input channel for the same agent (owner
# spec, 2027-01-02). A Telegram private chat with the notify bot carries the
# SAME chat id as the user's Saved Messages (chat.id == user.id), so without
# a marker the two channels would share one session key and one conversation.
# The wrapper that receives a notify-DM message sets this flag for the whole
# dispatch; asyncio tasks copy the context on creation, so the flag survives
# into the background run task. Key suffix ":notify" keeps the channels apart.
_NOTIFY_CTX: ContextVar[bool] = ContextVar("notify_context", default=False)


def set_notify_context(value: bool) -> None:
    """Mark the current dispatch as (or back to) the notify-bot DM channel."""
    _NOTIFY_CTX.set(value)


def in_notify_context() -> bool:
    """Whether the current dispatch came through the notify bot's DM."""
    return _NOTIFY_CTX.get()


def session_key(chat_id: int, sandbox: bool = False) -> str:
    """Key of the agent session a message continues: per (chat, context).

    Sandbox (@helpbot) runs work in a different directory but must NOT resume
    the chat's regular conversation (and vice versa) — they get a separate key.
    A notify-bot DM gets ":notify" on top of the same rules (its chat id
    equals the user id, i.e. the Saved Messages key). Legacy keys without the
    suffix belong to the regular context.
    """
    base = str(chat_id)
    if _NOTIFY_CTX.get():
        base += ":notify"
    return f"{base}:sandbox" if sandbox else base


@dataclass
class UserState:
    user_id: int
    project_root: str = ""          # regular mode
    project_name: str = ""
    sandbox_project_root: str = ""    # sandbox (SANDBOX_ROOT)
    sandbox_project_name: str = ""
    last_cwd: str = ""
    # (chat_id, context) -> agent session id that this chat+context continues
    # (see session_key): per chat AND per sandbox/regular context, so neither
    # two chats nor two contexts share one conversation.
    chat_sessions: Dict[str, str] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)

    def get_active_root(self, sandbox: bool) -> str:
        return self.sandbox_project_root if sandbox else self.project_root

    def set_active(self, sandbox: bool, root: str, name: str) -> None:
        if sandbox:
            self.sandbox_project_root = root
            self.sandbox_project_name = name
        else:
            self.project_root = root
            self.project_name = name

    def active_name(self, sandbox: bool) -> str:
        return self.sandbox_project_name if sandbox else self.project_name

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "project_root": self.project_root,
            "project_name": self.project_name,
            "sandbox_project_root": self.sandbox_project_root,
            "sandbox_project_name": self.sandbox_project_name,
            "last_cwd": self.last_cwd,
            "chat_sessions": self.chat_sessions,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "UserState":
        return cls(
            user_id=int(d.get("user_id", 0)),
            project_root=d.get("project_root", ""),
            project_name=d.get("project_name", ""),
            sandbox_project_root=d.get("sandbox_project_root", ""),
            sandbox_project_name=d.get("sandbox_project_name", ""),
            last_cwd=d.get("last_cwd", ""),
            chat_sessions={str(k): str(v)
                           for k, v in (d.get("chat_sessions") or {}).items()},
            updated_at=float(d.get("updated_at", 0)),
        )


# A valid project name consists of letters/digits/hyphen/underscore/dot only.
# This guards against path traversal via a project name coming from a message.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def is_safe_project_name(name: str) -> bool:
    return bool(_SAFE_NAME.fullmatch(name)) and name not in (".", "..")


class SessionStore:
    def __init__(self, path: Path = config.STATE_FILE):
        self._path = path
        self._users: Dict[int, UserState] = {}
        self._load()

    # -- persistence ---------------------------------------------------------
    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            for uid, d in data.items():
                self._users[int(uid)] = UserState.from_dict(d)
        except (json.JSONDecodeError, OSError):
            # Corrupted file — start from a clean state rather than crash
            self._users = {}

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {str(uid): st.to_dict() for uid, st in self._users.items()}
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
        except OSError:
            # If saving fails, don't crash the bot over it
            pass

    # -- access --------------------------------------------------------------
    def get(self, user_id: int) -> Optional[UserState]:
        return self._users.get(user_id)

    def get_or_init(self, user_id: int) -> UserState:
        st = self._users.get(user_id)
        if st is None:
            st = UserState(user_id=user_id)
            self._users[user_id] = st
        return st

    def update(self, st: UserState) -> None:
        st.updated_at = time.time()
        self._users[st.user_id] = st
        self._save()

    def list_projects(self, user_id: int, root: Optional[Path] = None) -> list[Path]:
        """List available projects (subfolders of the root).

        root — the directory to scan for projects. By default PROJECTS_ROOT
        (regular mode). For @helpbot SANDBOX_ROOT is passed.
        """
        root = root if root is not None else config.PROJECTS_ROOT
        if not root.exists():
            return []
        return sorted(
            p
            for p in root.iterdir()
            if p.is_dir() and is_safe_project_name(p.name)
        )

    def all_chat_session_ids(self) -> set[str]:
        """Every session id stored across ALL users' chats — the bot's own
        sessions (the ids it resumes via --resume/--session). Used by
        /clear all to know which sessions are the bot's (vs TUI/foreign)."""
        return {sid for st in self._users.values()
                for sid in st.chat_sessions.values()}

    def all_chat_session_keys(self) -> set[str]:
        """Every chat key (chat_id / chat_id:context) across ALL users' state.
        Used by /clear all to bump the per-chat run generations (revival
        guard): a run in flight must not write a just-deleted session back."""
        return {k for st in self._users.values() for k in st.chat_sessions}

    def prune_chat_sessions(self, deleted_sids: set[str]) -> int:
        """Drop chat_sessions entries whose session was deleted elsewhere
        (/clear all). Returns how many entries were removed; saves once."""
        removed = 0
        for st in self._users.values():
            for chat_id in list(st.chat_sessions):
                if st.chat_sessions[chat_id] in deleted_sids:
                    del st.chat_sessions[chat_id]
                    removed += 1
        if removed:
            self._save()
        return removed


# Single shared state store instance (common to all handlers).
store = SessionStore()