from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import heapq
import math
from typing import Any

from pg_diag.executors.python import PythonSourceContext, PythonSourceResult
from pg_diag.logscan.duration import parse_duration
from pg_diag.logscan.event_refs import CHART_POINT_LIMIT
from pg_diag.logscan.items_common import (
    coverage_note, empty_result_status, log_clock_offset, resolve_english_window,
)
from pg_diag.logscan.query_links import query_reference
from pg_diag.logscan.system_queries import parse_system_duration

BUCKET_SECONDS = 60
TOP_QUERIES_PER_BUCKET = 15
POINT_LIMIT = CHART_POINT_LIMIT
_GROUPS = {
    "execution": "Statement / execute",
    "parse": "Parse",
    "bind": "Bind",
    "duration_only": "Duration only (stage unknown)",
}


@dataclass
class _Event:
    record: Any
    duration_ms: float
    stage: str
    query_ref: str | None
    occurrences: int = 0
    sequence: int = 0


def collect_system(context: PythonSourceContext) -> PythonSourceResult:
    return collect(context, system_only=True)


def collect(context: PythonSourceContext, *, system_only: bool = False) -> PythonSourceResult:
    window, early = resolve_english_window(context)
    if early is not None:
        return PythonSourceResult(**early)
    settings = (getattr(context, "source", None) or {}).get("settings", {})
    bucket_seconds = settings.get("bucket_seconds", BUCKET_SECONDS)
    if (isinstance(bucket_seconds, bool) or not isinstance(bucket_seconds, (int, float))
            or not math.isfinite(bucket_seconds) or bucket_seconds < 1):
        raise ValueError("settings.bucket_seconds must be a finite number >= 1")
    point_limit = settings.get("point_limit", POINT_LIMIT)
    if isinstance(point_limit, bool) or not isinstance(point_limit, int) or point_limit < 1:
        raise ValueError("settings.point_limit must be a positive integer")

    offset, diagnostics = log_clock_offset(context)
    catalog = getattr(context.server_log, "query_texts", {})
    buckets: dict[tuple[datetime, str], dict[tuple, _Event]] = defaultdict(dict)
    counts: Counter[str] = Counter()
    parse = parse_system_duration if system_only else parse_duration
    for sequence, record in enumerate(window.records):
        duration = parse(record)
        if duration is None:
            continue
        duration_ms, stage, query = duration.milliseconds, duration.stage, duration.query
        group = "execution" if stage in ("statement", "execute") else stage
        count = max(record.repeat_count, 1)
        counts[stage] += count
        reference = query_reference(query, record.query_id)
        query_link = reference if query or reference in catalog else None
        # Stage is part of the identity: parse/bind are not statement executions.
        # No SQL/ID means no defensible grouping, even within the same session.
        identity = (stage, record.database_name, reference if reference else sequence)
        bucket = _bucket(record, bucket_seconds, offset)
        previous = buckets[(bucket, group)].get(identity)
        if previous is None:
            buckets[(bucket, group)][identity] = _Event(
                record, duration_ms, stage, query_link, count, sequence,
            )
        else:
            previous.occurrences += count
            if duration_ms > previous.duration_ms:
                previous.record = record
                previous.duration_ms = duration_ms
                previous.query_ref = query_link

    # Apply the global duration priority before the per-bucket display cap, as
    # in auto_explain. A longer representative evicts the shortest retained one.
    # Unique sequence numbers make equal durations deterministic and avoid
    # comparing event objects. Aggregated occurrence counts still cover the
    # entire window, including records outside the retained selection.
    fastest: list[tuple[float, int, tuple[datetime, str], _Event]] = []
    candidates = 0
    for key, events in buckets.items():
        for event in events.values():
            candidates += 1
            candidate = (event.duration_ms, -event.sequence, key, event)
            if len(fastest) < point_limit:
                heapq.heappush(fastest, candidate)
            elif candidate[:2] > fastest[0][:2]:
                heapq.heapreplace(fastest, candidate)
    selected: dict[tuple[datetime, str], list[_Event]] = defaultdict(list)
    for _, _, key, event in sorted(fastest, reverse=True):
        if len(selected[key]) < TOP_QUERIES_PER_BUCKET:
            selected[key].append(event)
    retained = sum(len(events) for events in selected.values())
    bucket_omitted = len(fastest) - retained

    series = []
    present_groups = [group for group in _GROUPS if any(key[1] == group for key in selected)]
    for group in present_groups:
        rank_count = max(len(events) for (_, kind), events in selected.items() if kind == group)
        for rank in range(rank_count - 1, -1, -1):
            series.append({
                "name": f"{_GROUPS[group]} · Rank {rank + 1}",
                "stack_group": group,
                "value_kind": "decimal", "semantic_role": "duration",
                "quality": "exact", "encoding": "json_number", "nullable": False,
                "quantity": "milliseconds", "unit": "milliseconds",
                "points": [
                    _point(bucket, events[rank], rank, len(events), offset)
                    for (bucket, kind), events in sorted(selected.items())
                    if kind == group and rank < len(events)
                ],
            })
    total = sum(counts.values())
    global_omitted = candidates - len(fastest)
    result = {
        "kind": "chart",
        "chart": {
            "kind": "stacked_column", "x_type": "datetime",
            "quantity": "milliseconds", "unit": "milliseconds",
            "series_order": "configured", "show_legend": False,
            "tooltip_kind": "query_event",
            "caption": (
                "Columns per time bucket, left to right: "
                + "; ".join(_GROUPS[group] for group in present_groups)
                + ". Each block is the longest logged event for one SQL, database and stage; "
                "hover for stage and occurrence count, click for SQL. "
                "Stack height is a sum of selected maxima, not total workload or end-to-end latency."
            ),
        },
        "series": series,
        "bucket_seconds": bucket_seconds,
        "top_queries_per_bucket": TOP_QUERIES_PER_BUCKET,
        "point_limit": point_limit,
        "selection_policy": "slowest_query_stage_maxima",
        "global_retained_point_count": len(fastest),
        "minimum_retained_duration_ms": fastest[0][0] if fastest else None,
        "raw_event_count": total,
        "event_counts_by_stage": dict(sorted(counts.items())),
        "candidate_point_count": candidates,
        "grouped_repeat_count": total - candidates,
        "display_point_count": retained,
        "omitted_point_count": candidates - retained,
        "bucket_omitted_point_count": bucket_omitted,
        "global_omitted_point_count": global_omitted,
    }
    if system_only:
        result["query_scope"] = "fast_system_probes"
    if not total:
        status, severity, issues = empty_result_status(window)
        return PythonSourceResult(
            collection_status=status, result=result, severity_level=severity,
            issues=issues, diagnostics=diagnostics,
        )
    note = coverage_note(window)
    scope = "system-probe" if system_only else "ordinary"
    description = (
        f"{total} {scope} duration record(s); {candidates} SQL/database/stage groups across "
        f"{bucket_seconds:g}-second buckets; {retained} representative events displayed. "
        f"{total - candidates} repeated events represented by their group's longest event. "
        f"{global_omitted} groups evicted by duration priority under the {point_limit}-point "
        f"global limit; {len(fastest)} retained globally. "
        f"{bucket_omitted} additional groups omitted by the per-bucket/per-column limit of "
        f"{TOP_QUERIES_PER_BUCKET}. Statement/execute, parse, bind and "
        "unknown-stage duration records use separate stacks. Auto_explain records are excluded; "
        "ordinary durations are included even when the same execution also has a plan. "
        "Do not add this chart to auto_explain or sum stages to infer execution counts or latency."
    )
    if system_only:
        description += (
            " Only recognized lightweight system probes are ranked, independently of the ordinary "
            "chart. Table scans, other function calls and incomplete SQL are excluded. "
            "All logged durations are eligible; no extra duration threshold is applied."
        )
    if note:
        description += " " + note
    severity = "unknown" if note else "ok"
    return PythonSourceResult(
        collection_status="ok", result=result, severity_level=severity,
        diagnostics=diagnostics,
        issues={"summary": {
            "severity": severity, "status": "review",
            "title": (
                "Lightweight system-query and protocol-stage durations over time" if system_only
                else "Ordinary statement and protocol-stage durations over time"
            ),
            "description": description,
            "recommendation": "Inspect simultaneous slow statements and protocol stages; open SQL and correlate with lock waits and server events.",
        }, "items": []},
    )


def _clock(record: Any, fallback: int) -> datetime:
    offset = record.utc_offset_seconds
    return record.log_time.replace(tzinfo=timezone(timedelta(seconds=fallback if offset is None else offset)))


def _bucket(record: Any, seconds: float, offset: int) -> datetime:
    clock = _clock(record, offset)
    epoch = datetime(1970, 1, 1, tzinfo=clock.tzinfo)
    elapsed = (clock - epoch).total_seconds()
    return epoch + timedelta(seconds=math.floor(elapsed / seconds) * seconds)


def _point(bucket: datetime, event: _Event, rank: int, size: int, offset: int) -> dict[str, Any]:
    record = event.record
    position = rank / (size - 1) if size > 1 else 0
    color = "#" + "".join(
        f"{round(top + (bottom - top) * position):02x}"
        for top, bottom in zip((239, 68, 68), (250, 204, 21))
    )
    return {
        "t": bucket.isoformat(), "value": event.duration_ms, "color": color,
        "tooltip": {
            "event_source": "duration", "stage": event.stage,
            "log_time": _clock(record, offset).isoformat(timespec="milliseconds"),
            "duration_ms": event.duration_ms, "query_ref": event.query_ref,
            "occurrences": str(event.occurrences),
            "database_name": record.database_name, "user_name": record.user_name,
            "application_name": record.application_name,
            "process_id": str(record.process_id) if record.process_id is not None else None,
            "session_id": record.session_id,
        },
    }
