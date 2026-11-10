from __future__ import annotations

import re
from typing import Any

from pg_diag.logscan.query_links import query_columns

from pg_diag.executors.python import PythonSourceContext, PythonSourceResult, table_result
from pg_diag.logscan.items_common import (
    coverage_note,
    empty_result_status,
    event_count_metadata,
    fmt_time,
    resolve_english_window,
)

EVENT_LIMIT = 200
_HEAD_RE = re.compile(r"^(checkpoint|restartpoint) (starting|complete)")
_REASON_RE = re.compile(r"(?:checkpoint|restartpoint) starting: (.+)$")
_BUFFERS_RE = re.compile(r"wrote (\d+) buffers")
_TIMING_RE = re.compile(r"write=(\d+(?:\.\d+)?) s, sync=(\d+(?:\.\d+)?) s, total=(\d+(?:\.\d+)?) s")


def collect(context: PythonSourceContext) -> PythonSourceResult:
    window, early = resolve_english_window(context)
    if early is not None:
        return PythonSourceResult(**early)
    events = []
    forced = 0
    for record in window.records:
        match = _HEAD_RE.search(record.message)
        if match is None:
            continue
        events.append((record, match.group(1), match.group(2)))
        reason_match = _REASON_RE.search(record.message)
        if (match.group(1) == "checkpoint" and match.group(2) == "starting"
                and reason_match and "wal" in reason_match.group(1).split()):
            forced += record.repeat_count
    matched_count = len(events)
    truncated = matched_count > EVENT_LIMIT
    counts = event_count_metadata(
        [record for record, _, _ in events],
        [record for record, _, _ in events[-EVENT_LIMIT:]], EVENT_LIMIT,
    )
    events = events[-EVENT_LIMIT:]
    rows: list[dict[str, Any]] = []
    for record, event, phase in reversed(events):  # newest first
        reason_match = _REASON_RE.search(record.message)
        reason = reason_match.group(1) if reason_match else None
        buffers = _BUFFERS_RE.search(record.message)
        timing = _TIMING_RE.search(record.message)
        rows.append(
            {
                "log_time": fmt_time(record.log_time),
                **query_columns(record),
                "last_time": fmt_time(record.last_time),
                "event": event,
                "phase": phase,
                "reason": reason,
                "buffers_written": int(buffers.group(1)) if buffers else None,
                "write_s": float(timing.group(1)) if timing else None,
                "sync_s": float(timing.group(2)) if timing else None,
                "total_s": float(timing.group(3)) if timing else None,
                "repeat_count": record.repeat_count,
                "count_complete": record.count_complete,
            }
        )
    result = table_result(rows)
    result.update(counts)
    inventory = getattr(getattr(context, "server_log", None), "inventory", None) or {}
    result.update(
        forced_checkpoint_count=forced,
        log_utc_offset_seconds=(inventory.get("settings") or {}).get("log_utc_offset_seconds"),
    )
    if not rows:
        status, empty_severity, empty_issues = empty_result_status(window)
        return PythonSourceResult(
            collection_status=status,
            result=result,
            issues=empty_issues,
            severity_level=empty_severity,
        )
    severity = "medium" if forced else "ok"
    issues: dict[str, Any] = {}
    omitted_note = (
        f" {counts['omitted_event_count']} events omitted from the table by the "
        f"{EVENT_LIMIT}-row limit; totals and WAL-pressure assessment cover all collected events."
        if truncated else ""
    )
    note = coverage_note(window)
    if forced:
        issues = {
            "summary": {
                "severity": "medium",
                "status": "review",
                "title": "Checkpoints are triggered by WAL pressure",
                "description": (
                    f"{forced} checkpoint(s) in the window started for wal "
                    "reasons instead of the timed schedule."
                    + omitted_note
                    + (f" {note}" if note else "")
                ),
                "recommendation": (
                    "Raise max_wal_size or investigate WAL spikes; frequent forced "
                    "checkpoints inflate I/O and recovery time variance."
                ),
            },
            "items": [],
        }
    elif truncated:
        issues = {
            "summary": {
                "severity": "ok",
                "status": "review",
                "title": "Only the newest checkpoint events are listed",
                "description": (
                    f"{counts['matched_event_count']} checkpoint/restartpoint events matched."
                    + omitted_note
                    + (f" {note}" if note else "")
                ),
                "recommendation": "Narrow --log-depth-time-min for the full picture.",
            },
            "items": [],
        }
    return PythonSourceResult(
        collection_status="ok",
        result=result,
        issues=issues,
        severity_level=severity,
    )
