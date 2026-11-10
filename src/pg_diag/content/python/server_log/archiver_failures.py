from __future__ import annotations

from typing import Any

from pg_diag.logscan.query_links import query_columns

from pg_diag.executors.python import PythonSourceContext, PythonSourceResult, table_result
from pg_diag.logscan.items_common import (
    coverage_note,
    empty_result_status,
    event_count_metadata,
    fmt_time,
    message_contains_any,
    resolve_english_window,
)

EVENT_LIMIT = 100
_FRAGMENTS = ("archive command failed",)


def collect(context: PythonSourceContext) -> PythonSourceResult:
    window, early = resolve_english_window(context)
    if early is not None:
        return PythonSourceResult(**early)
    events = [record for record in window.records if message_contains_any(record, _FRAGMENTS)]
    counts = event_count_metadata(events, events[-EVENT_LIMIT:], EVENT_LIMIT)
    events = events[-EVENT_LIMIT:]
    rows: list[dict[str, Any]] = []
    for record in reversed(events):  # newest first
        rows.append(
            {
                "first_time": fmt_time(record.log_time),
                "last_time": fmt_time(record.last_time),
                "repeat_count": record.repeat_count,
                "severity": record.severity,
                "message": record.message,
                **query_columns(record),
                # csvlog DETAIL carries the failed command text
                "detail": record.detail,
                "count_complete": record.count_complete,
            }
        )
    result = table_result(rows)
    result.update(counts)
    if not rows:
        status, empty_severity, empty_issues = empty_result_status(window)
        return PythonSourceResult(
            collection_status=status,
            result=result,
            issues=empty_issues,
            severity_level=empty_severity,
        )
    note = coverage_note(window)
    issues = {
        "summary": {
            "severity": "high",
            "status": "fail",
            "title": "WAL archiving is failing",
            "description": (
                f"{counts['matched_event_count']} failed archive_command invocation(s) in the collected "
                "window. Un-archived WAL accumulates in pg_wal and the WAL archive "
                "has a gap."
                + (
                    f" {counts['omitted_event_count']} events omitted from the table by the "
                    f"{EVENT_LIMIT}-row limit; the total includes them."
                    if counts["omitted_series_count"] else ""
                )
                + (f" {note}" if note else "")
            ),
            "recommendation": (
                "Fix archive_command (the detail column shows the failed command), then "
                "confirm pg_stat_archiver.failed_count stops growing and pg_wal "
                "drains; verify PITR coverage over the gap."
            ),
        },
        "items": [],
    }
    return PythonSourceResult(
        collection_status="ok",
        result=result,
        issues=issues,
        severity_level="high",
    )
