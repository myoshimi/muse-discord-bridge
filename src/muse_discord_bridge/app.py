"""Assembles the bridge from its parts and runs it until it is told to stop.

Filled in by the bridge issue (#10); until then it only reports that.
"""

from __future__ import annotations

import logging

from muse_discord_bridge.config import Settings

log = logging.getLogger(__name__)


async def run(settings: Settings) -> int:
    """Run the bridge. Returns the process exit status."""
    log.error("the bridge is not implemented yet", extra={"issue": 10})
    return 1
