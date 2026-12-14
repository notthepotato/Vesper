"""Run the VESPER server:  .venv/bin/python -m vesper"""

import logging

import uvicorn

from .brain import Brain
from .config import Settings
from .server import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    brain = Brain(settings)
    app = create_app(settings, brain)
    logging.getLogger("vesper").info(
        "%s listening on %s:%d (model=%s)", settings.name, settings.host, settings.port, settings.model
    )
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
