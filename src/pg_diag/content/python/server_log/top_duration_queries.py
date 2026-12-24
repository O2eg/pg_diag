from __future__ import annotations

from dataclasses import dataclass
import heapq
from typing import Any

from pg_diag.executors.python import PythonSourceContext, PythonSourceResult, table_result
from pg_diag.logscan.duration import parse_duration
from pg_diag.logscan.items_common import (
    coverage_note, empty_result_status, fmt_time, resolve_english_window,
)
from pg_diag.logscan.query_links import query_reference
from pg_diag.logscan.system_queries import parse_system_duration

ROW_LIMIT = 100


@dataclass
class _Group:
    record: Any
    stage: str
    query_id: str | None
    query_ref: str | None
    first_time: Any
    last_time: Any
    occurrences: int = 0
    max_duration_ms: float = 0.0
    total_duration_ms: float = 0.0
    count_complete: bool = True


def collect_system(context: PythonSourceContext) -> PythonSourceResult:
    return collect(context, system_only=True)


def collect(context: PythonSourceContext, *, system_only: bool = False) -> PythonSourceResult:
    window, early = resolve_english_window(context)
    if early is not None:
        return PythonSourceResult(**early)
    catalog = getattr(context.server_log, "query_texts", {})
    groups: dict[tuple, _Group] = {}
    parse = parse_system_duration if system_only else parse_duration
    for sequence, record in enumerate(window.records):
        duration = parse(record)
        if duration is None:
            continue
        identity = query_reference(duration.query, record.query_id)
        reference = identity if duration.query or identity in catalog else None
        key = (
            duration.stage, identity if identity else sequence,
            record.database_name, record.user_name, record.application_name,
        )
        group = groups.get(key)
        if group is None:
            group = groups[key] = _Group(
                record, duration.stage, identity, reference, record.log_time, record.last_time,
            )
        group.query_ref = group.query_ref or reference
        count = max(record.repeat_count, 1)
        group.occurrences += count
        group.first_time = min(group.first_time, record.log_time)
        group.last_time = max(group.last_time, record.last_time)
        group.max_duration_ms = max(group.max_duration_ms, duration.milliseconds)
        group.total_duration_ms += duration.milliseconds * count
        group.count_complete = group.count_complete and record.count_complete

    ranked = heapq.nlargest(
        ROW_LIMIT, groups.values(),
        key=lambda group: (group.max_duration_ms, group.total_duration_ms, group.occurrences),
    )
    result = table_result([
        {
            "query_id": group.query_id,
            "query_ref": group.query_ref,
            "max_duration_ms": group.max_duration_ms,
            "total_duration_ms": group.total_duration_ms,
            "occurrences": group.occurrences,
            "event_type": group.stage,
            "database_name": group.record.database_name,
            "user_name": group.record.user_name,
            "application_name": group.record.application_name,
            "first_time": fmt_time(group.first_time),
            "last_time": fmt_time(group.last_time),
            "count_complete": group.count_complete,
        }
        for group in ranked
    ])
    result.update({
        "raw_event_count": sum(group.occurrences for group in groups.values()),
        "aggregate_count": len(groups),
        "omitted_aggregate_count": max(0, len(groups) - ROW_LIMIT),
        "row_limit": ROW_LIMIT,
        "selection_policy": "maximum_duration_then_total_duration_then_occurrences",
    })
    if system_only:
        result["query_scope"] = "fast_system_probes"
    if not ranked:
        status, severity, issues = empty_result_status(window)
        return PythonSourceResult(
            collection_status=status, result=result, severity_level=severity, issues=issues,
        )
    note = coverage_note(window)
    severity = "unknown" if note else "ok"
    scope = "system-probe" if system_only else "ordinary"
    description = (
        f"{result['raw_event_count']} {scope} duration record(s) form {len(groups)} "
        f"SQL/database/user/application/stage groups; {len(ranked)} shown, "
        f"{result['omitted_aggregate_count']} omitted by the {ROW_LIMIT}-row limit. "
        "Ranked by maximum duration, then total duration and occurrence count. "
        "Counts, totals and first/last times cover each group's full collected window, "
        "independently of the duration chart's global and per-bucket limits. "
        "Event type is the exact logged stage: statement, execute, parse, bind or "
        "duration_only (unknown). Parse/bind are not additional query executions; "
        "do not sum stages to infer end-to-end latency. Auto_explain records are excluded."
    )
    if system_only:
        description += (
            " Only recognized lightweight system probes are ranked, independently of the ordinary "
            "top 100 and both charts. Table scans, other function calls and incomplete SQL are "
            "excluded. All logged durations are eligible; no extra duration threshold is applied."
        )
    if note:
        description += " " + note
    return PythonSourceResult(
        collection_status="ok", result=result, severity_level=severity,
        issues={"summary": {
            "severity": severity, "status": "review",
            "title": (
                "Top lightweight system-query durations across the collected window" if system_only
                else "Top ordinary query durations across the collected window"
            ),
            "description": description,
            "recommendation": "Open Query ID to inspect SQL; compare maximum duration, total duration and occurrence count, then correlate the time range and application with waits and server events.",
        }, "items": []},
    )
