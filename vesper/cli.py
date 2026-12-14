"""Talk to Vesper from the Pi's terminal, without the server or the phone. Good for testing.

    .venv/bin/python -m vesper.cli "what's the weather"
    .venv/bin/python -m vesper.cli            # chat mode, Ctrl+C to quit
"""

import asyncio
import logging
import sys

from .router import Router
from .config import Settings


async def run() -> None:
    logging.basicConfig(level=logging.WARNING)
    brain = Router(Settings.from_env())

    async def one(text: str) -> None:
        r = await brain.ask(text)
        cost = f", ${r.cost_usd:.4f}" if r.cost_usd is not None else ""
        why = f" ({r.routed})" if r.routed else ""
        print(f"{brain.s.name}: {r.reply}")
        print(f"   [{r.brain}{why}, {r.seconds:.1f}s{cost}{', error: ' + r.error if r.error else ''}]")

    if len(sys.argv) > 1:
        await one(" ".join(sys.argv[1:]))
        return
    print(f"Chatting with {brain.s.name}. Ctrl+C to quit.")
    while True:
        try:
            text = input("you: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if text:
            await one(text)


if __name__ == "__main__":
    asyncio.run(run())
