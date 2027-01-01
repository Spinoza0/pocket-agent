"""Entry point: python -m pocket_agent (or python3 pocket_agent/__main__.py)."""

import sys

if "--version" in sys.argv:
    # Print the version and exit — before importing the client (pyrogram and
    # friends are heavy, and a version check must not start the bot or touch
    # the startup lock; observed 2027-01-01: `pocket-agent --version` started
    # a full bot instance that raced the service instance for the lock).
    from .version import BOT_VERSION
    print(BOT_VERSION)
    sys.exit(0)

import asyncio

from .client import main

if __name__ == "__main__":
    asyncio.run(main())