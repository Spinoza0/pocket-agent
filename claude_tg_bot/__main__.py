"""Entry point: python -m claude_tg_bot.

Sunset release: this project moved to pocket-agent
(https://github.com/Spinoza0/pocket-agent). The bot no longer runs — the
entry point only tells the user how to install the new version. The message
language follows BOT_LANG from config.env (the same lookup the bot uses:
~/.claude-tg-bot/config.env first); the default is English. Stdlib only —
the stub must not need the venv or any dependency.
"""

import sys
from pathlib import Path

_EN_MESSAGE = """\
⚠️  claude-tg-bot is no longer maintained.

The project moved to pocket-agent — the same Telegram bot, now with OpenCode
support alongside Claude Code:

  brew install Spinoza0/tap/pocket-agent
  pocket-agent-setup    # setup
  pocket-agent          # launch

Repo: https://github.com/Spinoza0/pocket-agent
"""

_RU_MESSAGE = """\
⚠️  claude-tg-bot больше не поддерживается.

Проект переехал в pocket-agent — тот же Telegram-бот, но с поддержкой
OpenCode наряду с Claude Code:

  brew install Spinoza0/tap/pocket-agent
  pocket-agent-setup    # настройка
  pocket-agent          # запуск

Repo: https://github.com/Spinoza0/pocket-agent
"""


def _bot_lang() -> str:
    """BOT_LANG from the first existing config.env (the two places the bot
    looks in, in priority order); empty string when absent — the caller
    defaults to English. Stdlib only, no dotenv dependency."""
    root = Path(__file__).resolve().parent.parent
    for path in (Path.home() / ".claude-tg-bot" / "config.env",
                 root / "config.env"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        value = ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):]
            if line.startswith("BOT_LANG="):
                # Later keys win, as in dotenv; keep the last occurrence.
                value = line.split("=", 1)[1].strip().strip("\"'").lower()
        return value  # first existing file wins, even without the key
    return ""


if __name__ == "__main__":
    print(_RU_MESSAGE if _bot_lang() == "ru" else _EN_MESSAGE)
    sys.exit(0)
