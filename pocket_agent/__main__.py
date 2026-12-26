"""Entry point: python -m pocket_agent (or python3 pocket_agent/__main__.py)."""

import asyncio

from .client import main

if __name__ == "__main__":
    asyncio.run(main())