"""JSON-lines logging to standard output (journald picks it up under systemd).

Pass structured fields with ``extra``::

    log.info("sent to muse", extra={"thread_id": 1, "session_id": "…", "attempt": 2})

Every attribute that is not part of a plain :class:`logging.LogRecord`
becomes a field of the JSON record. Message bodies and credentials must not
be logged at INFO or above; log lengths instead.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, TextIO

# Attributes every LogRecord has; anything else came in through ``extra``.
_RESERVED = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "taskName",
}


class JsonFormatter(logging.Formatter):
    """``instance``, when given, goes into every record as the field ``instance``."""

    def __init__(self, instance: str | None = None) -> None:
        super().__init__()
        self._instance = instance

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if self._instance is not None:
            entry["instance"] = self._instance
        for key, value in vars(record).items():
            if key not in _RESERVED and key not in entry:
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_logging(
    level: str = "INFO", stream: TextIO | None = None, *, instance: str | None = None
) -> None:
    """Send every logger's records to ``stream`` (stdout by default) as JSON lines.

    ``instance`` (``BRIDGE_INSTANCE_NAME``) labels every line, so that the lines of bridges
    running side by side can be told apart (#54).
    """
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(instance))
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    # discord.py's own DEBUG output includes gateway payloads; keep it at INFO at most.
    logging.getLogger("discord").setLevel(max(logging.getLevelName(level), logging.INFO))
