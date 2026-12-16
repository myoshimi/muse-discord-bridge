"""Count correction observations in the bridge's JSON log without printing log data (#79).

Read one chronological stream on stdin, e.g. journalctl -o cat. A correction and its
outcome can have unrelated posts between them. Match by bridge, chat and reply, keeping
only the counts still awaiting an outcome. A cut log or INFO-only logging may leave
unmatched records, which are not evidence of an editing failure.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Iterable

_EVENTS = "muse_discord_bridge.muse.events"
_BRIDGE = "muse_discord_bridge.bridge"
_DETECTED = "a reply already final was corrected"
_COMPARED = "compared the first ready assistant row after message_done"
_OUTCOMES = {
    "edited the reply on discord": "completed",
    "discord refused editing the reply": "failed",
    "giving up editing the reply": "failed",
    "not applying a correction to a reply that is not posted": "ignored",
    "not applying a correction to another chat or a user message": "ignored",
    "not editing a corrected reply": "ignored",
    "the reply already shows the corrected text": "ignored",
}
_CHUNKS = ("chunks", "edited", "skipped", "posted", "deleted")


def summarize(lines: Iterable[str | bytes]) -> dict[str, int]:
    """Return only fixed keys and counts. Never copy text, IDs or instance names to output."""
    counts = dict.fromkeys(
        (
            "log_records",
            "unreadable",
            "replies_posted",
            "done_pairs",
            "done_differences",
            "fallback_pairs",
            "fallback_differences",
            "detected",
            "completed",
            "failed",
            "ignored",
            "unmatched_outcomes",
            *_CHUNKS,
        ),
        0,
    )
    pending: Counter[tuple[str, str, str]] = Counter()
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            counts["unreadable"] += 1
            continue
        if not isinstance(row, dict) or not isinstance(row.get("msg"), str):
            counts["unreadable"] += 1
            continue
        logger, msg = row.get("logger"), row["msg"]
        if logger not in (_BRIDGE, _EVENTS):
            continue
        counts["log_records"] += 1
        if logger == _EVENTS and msg == _COMPARED:
            source = row.get("text_source")
            if source not in ("done", "stream", "draft") or not isinstance(
                row.get("different"), bool
            ):
                counts["unreadable"] += 1
                continue
            prefix = "done" if source == "done" else "fallback"
            counts[f"{prefix}_pairs"] += 1
            counts[f"{prefix}_differences"] += int(row["different"])
            continue
        if logger == _BRIDGE and msg == "relayed to discord":
            mid = row.get("muse_message_id")
            if isinstance(mid, str) and not mid.startswith("user:"):
                counts["replies_posted"] += 1
            continue
        detected = logger == _EVENTS and msg == _DETECTED
        if not detected and not (logger == _BRIDGE and msg in _OUTCOMES):
            continue
        key = (row.get("instance", ""), row.get("session_id"), row.get("muse_message_id"))
        if not all(isinstance(part, str) for part in key) or not key[1] or not key[2]:
            counts["unreadable"] += 1
            continue
        if detected:
            pending[key] += 1
            counts["detected"] += 1
            continue
        if not pending[key]:
            counts["unmatched_outcomes"] += 1
            continue
        pending[key] -= 1
        if not pending[key]:
            del pending[key]
        outcome = _OUTCOMES[msg]
        counts[outcome] += 1
        if outcome == "completed":
            if not all(type(row.get(k)) is int and row[k] >= 0 for k in _CHUNKS):
                counts["unreadable"] += 1
                continue
            for field in _CHUNKS:
                counts[field] += row[field]
    counts["unmatched_detections"] = pending.total()
    return counts


if __name__ == "__main__":
    print(json.dumps(summarize(sys.stdin.buffer), sort_keys=True))
