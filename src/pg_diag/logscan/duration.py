"""Ordinary PostgreSQL duration records, excluding auto_explain plans."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re

from .model import LogRecord

_DURATION_RE = re.compile(
    r"^duration:\s*(?P<duration>\d+(?:\.\d+)?)\s*ms"
    r"(?:\s+(?P<stage>statement|(?:execute|parse|bind)\s+[^:]+):\s*(?P<query>.*))?\s*$",
    re.DOTALL,
)


@dataclass(frozen=True)
class Duration:
    milliseconds: float
    stage: str
    query: str | None


def parse_duration(record: LogRecord) -> Duration | None:
    if record.auto_explain_plan is not None:
        return None
    match = _DURATION_RE.fullmatch(record.message_full or record.message)
    if match is None:
        return None
    duration = float(match["duration"])
    if not math.isfinite(duration):
        return None
    return Duration(
        duration,
        (match["stage"] or "duration_only").split()[0],
        record.query or (match["query"] or "").strip() or None,
    )
