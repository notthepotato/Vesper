"""Run the VESPER server:  .venv/bin/python -m vesper"""

import logging

import uvicorn

from .config import Settings
from .router import Router
from .server import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every URL it opens, and some of ours are secret (the ntfy topic is a password in all but name)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    router = Router(settings)
    app = create_app(settings, router)
    logging.getLogger("vesper").info(
        "%s listening on %s:%d (brain=%s, claude=%s, local=%s)",
        settings.name, settings.host, settings.port, settings.brain, settings.model, settings.local_model or "-",
    )
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning",
                timeout_graceful_shutdown=5)     # long enough for the PC's open question to end by itself


if __name__ == "__main__":
    main()
