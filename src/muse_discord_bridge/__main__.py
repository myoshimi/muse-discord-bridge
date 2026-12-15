"""Entry point: ``python -m muse_discord_bridge`` or ``muse-discord-bridge``."""

from __future__ import annotations

import asyncio
import logging
import sys

from dotenv import find_dotenv, load_dotenv

from muse_discord_bridge import __version__, app
from muse_discord_bridge.config import ConfigError, load_settings
from muse_discord_bridge.logging_setup import setup_logging

log = logging.getLogger("muse_discord_bridge")


def main() -> int:
    # A .env in the working directory (or above) is for development; values already in the
    # environment win. Searching from the working directory rather than from this file keeps
    # a .env next to an installed checkout from being read by the service (#28).
    load_dotenv(find_dotenv(usecwd=True), override=False)
    try:
        settings = load_settings()
    except ConfigError as exc:
        setup_logging("INFO")
        log.error("invalid configuration", extra={"problems": exc.problems})
        return 2
    setup_logging(settings.log_level, instance=settings.instance_name)
    log.info("starting", extra={"version": __version__})
    return asyncio.run(app.run(settings))


if __name__ == "__main__":
    sys.exit(main())
