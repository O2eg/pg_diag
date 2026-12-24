"""Unit tests for server_log item sources against synthetic LogWindows."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from pg_diag.logscan.model import AutoExplainPlan, LogCoverage, LogRecord, LogWindow
from pg_diag.logscan.rle import fingerprint
from pg_diag.logscan.query_links import query_reference

CONTENT = Path("src/pg_diag/content/python/server_log")
BASE = datetime(2026, 8, 31, 10, 0, 0)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"server_log_{name}", CONTENT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _record(
    offset_s: int,
    severity: str = "ERROR",
    message: str = "boom",
    sql_state: str = "42601",
    repeat: int = 1,
    user: str = "alice",
    connection_from: str | None = "10.0.0.1:5000",
    count_complete: bool = True,
    detail: str | None = None,
    auto_explain_plan: AutoExplainPlan | None = None,
    application_name: str | None = None,
    query: str | None = None,
    command_tag: str | None = None,
    message_full: str | None = None,
    context: str | None = None,
    backend_type: str | None = "client backend",
    query_id: int | None = 7,
) -> LogRecord:
    when = BASE + timedelta(seconds=offset_s)
    return LogRecord(
        log_time=when,
        last_time=when + timedelta(seconds=max(repeat - 1, 0)),
        repeat_count=repeat,
        severity=severity,
        sql_state=sql_state,
        message=message,
        user_name=user,
        database_name="appdb",
        process_id=42,
        connection_from=connection_from,
        backend_type=backend_type,
        query_id=query_id,
        partial=False,
        count_complete=count_complete,
        encoding_degraded=False,
        fingerprint=fingerprint(message),
        detail=detail,
        auto_explain_plan=auto_explain_plan,
        application_name=application_name,
        query=query,
        command_tag=command_tag,
        message_full=message_full,
        context=context,
    )


def _window(records, *, ranking_complete: bool = True, locale_supported: bool = True):
    return LogWindow(
        records=tuple(records),
        coverage=LogCoverage(
            requested_minutes=10,
            covered_from="2026-08-31 09:50:00",
            covered_to="2026-08-31 10:00:00",
            files_seen=1,
            files_read=1,
            files_vanished=0,
            files_unreadable=0,
            scanned_bytes=1000,
            matched_lines=len(records),
            parsed_records=len(records),
            dropped_lines=0,
            window_truncated=not ranking_complete,
            truncation_reasons=() if ranking_complete else ("scan_limit_hit",),
            ranking_complete=ranking_complete,
            locale_supported=locale_supported,
        ),
    )


def _context(window=None, marker=None, *, mode=None, interval_seconds=None, inventory=None):
    if marker is None:
        marker = {"status": "collected", "reason": None, "coverage": {}}
    return SimpleNamespace(
        server_log=SimpleNamespace(
            window=window,
            marker=marker,
            mode=mode,
            interval_seconds=interval_seconds,
            inventory=inventory,
        )
    )


def _duration(offset, duration, stage="statement", *, query="select 1", query_id=7, **kwargs):
    label = stage if stage == "statement" else stage + " <unnamed>"
    message = f"duration: {duration} ms"
    if stage != "duration_only":
        message += f"  {label}: {query}"
    return _record(offset, "LOG", message, query=query, query_id=query_id, **kwargs)


def _duration_points(result):
    return [point for series in result.result["series"] for point in series["points"]]


def test_duration_queries_separate_stages_and_exclude_plan_records():
    module = _load("duration_queries")
    records = [_duration(i, 500 + i, stage) for i, stage in enumerate(
        ["statement", "execute", "parse", "bind", "duration_only"]
    )]
    records += [
        _record(6, "LOG", "duration: 9000 ms  plan:\nQuery Text: select 1\nResult"),
        _record(7, "LOG", "unrelated"),
        _duration(8, 9999, auto_explain_plan=AutoExplainPlan(
            9999, "text", "Result", 1, True, True, "select 1",
        )),
    ]
    result = module.collect(_context(_window(records)))
    points = _duration_points(result)
    assert result.result["raw_event_count"] == result.result["display_point_count"] == 5
    assert {point["tooltip"]["stage"] for point in points} == {
        "statement", "execute", "parse", "bind", "duration_only",
    }
    assert {s["stack_group"] for s in result.result["series"]} == {
        "execution", "parse", "bind", "duration_only",
    }
    assert all("viewer" not in point for point in points)
    assert {point["tooltip"]["query_ref"] for point in points} == {"7"}


def test_duration_queries_repeated_sql_keeps_maximum_and_database_and_stage_identity():
    module = _load("duration_queries")
    repeated = [_duration(i, 20000 + i, "execute", query="COMMIT") for i in range(50)]
    health = _duration(55, 12463.667, query="SELECT NOT pg_is_in_recovery()", query_id=8)
    other_database = replace(_duration(56, 6000), database_name="other")
    result = module.collect(_context(_window([
        *repeated, health, other_database, _duration(57, 5000),
        _duration(58, 9000, "parse"), _duration(61, 7000),
    ])))
    points = _duration_points(result)
    assert len(points) == 6
    assert result.result["grouped_repeat_count"] == 49
    commit = next(p for p in points if p["tooltip"]["stage"] == "execute")
    assert commit["value"] == 20049 and commit["tooltip"]["occurrences"] == "50"
    assert commit["tooltip"]["log_time"].startswith("2026-08-31T10:00:49")
    assert any(p["tooltip"]["query_ref"] == "8" for p in points)
    assert result.result["event_counts_by_stage"] == {"execute": 50, "parse": 1, "statement": 4}


def test_duration_queries_global_limit_evicts_shorter_groups_across_window(monkeypatch):
    module = _load("duration_queries")
    monkeypatch.setattr(module, "POINT_LIMIT", 4)
    records = [_duration(i, 100000 + i, query_id=i + 1) for i in range(20)]
    records += [_duration(i * 60, 5000, query_id=100 + i) for i in range(1, 4)]
    result = module.collect(_context(_window(records)))
    points = _duration_points(result)
    assert len(points) == 4
    assert {p["t"][14:16] for p in points} == {"00"}
    assert sorted(p["value"] for p in points) == [100016, 100017, 100018, 100019]
    assert result.result["bucket_omitted_point_count"] == 0
    assert result.result["global_omitted_point_count"] == 19
    assert result.result["global_retained_point_count"] == 4
    assert result.result["minimum_retained_duration_ms"] == 100016
    assert result.result["omitted_point_count"] == 19


def test_duration_queries_global_limit_precedes_bucket_cap_without_refill(monkeypatch):
    module = _load("duration_queries")
    monkeypatch.setattr(module, "TOP_QUERIES_PER_BUCKET", 2)
    context = _context(_window([
        *[_duration(i, 100 + i, query_id=i + 1) for i in range(5)],
        _duration(61, 50), _duration(121, 40),
    ]))
    context.source = {"settings": {"point_limit": 5}}
    result = module.collect(context)
    assert sorted(p["value"] for p in _duration_points(result)) == [103, 104]
    assert result.result["global_retained_point_count"] == 5
    assert result.result["global_omitted_point_count"] == 2
    assert result.result["bucket_omitted_point_count"] == 3
    assert result.result["point_limit"] == 5


def test_duration_queries_global_ties_and_repeated_counts_across_stages():
    module = _load("duration_queries")
    context = _context(_window([
        _duration(1, 100, "parse", query_id=1),
        _duration(2, 100, "execute", query_id=2),
        _duration(3, 100, "parse", query_id=3),
        _duration(4, 20, "execute", query_id=2),
        _duration(61, 200, "bind", query_id=4),
    ]))
    context.source = {"settings": {"point_limit": 3}}
    result = module.collect(context)
    points = _duration_points(result)
    assert {p["tooltip"]["query_ref"] for p in points} == {"1", "2", "4"}
    assert next(p["tooltip"]["occurrences"] for p in points if p["tooltip"]["stage"] == "execute") == "2"
    assert result.result["event_counts_by_stage"] == {"bind": 1, "execute": 2, "parse": 2}


def test_duration_queries_missing_ids_bare_duration_and_multiline_sql():
    module = _load("duration_queries")
    sql = "SELECT\n  1"
    result = module.collect(_context(_window([
        _duration(1, 0, query=sql, query_id=0),
        _duration(2, 100, query=sql, query_id=None),
        _duration(3, 200, "duration_only", query=None, query_id=3453763311811512237),
        _duration(4, 300, "duration_only", query=None, query_id=0),
        _duration(5, 0, query="SELECT 2", query_id=0),
    ])))
    points = _duration_points(result)
    assert len(points) == 4
    assert sum(p["tooltip"]["query_ref"] is None for p in points) == 2
    sample = next(p for p in points if p["tooltip"]["query_ref"] == query_reference(sql))
    assert sample["value"] == 100 and sample["tooltip"]["occurrences"] == "2"
    assert any(p["value"] == 0 for p in points)


def test_duration_queries_timezone_buckets_and_incomplete_coverage():
    module = _load("duration_queries")
    context = _context(_window([
        replace(_duration(2, 5000), utc_offset_seconds=10800),
        replace(_duration(2, 6000), utc_offset_seconds=7200),
    ], ranking_complete=False))
    context.source = {"settings": {"bucket_seconds": 300}}
    result = module.collect(context)
    points = _duration_points(result)
    assert len(points) == 2
    assert {p["t"] for p in points} == {"2026-08-31T10:00:00+03:00", "2026-08-31T10:00:00+02:00"}
    assert result.severity_level == "unknown"
    assert result.result["bucket_seconds"] == 300


def test_duration_queries_invalid_settings_empty_and_invalid_duration():
    module = _load("duration_queries")
    for seconds in (True, 0, -1, float("nan"), float("inf"), "60"):
        context = _context(_window([]))
        context.source = {"settings": {"bucket_seconds": seconds}}
        with pytest.raises(ValueError, match="bucket_seconds"):
            module.collect(context)
    for limit in (True, 0, -1, 1.5, "2000", None):
        context = _context(_window([]))
        context.source = {"settings": {"point_limit": limit}}
        with pytest.raises(ValueError, match="point_limit"):
            module.collect(context)
    result = module.collect(_context(_window([
        _record(1, "LOG", "duration: " + "9" * 400 + " ms"),
        _record(2, "LOG", "duration: 100 ms  plan: invalid plan"),
    ])))
    assert result.collection_status == "empty"
    assert result.result["raw_event_count"] == 0


def test_top_duration_queries_ranks_groups_and_keeps_full_window_statistics():
    module = _load("top_duration_queries")
    records = [_duration(i * 60, 100 + i, query_id=i + 1) for i in range(105)]
    records += [
        _duration(7000, 10000, query_id=1),
        _duration(7001, 2000, query_id=1),
        _record(7002, "LOG", "duration: 999999 ms  plan:\nQuery Text: select 1\nResult"),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert len(rows) == 100
    assert rows[0]["query_id"] == rows[0]["query_ref"] == "1"
    assert rows[0]["max_duration_ms"] == 10000
    assert rows[0]["total_duration_ms"] == 12100
    assert rows[0]["occurrences"] == 3
    assert rows[0]["first_time"] == "2026-08-31 10:00:00"
    assert rows[0]["last_time"] == "2026-08-31 11:56:41"
    assert rows[1]["max_duration_ms"] == 204
    assert rows[-1]["max_duration_ms"] == 106
    assert result.result["raw_event_count"] == 107
    assert result.result["aggregate_count"] == 105
    assert result.result["omitted_aggregate_count"] == 5


def test_top_duration_queries_separates_database_user_application_and_stage():
    module = _load("top_duration_queries")
    base = _duration(1, 100, application_name="psql")
    records = [base, replace(base, database_name="other"), replace(base, user_name="bob"),
               replace(base, application_name="OLTP"),
               _duration(2, 200, "parse", application_name="psql"),
               _duration(3, 300, "bind", application_name="psql"),
               _duration(4, 400, "execute", application_name="psql")]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert len(rows) == 7 and all(row["occurrences"] == 1 for row in rows)
    assert {row["event_type"] for row in rows} == {"statement", "execute", "parse", "bind"}
    assert all(row["query_id"] == "7" for row in rows)


def test_top_duration_queries_handles_hash_ids_and_missing_query_text():
    module = _load("top_duration_queries")
    context = _context(_window([
        _duration(1, 600, query="SELECT 42", query_id=0),
        _duration(2, 500, "duration_only", query=None, query_id=99),
        _duration(3, 400, "duration_only", query=None, query_id=None),
        _duration(4, 300, "duration_only", query=None, query_id=None),
        _duration(5, 200, "duration_only", query=None, query_id=98),
    ], ranking_complete=False))
    context.server_log.query_texts = {"98": "SELECT later_sample"}
    result = module.collect(context)
    rows = _by(result)
    assert rows[0]["query_id"] == rows[0]["query_ref"] == query_reference("SELECT 42")
    assert rows[1]["query_id"] == "99" and rows[1]["query_ref"] is None
    assert rows[2]["query_id"] is None and rows[3]["query_id"] is None
    assert rows[4]["query_ref"] == "98"
    assert result.severity_level == "unknown"


def test_top_duration_queries_empty_window_is_not_an_error():
    result = _load("top_duration_queries").collect(_context(_window([])))
    assert result.collection_status == "empty"
    assert result.result["row_count"] == 0


def test_system_durations_classify_before_ranking_and_keep_stage_identity():
    records = [
        _duration(i, 500000 + i, query="SELECT * FROM huge_table", query_id=i + 100)
        for i in range(30)
    ] + [
        _duration(40, 53006.268, query="SELECT version()", query_id=-86323926068950410),
        _duration(41, 5081.128, query="SELECT version()", query_id=-86323926068950410),
        _duration(42, 49572.931, query="SELECT NOT pg_is_in_recovery()", query_id=2),
        _duration(43, 7000, "parse", query="SELECT version()", query_id=-86323926068950410),
        _duration(44, 3000, "bind", query="SELECT version()", query_id=-86323926068950410),
        _duration(45, 8000, "execute", query="SHOW TRANSACTION ISOLATION LEVEL", query_id=3),
        _duration(46, 1, query="SELECT pg_backend_pid()", query_id=4),
        _duration(47, 999999, query="SELECT version(), pg_sleep(99)", query_id=5),
        _duration(48, 999999, query="SELECT pg_is_in_recovery() FROM huge_table", query_id=6),
    ]
    module = _load("duration_queries")
    context = _context(_window(records))
    context.source = {"settings": {"point_limit": 10}}
    ordinary = module.collect(context)
    assert min(p["value"] for p in _duration_points(ordinary)) > 500000
    system = module.collect_system(context)
    points = _duration_points(system)
    assert system.result["query_scope"] == "fast_system_probes"
    assert system.result["raw_event_count"] == 7
    assert system.result["grouped_repeat_count"] == 1
    assert len(points) == 6
    version = next(p for p in points if p["value"] == 53006.268)
    assert version["tooltip"]["query_ref"] == "-86323926068950410"
    assert version["tooltip"]["occurrences"] == "2"
    assert system.result["event_counts_by_stage"] == {
        "statement": 4, "parse": 1, "bind": 1, "execute": 1,
    }
    assert any(p["value"] == 1 for p in points)  # No hidden duration threshold.


def test_system_duration_chart_has_independent_global_and_bucket_eviction(monkeypatch):
    module = _load("duration_queries")
    monkeypatch.setattr(module, "TOP_QUERIES_PER_BUCKET", 2)
    records = [
        replace(_duration(i, 100 + i, query="SELECT version()"), database_name=f"db{i}")
        for i in range(5)
    ] + [
        _duration(61, 50, query="SELECT version()"),
        _duration(121, 40, query="SELECT version()"),
        _duration(122, 999999, query="SELECT * FROM business_table"),
    ]
    context = _context(_window(records))
    context.source = {"settings": {"point_limit": 4}}
    result = module.collect_system(context)
    assert sorted(p["value"] for p in _duration_points(result)) == [103, 104]
    assert result.result["raw_event_count"] == 7
    assert result.result["global_retained_point_count"] == 4
    assert result.result["global_omitted_point_count"] == 3
    assert result.result["bucket_omitted_point_count"] == 2
    assert result.result["minimum_retained_duration_ms"] == 101


def test_top_system_durations_evict_groups_but_keep_full_statistics_and_identities():
    records = [
        _duration(i, 1000 + i, query="SELECT version()", application_name=f"app{i}")
        for i in range(105)
    ] + [
        _duration(200, 10, query="SELECT version()", application_name="app104", repeat=3),
        _duration(210, 999999, query="SELECT * FROM pg_stat_activity", application_name="monitor"),
        _duration(220, 2000, "parse", query="SELECT version()", application_name="app104"),
        replace(_duration(230, 3000, query="SELECT version()", application_name="app104"),
                database_name="other"),
        _duration(240, 4000, query="SELECT version()", application_name="app104", user="bob"),
    ]
    result = _load("top_duration_queries").collect_system(_context(_window(records)))
    rows = _by(result)
    assert len(rows) == 100
    assert result.result["raw_event_count"] == 111
    assert result.result["aggregate_count"] == 108
    assert result.result["omitted_aggregate_count"] == 8
    assert rows[0]["max_duration_ms"] == 4000
    assert rows[-1]["max_duration_ms"] == 1008
    original = next(row for row in rows if row["max_duration_ms"] == 1104)
    assert original["total_duration_ms"] == 1134 and original["occurrences"] == 4
    assert original["first_time"] == "2026-08-31 10:01:44"
    assert original["last_time"] == "2026-08-31 10:03:22"
    assert original["query_ref"] == "7"


def test_system_durations_reject_missing_truncated_sql_and_plans():
    records = [
        _duration(0, 50, query="SELECT version()", query_id=0),
        _duration(1, 50, "duration_only", query=None),
        replace(_duration(2, 999, query="SELECT version()"), query_truncated=True),
        replace(_duration(3, 999, query="SELECT version()"), partial=True),
        replace(_duration(4, 999, query="SELECT version()"), encoding_degraded=True),
        _duration(5, 999, query="SELECT version()", auto_explain_plan=AutoExplainPlan(
            999, "text", "Result", 1, True, True, "select version()",
        )),
    ]
    for name in ("duration_queries", "top_duration_queries"):
        context = _context(_window(records, ranking_complete=False))
        context.server_log.query_texts = {"7": "SELECT version()"}
        result = _load(name).collect_system(context)
        assert result.result["raw_event_count"] == 1
        assert result.severity_level == "unknown"
        assert "incomplete" in result.issues["summary"]["description"].lower()
        empty = _load(name).collect_system(_context(_window(records[1:])))
        assert empty.collection_status == "empty"
        unsupported = _load(name).collect_system(_context(_window([], locale_supported=False)))
        assert unsupported.collection_status == "unsupported"


def test_status_mapping_matrix() -> None:
    module = _load("error_chronology")
    cases = [
        ({"status": "skipped", "reason": "off"}, "skipped"),
        ({"status": "unavailable", "reason": "no reader"}, "unsupported"),
        ({"status": "error", "reason": "boom"}, "error"),
    ]
    for marker, expected in cases:
        result = module.collect(_context(None, marker))
        assert result.collection_status == expected
    # unsupported locale
    window = _window([_record(1)], locale_supported=False)
    result = module.collect(_context(window))
    assert result.collection_status == "unsupported"
    assert "lc_messages" in result.reason
    # missing phase entirely
    result = module.collect(SimpleNamespace(server_log=None))
    assert result.collection_status == "error"


def test_message_dependent_items_reject_non_english_locale() -> None:
    for name in (
        "error_chronology",
        "top_errors",
        "top_warnings",
        "crash_recovery_events",
        "autovacuum_runs",
        "checkpoints",
        "archiver_failures",
        "wraparound_pressure",
        "lock_waits",
        "auto_explain_plans",
        "duration_queries",
        "top_duration_queries",
        "server_lifecycle",
        "replication_events",
        "query_resource_events",
        "maintenance_events",
    ):
        module = _load(name)
        result = module.collect(_context(_window([], locale_supported=False)))
        assert result.collection_status == "unsupported", name
        assert "lc_messages" in result.reason, name


def test_error_chronology_orders_and_flags() -> None:
    module = _load("error_chronology")
    records = [
        _record(1, "ERROR", "unique one"),
        _record(2, "ERROR", "syntax error at N", repeat=100000),
        _record(3, "FATAL", "unique two", sql_state="57P01"),
        _record(4, "WARNING", "not an error"),
    ]
    result = module.collect(_context(_window(records)))
    assert result.collection_status == "ok"
    rows = result.result["rows"]
    columns = [c["name"] if isinstance(c, dict) else c for c in result.result["columns"]]
    by = [dict(zip(columns, row)) for row in rows] if rows and isinstance(rows[0], list) else rows
    assert len(by) == 3  # WARNING excluded
    assert by[0]["severity"] == "FATAL"  # newest first
    assert by[1]["repeat_count"] == 100000
    assert result.severity_level == "high"


def test_top_errors_aggregates_by_fingerprint() -> None:
    module = _load("top_errors")
    records = [
        _record(1, "ERROR", "dup key 1 in t1", repeat=5, user="a"),
        _record(2, "ERROR", "dup key 99 in t42", repeat=7, user="b"),
        _record(3, "FATAL", "other failure", sql_state="57P01"),
    ]
    result = module.collect(_context(_window(records)))
    rows = result.result["rows"]
    columns = [c["name"] if isinstance(c, dict) else c for c in result.result["columns"]]
    by = [dict(zip(columns, row)) for row in rows] if rows and isinstance(rows[0], list) else rows
    assert len(by) == 2  # two fingerprints share dup-key shape
    top = by[0]
    assert top["occurrences"] == 12
    assert top["distinct_users"] == ["a", "b"]
    assert top["distinct_databases"] == ["appdb"]
    assert "count_complete" not in top
    assert result.severity_level == "medium"


def test_top_warnings_and_partial_coverage_note() -> None:
    module = _load("top_warnings")
    records = [_record(1, "WARNING", "checkpoints occurring too frequently", sql_state=None)]
    result = module.collect(_context(_window(records, ranking_complete=False)))
    assert result.collection_status == "ok"
    assert result.severity_level == "ok"
    assert result.issues["summary"]["title"].startswith("Top warnings cover only part")


def test_crash_recovery_events_high() -> None:
    module = _load("crash_recovery_events")
    records = [
        _record(1, "LOG", "server process (PID N) was terminated by signal 9", sql_state=None),
        _record(2, "LOG", "database system was not properly shut down", sql_state=None),
        _record(3, "ERROR", "ordinary error"),
    ]
    result = module.collect(_context(_window(records)))
    assert result.result["row_count"] == 2
    assert result.severity_level == "high"
    assert result.issues["summary"]["status"] == "fail"


def test_deadlock_events_filter() -> None:
    module = _load("deadlock_events")
    records = [
        _record(1, "ERROR", "deadlock detected", sql_state="40P01"),
        _record(2, "ERROR", "ordinary error"),
    ]
    result = module.collect(_context(_window(records)))
    assert result.result["row_count"] == 1
    assert result.severity_level == "medium"


def test_deadlock_totals_include_rle_and_omitted_rows_without_double_counting() -> None:
    records = [_record(i, message="deadlock detected", sql_state="40P01", repeat=2)
               for i in range(110)]
    records.append(_record(120, "LOG", "process 42 detected deadlock while waiting for "
                           "ShareLock on transaction 99 after 1000.032 ms", "00000"))
    result = _load("deadlock_events").collect(_context(_window(records)))
    assert result.result["matched_event_count"] == 220
    assert result.result["displayed_event_count"] == 200
    assert result.result["omitted_event_count"] == 20
    assert result.result["omitted_series_count"] == 10
    assert "220 deadlock event(s)" in result.issues["summary"]["description"]
    waits = _load("lock_waits").collect(_context(_window(records)))
    assert waits.result["deadlock_context_event_count"] == 1
    assert waits.result["acquired_event_count"] == 0
    assert _by(waits)[0]["event"] == "deadlock_detected"


def test_log_severity_disconnects_and_worker_exit_are_classified() -> None:
    records = [
        _record(1, "LOG", "terminating walsender process due to replication timeout", "00000"),
        _record(2, "LOG", "unexpected EOF on standby connection", "08P01"),
        _record(3, "LOG", "unexpected EOF on client connection with an open transaction", "08006"),
        _record(4, "LOG", 'background worker "parallel worker" (PID 42) exited with exit code 1', "00000"),
        _record(5, "LOG", 'background worker "parallel worker" (PID 43) exited with exit code 0', "00000"),
    ]
    context = _context(_window(records))
    replication = _load("replication_events").collect(context)
    assert {row["event_type"] for row in _by(replication)} == {
        "walsender_timeout", "standby_disconnect",
    }
    termination = _load("query_termination_events").collect(context)
    assert termination.result["event_count"] == 1
    points = [point for series in termination.result["series"] for point in series["points"]]
    assert points[0]["tooltip"]["event_type"] == "client_disconnect_open_transaction"
    lifecycle = _load("server_lifecycle").collect(context)
    assert [row["event_type"] for row in _by(lifecycle)] == ["background_worker_exit"]
    assert lifecycle.severity_level == "medium"  # not a postmaster crash


def test_error_chronology_counts_and_severity_cover_omitted_events() -> None:
    records = [_record(0, "PANIC", "old failure", repeat=10)]
    records += [_record(i + 1, repeat=2) for i in range(100)]
    result = _load("error_chronology").collect(_context(_window(records)))
    assert result.result["matched_event_count"] == 210
    assert result.result["omitted_event_count"] == 10
    assert result.severity_level == "high"


def test_autovacuum_counts_cap_and_reads_elapsed_after_display_limit() -> None:
    message = 'automatic aggressive vacuum of table "appdb.public.t":\n' + "pages " * 500
    message += " elapsed: 42.5 s"
    records = [_record(i, "LOG", message[:2000], "00000", repeat=2, message_full=message)
               for i in range(201)]
    result = _load("autovacuum_runs").collect(_context(_window(records)))
    assert result.result["matched_event_count"] == 402
    assert result.result["omitted_event_count"] == 2
    assert all(row["aggressive"] and row["elapsed_s"] == 42.5 for row in _by(result))


def test_deadlock_events_support_non_english_locale_via_sqlstate() -> None:
    module = _load("deadlock_events")
    record = _record(
        1,
        "ОШИБКА",
        "обнаружена взаимоблокировка",
        sql_state="40P01",
    )
    result = module.collect(_context(_window([record], locale_supported=False)))
    assert result.collection_status == "ok"
    assert result.result["row_count"] == 1
    assert result.severity_level == "medium"


def test_authentication_failures_grouping() -> None:
    module = _load("authentication_failures")
    records = [
        _record(
            1,
            "FATAL",
            'password authentication failed for user "svc"',
            sql_state="28P01",
            user="svc",
            repeat=10,
            connection_from="10.0.0.1:50001",
        ),
        _record(
            90,
            "FATAL",
            'password authentication failed for user "svc"',
            sql_state="28P01",
            user="svc",
            repeat=5,
            connection_from="10.0.0.1:50777",
        ),
        _record(
            3,
            "FATAL",
            "no pg_hba.conf entry for host",
            sql_state="28000",
            user="other",
            connection_from="10.9.9.9:1",
        ),
        _record(4, "ERROR", "ordinary error"),
    ]
    result = module.collect(_context(_window(records)))
    rows = result.result["rows"]
    columns = [c["name"] if isinstance(c, dict) else c for c in result.result["columns"]]
    by = [dict(zip(columns, row)) for row in rows] if rows and isinstance(rows[0], list) else rows
    assert len(by) == 2
    assert by[0]["failures"] == 15  # same (user, client, db, state) merged across series
    assert by[0]["connection_from"] == "10.0.0.1"  # ephemeral port stripped
    assert result.severity_level == "medium"


def test_authentication_failures_support_non_english_locale_via_sqlstate() -> None:
    module = _load("authentication_failures")
    record = _record(
        1,
        "ОШИБКА",
        "проверка пароля не пройдена",
        sql_state="28P01",
        user="svc",
    )
    result = module.collect(_context(_window([record], locale_supported=False)))
    assert result.collection_status == "ok"
    assert result.result["row_count"] == 1
    assert result.severity_level == "medium"


def test_sqlstate_items_can_prove_empty_in_non_english_locale() -> None:
    for name in ("deadlock_events", "authentication_failures"):
        module = _load(name)
        result = module.collect(_context(_window([], locale_supported=False)))
        assert result.collection_status == "empty", name
        assert result.severity_level == "ok", name


def test_empty_with_incomplete_window_is_not_empty() -> None:
    module = _load("error_chronology")
    result = module.collect(_context(_window([], ranking_complete=False)))
    assert result.collection_status == "ok"
    assert result.severity_level == "unknown"
    assert "not proven" in result.issues["summary"]["description"]


def test_empty_window_is_empty_status() -> None:
    for name in (
        "error_chronology",
        "top_errors",
        "top_warnings",
        "crash_recovery_events",
        "deadlock_events",
        "authentication_failures",
    ):
        module = _load(name)
        result = module.collect(_context(_window([])))
        assert result.collection_status == "empty", name
        assert result.severity_level == "ok", name


def test_auto_explain_chart_keeps_executions_below_bucket_limit() -> None:
    module = _load("auto_explain_plans")

    def plan(
        duration_ms: float,
        query_sample: str,
        plan_format: str = "json",
    ) -> AutoExplainPlan:
        if plan_format == "json":
            viewer_body = '{"Query Text":"' + query_sample + '","Plan":{"Node Type":"Result"}}'
        else:
            viewer_body = f"Query Text: {query_sample}\nResult  (cost=0.00..0.01 rows=1 width=4)"
        return AutoExplainPlan(
            duration_ms,
            plan_format,
            "Result",
            1,
            True,
            True,
            query_sample,
            f"duration: {duration_ms} ms  plan:\n{viewer_body}",
            query_text=query_sample,
        )

    records = [
        _record(
            offset,
            "LOG",
            auto_explain_plan=plan(offset * 100.0, f"select {offset}"),
        )
        for offset in range(1, 13)
    ]
    records.extend(
        [
            _record(61, "LOG", auto_explain_plan=plan(5_000, "select slow")),
            _record(62, "LOG", auto_explain_plan=plan(2_000, "select less_slow", "text")),
        ]
    )
    inventory = {
        "window_from": "2026-08-31 10:00:00",
        "collected_to": "2026-08-31 10:01:20",
        "settings": {"log_utc_offset_seconds": 0},
    }
    result = module.collect(
        _context(
            _window(records),
            mode="snapshots",
            interval_seconds=5,
            inventory=inventory,
        )
    )
    assert result.collection_status == "ok"
    assert result.result["chart"]["kind"] == "stacked_column"
    assert result.result["chart"]["quantity"] == "milliseconds"
    assert result.result["chart"]["unit"] == "milliseconds"
    assert result.result["bucket_seconds"] == 60
    assert result.result["max_displayed_queries_per_bucket"] == 12
    assert result.result["selection_policy"] == "slowest_executions"
    assert result.result["plan_count"] == 14
    assert result.result["displayed_plan_count"] == 14
    assert result.result["omitted_plan_count"] == 0
    assert result.result["parsed_plan_count"] == 14
    assert result.result["plan_format_counts"] == {"json": 13, "text": 1}
    assert result.result["chart"]["show_legend"] is False
    assert result.result["chart"]["tooltip_kind"] == "query_event"
    assert len(result.result["series"]) == 12
    assert [series["name"] for series in result.result["series"]] == [
        f"Rank {rank}" for rank in range(12, 0, -1)
    ]
    slowest = [point for point in result.result["series"][-1]["points"] if point["value"]]
    second = [point for point in result.result["series"][-2]["points"] if point["value"]]
    assert [point["value"] for point in slowest] == [1_200, 5_000]
    assert [point["tooltip"]["duration_ms"] for point in slowest] == [1_200, 5_000]
    assert "queries" not in result.result["references"]
    assert [point["tooltip"]["query_ref"] for point in slowest] == [
        "7", "7",
    ]
    assert [point["tooltip"]["duration_ms"] for point in second] == [1_100, 2_000]
    first_minute_values = [
        next(point for point in series["points"] if point["value"])["value"]
        for series in result.result["series"]
    ]
    first_minute_colors = [
        next(point for point in series["points"] if point["value"])["color"]
        for series in result.result["series"]
    ]
    assert first_minute_values == list(range(100, 1_300, 100))
    assert first_minute_colors[0] == "#facc15"
    assert first_minute_colors[-1] == "#ef4444"
    assert len(set(first_minute_colors)) == 12
    second_minute_points = [
        point
        for series in result.result["series"]
        for point in series["points"]
        if point["value"] and point["t"].startswith("2026-08-31T10:01")
    ]
    assert [point["value"] for point in second_minute_points] == [2_000, 5_000]
    assert [point["color"] for point in second_minute_points] == ["#facc15", "#ef4444"]
    viewer = slowest[0]["viewer"]
    assert viewer == {"plan_ref": viewer["plan_ref"], "read_only": True}
    assert result.result["references"]["plans"][viewer["plan_ref"]] == {
        "format": "json",
        "text": (
            "duration: 1200.0 ms  plan:\n"
            '{"Query Text":"select 12","Plan":{"Node Type":"Result"}}'
        ),
    }


def test_auto_explain_evicts_fastest_executions_across_whole_window(monkeypatch) -> None:
    module = _load("auto_explain_plans")
    monkeypatch.setattr(module, "CHART_POINT_LIMIT", 5)
    # Many executions of the SAME SQL must keep their individual timings/plans.
    durations = [50, 10, 40, 30, 20, 200, 1, 300, 60, 100]
    records = [
        _record(index * 86400, "LOG", query="select 1", query_id=None,
                auto_explain_plan=AutoExplainPlan(
                    value, "text", "Result", 1, True, True, "select 1",
                    f"duration: {value} ms plan: unique execution {index}",
                    query_text="select 1",
                ))
        for index, value in enumerate(durations)
    ]
    result = module.collect(_context(_window(records)))
    data = result.result
    points = [point for series in data["series"] for point in series["points"]]
    assert sorted(point["value"] for point in points) == [50, 60, 100, 200, 300]
    assert data["plan_count"] == data["candidate_point_count"] == 10
    assert data["displayed_plan_count"] == data["display_point_count"] == 5
    assert data["omitted_plan_count"] == data["evicted_plan_count"] == 5
    assert data["minimum_retained_duration_ms"] == 50
    assert len(data["references"]["plans"]) == 5
    assert {p["tooltip"]["query_ref"] for p in points} == {query_reference("select 1")}
    for point in points:
        plan = data["references"]["plans"][point["viewer"]["plan_ref"]]
        assert plan["text"].startswith(f"duration: {point['value']} ms")
    description = result.issues["summary"]["description"]
    assert "10 auto_explain execution(s) collected; 5 retained" in description
    assert "5 execution(s) evicted by duration priority" in description
    # Deliberate top-K selection must not claim a parser/collection failure.
    assert result.severity_level == "ok"
    assert "incomplete" not in result.issues["summary"]["title"]


def test_auto_explain_duration_ties_keep_earlier_events_and_zero_durations(monkeypatch) -> None:
    module = _load("auto_explain_plans")
    monkeypatch.setattr(module, "CHART_POINT_LIMIT", 2)
    plan = AutoExplainPlan(0, "text", "Result", 1, True, True, "select 1")
    result = module.collect(_context(_window([
        _record(index, "LOG", auto_explain_plan=plan) for index in (1, 2, 3)
    ])))
    points = [p for s in result.result["series"] for p in s["points"]]
    assert len(points) == 2
    assert sorted(p["tooltip"]["log_time"][:19] for p in points) == [
        "2026-08-31T10:00:01", "2026-08-31T10:00:02",
    ]
    assert result.result["evicted_plan_count"] == 1
    assert result.result["minimum_retained_duration_ms"] == 0


def test_auto_explain_caps_dense_bucket_after_global_selection() -> None:
    module = _load("auto_explain_plans")
    # 250 plans in one minute, 1750 plans in separate minutes, and 10 too-fast
    # plans. This previously produced 437750 aligned points in the renderer.
    records = []
    for index in range(2010):
        offset = 1 if index < 250 else (index - 249) * 60
        duration = 10000 + index if index < 2000 else 1
        records.append(_record(offset, "LOG", auto_explain_plan=AutoExplainPlan(
            duration, "text", "Result", 1, True, True, None,
            f"duration: {duration} ms  plan: execution {index}",
        )))
    result = module.collect(_context(_window(records)))
    data = result.result
    points = [p for s in data["series"] for p in s["points"]]
    first_bucket = [p for p in points if p["t"].startswith("2026-08-31T10:00:")]
    assert len(data["series"]) == data["top_queries_per_bucket"] == 15
    assert sorted(p["value"] for p in first_bucket) == list(range(10235, 10250))
    assert len(points) == data["displayed_plan_count"] == 1765
    assert data["global_retained_plan_count"] == 2000
    assert data["evicted_plan_count"] == 10
    assert data["bucket_omitted_plan_count"] == 235
    assert data["omitted_plan_count"] == 245
    assert len(data["references"]["plans"]) == 1765
    assert data["plan_count"] == data["parsed_plan_count"] == 2010
    assert "235 additional execution(s) omitted by the per-bucket limit" in result.issues["summary"]["description"]


def test_auto_explain_bucket_limit_uses_configured_five_minutes() -> None:
    module = _load("auto_explain_plans")
    records = [
        _record(index * 10, "LOG", auto_explain_plan=AutoExplainPlan(
            index + 1, "text", "Result", 1, True, True, None,
        )) for index in range(31)
    ]
    context = _context(_window(records))
    context.source = {"settings": {"bucket_seconds": 300}}
    result = module.collect(context)
    data = result.result
    points = [p for s in data["series"] for p in s["points"]]
    assert data["bucket_seconds"] == 300
    assert data["displayed_plan_count"] == 16
    assert sorted(p["value"] for p in points) == list(range(16, 32))
    assert {p["t"][:19] for p in points} == {
        "2026-08-31T10:00:00", "2026-08-31T10:05:00",
    }
    assert data["evicted_plan_count"] == 0
    assert data["bucket_omitted_plan_count"] == 15
    assert "300-second bucket shows at most 15 slowest executions" in result.issues["summary"]["description"]


def test_auto_explain_full_scan_statistics_survive_eviction(monkeypatch) -> None:
    module = _load("auto_explain_plans")
    monkeypatch.setattr(module, "CHART_POINT_LIMIT", 1)
    fast = AutoExplainPlan(1, "text", None, 0, False, False, "select 1")
    slow = AutoExplainPlan(200, "text", "Result", 1, True, True, "select 2")
    result = module.collect(_context(_window([
        _record(1, "LOG", repeat=100, auto_explain_plan=fast),
        _record(200, "LOG", auto_explain_plan=slow),
    ])))
    assert result.result["plan_count"] == 101
    assert result.result["evicted_plan_count"] == 100
    assert result.result["parsed_plan_count"] == result.result["complete_plan_count"] == 1
    assert result.severity_level == "unknown"
    assert "100 plan(s) had an unrecognized or truncated body" in result.issues["summary"]["description"]


def test_auto_explain_plan_byte_budget_prioritizes_slowest(monkeypatch) -> None:
    from pg_diag.logscan import event_refs

    module = _load("auto_explain_plans")
    monkeypatch.setattr(event_refs, "PLAN_REFERENCE_BYTES", 40)
    records = [_record(i, "LOG", auto_explain_plan=AutoExplainPlan(
        value, "text", "Result", 1, True, True, "select 1", text,
    )) for i, (value, text) in enumerate([(1, "fast"), (100, "slow")])]
    result = module.collect(_context(_window(records)))
    points = [p for s in result.result["series"] for p in s["points"]]
    assert result.result["references"]["plans"] == {"p1": {"format": "text", "text": "slow"}}
    assert next(p for p in points if p["value"] == 100)["viewer"]["plan_ref"] == "p1"
    assert "viewer" not in next(p for p in points if p["value"] == 1)
    assert result.result["reference_omitted_count"] == 1
    assert result.severity_level == "unknown"


def test_auto_explain_chart_always_uses_aligned_minute_buckets() -> None:
    module = _load("auto_explain_plans")
    plan = AutoExplainPlan(10_000, "yaml", "Result", 1, True, True, "select 1", query_text="select 1")
    record = _record(301, "LOG", auto_explain_plan=plan)
    inventory = {
        "window_from": "2026-08-31 09:58:00",
        "collected_to": "2026-08-31 10:07:00",
        "settings": {"log_utc_offset_seconds": 10_800},
    }
    result = module.collect(_context(_window([record]), mode="one-shot", inventory=inventory))
    assert result.result["bucket_seconds"] == 60
    series = result.result["series"][-1]
    assert series["points"][0]["t"] == "2026-08-31T10:05:00+03:00"
    assert [point["value"] for point in series["points"]] == [10_000]
    assert series["points"][0]["color"] == "#ef4444"
    assert series["points"][0]["tooltip"] == {
        "log_time": "2026-08-31T10:05:01+03:00",
        "duration_ms": 10_000,
        "query_ref": "7",
    }


def test_auto_explain_boundary_does_not_duplicate_a_real_plan_bucket() -> None:
    module = _load("auto_explain_plans")
    plan = AutoExplainPlan(1000, "json", "Result", 1, True, True, "select 1")
    records = [_record(second, "LOG", auto_explain_plan=plan) for second in (1, 61)]
    result = module.collect(_context(_window(records), inventory={
        "window_from": "2026-08-31 10:00:00", "collected_to": "2026-08-31 10:01:30",
    })).result
    points = next(series["points"] for series in result["series"] if series["name"] == "Rank 1")
    assert len({point["t"] for point in points}) == len(points) == 2
    assert all(point["value"] == 1000 for point in points)
    assert result["display_point_count"] == result["displayed_plan_count"] == 2


def _by(result):
    res = result.result
    cols = [c["name"] if isinstance(c, dict) else c for c in res["columns"]]
    rows = res["rows"]
    return [dict(zip(cols, r)) for r in rows] if rows and isinstance(rows[0], list) else rows


def test_autovacuum_runs_parses_relation_and_elapsed() -> None:
    module = _load("autovacuum_runs")
    records = [
        _record(1, "LOG", 'automatic vacuum of table "appdb.public.orders": index scans: 1'),
        _record(
            2,
            "LOG",
            'automatic analyze of table "appdb.public.users" system usage: '
            "CPU: user: 0.01 s, system: 0.00 s, elapsed: 2.34 s",
        ),
        _record(3, "ERROR", "unrelated"),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert len(rows) == 2
    assert rows[0]["kind"] == "analyze"
    assert rows[0]["relation"] == "appdb.public.users"
    assert rows[0]["elapsed_s"] == 2.34
    assert rows[1]["kind"] == "vacuum"
    assert rows[1]["elapsed_s"] is None
    assert result.severity_level == "ok"


def test_checkpoints_parses_and_flags_forced() -> None:
    module = _load("checkpoints")
    records = [
        _record(1, "LOG", "checkpoint starting: wal"),
        _record(
            2,
            "LOG",
            "checkpoint complete: wrote 1234 buffers (7.5%); 1 WAL file(s) added; "
            "write=26.5 s, sync=0.1 s, total=26.7 s",
        ),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert rows[0]["phase"] == "complete"
    assert rows[0]["buffers_written"] == 1234
    assert rows[0]["total_s"] == 26.7
    assert rows[1]["reason"] == "wal"
    assert result.severity_level == "medium"  # wal-forced checkpoint


def test_archiver_failures_high() -> None:
    module = _load("archiver_failures")
    records = [
        _record(1, "LOG", "archive command failed with exit code 1", repeat=25),
        _record(2, "ERROR", "unrelated"),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert len(rows) == 1
    assert rows[0]["repeat_count"] == 25
    assert result.severity_level == "high"
    assert result.issues["summary"]["status"] == "fail"


def test_wraparound_pressure_parses_database() -> None:
    module = _load("wraparound_pressure")
    records = [
        _record(
            1,
            "WARNING",
            'database "appdb" must be vacuumed within 5000000 transactions',
            sql_state="01000",
            repeat=3,
        ),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert rows[0]["database"] == "appdb"
    assert rows[0]["transactions_left"] == 5000000
    assert result.severity_level == "high"


def _inventory(files=None, **settings_overrides):
    settings = {
        "logging_collector": "on",
        "log_destination": "stderr,csvlog",
        "log_directory": "/var/log/postgresql",
        "log_filename": "postgresql-%Y.log",
        "log_rotation_age": "1d",
        "log_rotation_size": "10MB",
        "log_truncate_on_rotation": "off",
    }
    settings.update(settings_overrides)
    if files is None:
        files = [
            {
                "name": "a.csv",
                "size_bytes": 1000,
                "modification": "2026-08-31 10:00:00",
                "in_window": True,
                "is_current": True,
            },
        ]
    return {
        "files": files,
        "file_count_total": len(files),
        "total_bytes": sum(f["size_bytes"] for f in files),
        "collected_to": "2026-08-31 10:00:00",
        "settings": settings,
    }


def _inventory_context(inventory, marker=None):
    if marker is None:
        marker = {"status": "collected", "reason": None, "coverage": {}}
    return SimpleNamespace(
        server_log=SimpleNamespace(window=None, marker=marker, inventory=inventory)
    )


def test_log_files_overview_ok_and_rotation_finding() -> None:
    module = _load("log_files_overview")
    result = module.collect(_inventory_context(_inventory()))
    assert result.collection_status == "ok"
    assert result.severity_level == "ok"

    result = module.collect(
        _inventory_context(_inventory(log_rotation_age="0", log_rotation_size="0"))
    )
    assert result.severity_level == "high"
    assert "rotation" in result.issues["summary"]["description"]


def test_log_files_overview_works_when_content_unavailable() -> None:
    module = _load("log_files_overview")
    marker = {"status": "unavailable", "reason": "no reader", "coverage": None}
    result = module.collect(_inventory_context(_inventory(), marker))
    assert result.collection_status == "ok"

    # but without inventory the item degrades to unsupported
    result = module.collect(_inventory_context(None, marker))
    assert result.collection_status == "unsupported"


def test_batch2_empty_statuses() -> None:
    for name in (
        "autovacuum_runs",
        "checkpoints",
        "archiver_failures",
        "wraparound_pressure",
        "lock_waits",
    ):
        module = _load(name)
        result = module.collect(_context(_window([])))
        assert result.collection_status == "empty", name


def test_lock_waits_parses_waiting_and_acquired() -> None:
    module = _load("lock_waits")
    records = [
        _record(
            1,
            "LOG",
            "process 4155 still waiting for AccessShareLock on relation 16423 of "
            "database 16401 after 1000.123 ms",
            detail="Process holding the lock: 4152. Wait queue: 4155, 4157, 4158.",
        ),
        _record(
            5,
            "LOG",
            "process 4155 acquired AccessShareLock on relation 16423 of database "
            "16401 after 4500.700 ms",
        ),
        _record(7, "ERROR", "unrelated error"),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert len(rows) == 2
    assert rows[0]["event"] == "acquired"
    assert rows[0]["wait_ms"] == 4500.7
    assert rows[1]["event"] == "waiting"
    assert rows[1]["relation_oid"] == 16423
    assert rows[1]["database_oid"] == 16401
    assert rows[1]["holder_pids"] == "4152"
    assert rows[1]["queue_depth"] == 3
    assert result.severity_level == "medium"


def test_lock_waits_high_on_access_exclusive() -> None:
    module = _load("lock_waits")
    records = [
        _record(
            1,
            "LOG",
            "process 900 still waiting for AccessExclusiveLock on relation 16423 of "
            "database 16401 after 12000.000 ms",
        ),
    ]
    result = module.collect(_context(_window(records)))
    assert result.severity_level == "high"
    assert result.issues["summary"]["status"] == "fail"


def test_lock_waits_tuple_and_transaction_targets() -> None:
    module = _load("lock_waits")
    records = [
        _record(
            1,
            "LOG",
            "process 1 still waiting for ShareLock on transaction 778 after 1001.0 ms",
        ),
        _record(
            2,
            "LOG",
            "process 2 still waiting for ExclusiveLock on tuple (0,10) of relation "
            "16423 of database 16401 after 1002.0 ms",
        ),
    ]
    rows = _by(module.collect(_context(_window(records))))
    kinds = {row["target_kind"] for row in rows}
    assert kinds == {"transaction", "tuple"}
    tuple_row = next(row for row in rows if row["target_kind"] == "tuple")
    assert tuple_row["relation_oid"] == 16423


def test_lock_waits_parses_detail_beyond_display_line_cap() -> None:
    module = _load("lock_waits")
    queue = list(range(5000, 5700))
    detail = (
        "Process holding the lock: 4152. Wait queue: " + ", ".join(str(pid) for pid in queue) + "."
    )
    record = _record(
        1,
        "LOG",
        "process 4155 still waiting for AccessShareLock on relation 16423 of "
        "database 16401 after 1000.123 ms",
        detail=detail,
    )

    row = _by(module.collect(_context(_window([record]))))[0]

    assert len(detail) > 2000
    assert row["holder_pids"] == "4152"
    assert row["queue_depth"] == len(queue)


def test_lock_waits_limit_does_not_hide_older_high_severity_event() -> None:
    module = _load("lock_waits")
    records = [
        _record(
            0,
            "LOG",
            "process 1 still waiting for AccessExclusiveLock on relation 1 of "
            "database 1 after 120000.0 ms",
        )
    ]
    records.extend(
        _record(
            offset,
            "LOG",
            f"process {offset + 1} still waiting for AccessShareLock on relation "
            f"{offset + 1} of database 1 after 1000.0 ms",
        )
        for offset in range(1, 201)
    )

    result = module.collect(_context(_window(records)))

    assert len(_by(result)) == 200
    assert result.severity_level == "high"
    assert "120000 ms" in result.issues["summary"]["description"]
    assert "newest 200" in result.issues["summary"]["description"]


def test_lock_waits_nonempty_result_discloses_incomplete_coverage() -> None:
    module = _load("lock_waits")
    record = _record(
        1,
        "LOG",
        "process 1 still waiting for AccessShareLock on relation 1 of database 1 "
        "after 1000.0 ms",
        count_complete=False,
    )

    result = module.collect(_context(_window([record], ranking_complete=False)))

    assert "Counts are lower bounds" in result.issues["summary"]["description"]


def test_lock_timeout_is_not_nowait_and_disconnects_follow_backend_type() -> None:
    termination = _load("query_termination_events")
    replication = _load("replication_events")
    records = [
        _record(1, "ERROR", "canceling statement due to lock timeout", "55P03"),
        _record(2, "ERROR", "could not obtain lock on row in relation x", "55P03"),
        _record(3, "LOG", 'skipping vacuum of "x" --- lock not available', "55P03",
                backend_type="autovacuum worker"),
        _record(4, "LOG", "could not receive data from client: Connection reset by peer", "08006"),
        _record(5, "FATAL", "connection to client lost", "08006"),
        _record(6, "LOG", "could not send data to client: Broken pipe", "08006"),
        _record(7, "LOG", "could not receive data from client: Connection timed out", "08006",
                backend_type="walsender"),
        _record(8, "LOG", "connection to client lost", "08006", backend_type=None),
        _record(9, "LOG", "could not receive data from WAL stream: EOF", "08006",
                backend_type="walreceiver"),
    ]
    result = termination.collect(_context(_window(records))).result
    kinds = [p["tooltip"]["event_type"] for s in result["series"] for p in s["points"]]
    from collections import Counter

    assert Counter(kinds) == {
        "lock_timeout": 1, "nowait_or_lock_not_available": 2,
        "client_disconnect": 3, "connection_disconnect": 1,
    }
    assert result["event_count"] == 7
    rows = _by(replication.collect(_context(_window(records))))
    assert {row["event_type"] for row in rows} == {"walsender_disconnect", "walreceiver_disconnect"}
    assert {row["backend_type"] for row in rows} == {"walsender", "walreceiver"}


def test_system_incidents_uses_sqlstate_across_locales_and_reports_partial_patterns() -> None:
    module = _load("system_incidents")
    records = [
        _record(1, "ОШИБКА", "на устройстве нет места", sql_state="53100", repeat=3),
        _record(2, "PANIC", "invalid record length at 1/2", sql_state="XX001"),
    ]
    result = module.collect(_context(_window(records, locale_supported=False)))
    rows = _by(result)
    assert {row["incident_type"] for row in rows} == {"disk_full", "data_corruption"}
    assert result.result["message_pattern_coverage"] == "structured_sqlstate_only"
    assert result.severity_level == "unknown"
    assert "SQLSTATE incidents are included" in result.issues["summary"]["description"]


def test_server_lifecycle_and_replication_classify_key_events() -> None:
    lifecycle = _load("server_lifecycle")
    lifecycle_result = lifecycle.collect(
        _context(
            _window(
                [
                    _record(1, "LOG", "database system was not properly shut down", None),
                    _record(2, "LOG", "database system is ready to accept connections", None),
                ]
            )
        )
    )
    assert {row["event_type"] for row in _by(lifecycle_result)} == {
        "unclean_shutdown",
        "ready",
    }
    assert lifecycle_result.severity_level == "high"

    replication = _load("replication_events")
    replication_result = replication.collect(
        _context(
            _window(
                [
                    _record(1, "LOG", "archive command failed with exit code 1", None),
                    _record(2, "ERROR", "requested WAL segment 00000001 has already been removed"),
                    _record(3, "LOG", "could not receive data from client: Connection reset",
                            backend_type="walsender"),
                ]
            )
        )
    )
    assert {row["event_type"] for row in _by(replication_result)} == {
        "archive_failure",
        "wal_missing",
        "walsender_disconnect",
    }

    normal_replication = replication.collect(
        _context(
            _window(
                [
                    _record(4, "LOG", 'created replication slot "healthy_slot"'),
                    _record(5, "LOG", "logical replication apply worker started"),
                    _record(6, "ERROR", 'cannot use replication slot "broken_slot"'),
                ]
            )
        )
    )
    assert [row["event_type"] for row in _by(normal_replication)] == ["replication_slot"]


def test_query_termination_chart_deduplicates_references_and_keeps_minutes() -> None:
    module = _load("query_termination_events")
    message = "canceling statement due to statement timeout"
    records = [
        _record(
            5,
            "ERROR",
            message,
            "57014",
            application_name="api",
            query="select * from orders where id = 1",
        ),
        _record(
            65,
            "ERROR",
            message,
            "57014",
            application_name="api",
            query="select * from orders where id = 1",
        ),
        _record(70, "ERROR", "could not obtain lock on row", "55P03", query="select 2"),
    ]
    result = module.collect(
        _context(_window(records), inventory={"settings": {"log_utc_offset_seconds": 0}})
    )
    assert result.result["chart"]["tooltip_kind"] == "log_event"
    assert result.result["displayed_point_count"] == 3
    assert result.result["references"]["messages"] == {
        "m1": message,
        "m2": "could not obtain lock on row",
    }
    assert "queries" not in result.result["references"]
    points = [point for series in result.result["series"] for point in series["points"]]
    assert {point["t"] for point in points} == {
        "2026-08-31T10:00:00+00:00",
        "2026-08-31T10:01:00+00:00",
    }
    timeout_points = [
        point for point in points if point["tooltip"]["event_type"] == "statement_timeout"
    ]
    assert {point["tooltip"]["message_ref"] for point in timeout_points} == {"m1"}
    assert {point["tooltip"]["query_ref"] for point in timeout_points} == {"7"}


def test_query_resource_events_aggregate_slow_queries_and_temp_files() -> None:
    module = _load("query_resource_events")
    records = [
        _record(
            1,
            "LOG",
            "duration: 120.5 ms  statement: select * from orders",
            "00000",
            repeat=2,
            query="select * from orders",
            application_name="api",
        ),
        _record(
            2,
            "LOG",
            'temporary file: path "base/pgsql_tmp/x", size 67108864',
            "00000",
            query="select * from orders order by created_at",
            application_name="api",
        ),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert result.result["raw_event_count"] == 3
    assert {row["event_type"] for row in rows} == {"slow_statement", "temporary_file"}
    slow = next(row for row in rows if row["event_type"] == "slow_statement")
    assert slow["max_duration_ms"] == 120.5
    assert slow["total_duration_ms"] == 241.0
    temporary = next(row for row in rows if row["event_type"] == "temporary_file")
    assert temporary["total_temp_bytes"] == 67_108_864


def test_maintenance_events_include_repack_and_buffer_reads() -> None:
    records = [
        _record(1, "LOG", "duration: 7670.380 ms  statement: REPACK demo", "00000", command_tag="REPACK"),
        _record(2, "LOG", 'automatic vacuum of table "appdb.public.t": '
                "buffer usage: 2 hits, 20000 reads, 1 dirtied", "00000"),
    ]
    result = _load("maintenance_events").collect(
        _context(_window(records), inventory={"settings": {"block_size": 8192}})
    )
    by_kind = {row["kind"]: row for row in _by(result)}
    assert by_kind["repack"]["duration_s"] == pytest.approx(7.67038)
    assert by_kind["autovacuum"]["buffer_bytes"] == 20001 * 8192


def test_maintenance_events_apply_thresholds_and_always_keep_failures() -> None:
    module = _load("maintenance_events")
    light = (
        'automatic vacuum of table "appdb.public.light": pages: 0 removed, 10 remain, '
        "10 scanned; tuples: 10 removed; buffer usage: 2 hits, 3 misses, 1 dirtied; "
        "WAL usage: 2 records, 0 full page images, 100 bytes; elapsed: 0.1 s"
    )
    heavy = (
        'automatic vacuum of table "appdb.public.heavy": pages: 0 removed, 20000 remain, '
        "20000 scanned; tuples: 150000 removed; buffer usage: 1 hits, 20000 misses, "
        "1 dirtied; WAL usage: 2 records, 0 full page images, 70000000 bytes; "
        "elapsed: 7.5 s"
    )
    failed = _record(
        3,
        "ERROR",
        "canceling autovacuum task",
        "57014",
        command_tag="VACUUM",
    )
    result = module.collect(
        _context(
            _window(
                [
                    _record(1, "LOG", light, "00000", message_full=light),
                    _record(2, "LOG", heavy, "00000", message_full=heavy),
                    failed,
                ]
            ),
            inventory={"settings": {"block_size": 8192}},
        )
    )
    rows = _by(result)
    assert len(rows) == 2
    assert result.result["below_threshold_event_count"] == 1
    assert result.result["thresholds"]["duration_seconds"] == 5.0
    assert rows[0]["inclusion_reason"] in {"threshold_exceeded", "error_or_cancellation"}
    heavy_row = next(row for row in rows if row["relation"] == "appdb.public.heavy")
    assert heavy_row["processed_bytes"] == 20_000 * 8192
    assert heavy_row["processed_pages"] == 20_000
    assert heavy_row["tuples_removed"] == 150_000
    assert heavy_row["wal_bytes"] == 70_000_000
    assert any(row["inclusion_reason"] == "error_or_cancellation" for row in rows)
    assert result.severity_level == "high"


def test_maintenance_events_parse_legacy_autovacuum_pages_without_scanned() -> None:
    module = _load("maintenance_events")
    message = (
        'automatic vacuum of table "app_01.pg_catalog.pg_statistic": index scans: 1\n'
        "pages: 0 removed, 20000 remain, 0 skipped due to pins, 0 skipped frozen\n"
        "tuples: 114 removed, 509 remain, 0 are dead but not yet removable\n"
        "buffer usage: 105 hits, 4 misses, 0 dirtied\n"
        "system usage: CPU: user: 0.00 s, system: 0.00 s, elapsed: 6.00 s"
    )
    result = module.collect(
        _context(
            _window([_record(1, "LOG", message, "00000", message_full=message)]),
            inventory={"settings": {"block_size": 8192}},
        )
    )
    row = _by(result)[0]
    assert row["scanned_pages"] is None
    assert row["processed_pages"] is None
    assert row["processed_bytes"] is None
    assert row["pages_removed"] == 0
    assert row["relation_pages_after"] == 20_000
    assert row["inclusion_reason"] == "threshold_exceeded"


def test_maintenance_events_always_keeps_logged_lock_waits() -> None:
    module = _load("maintenance_events")
    message = "process 901 still waiting for ShareLock on transaction 778 " "after 1250.5 ms"
    result = module.collect(
        _context(
            _window(
                [
                    _record(
                        1,
                        "LOG",
                        message,
                        "00000",
                        command_tag="VACUUM",
                    )
                ]
            )
        )
    )

    row = _by(result)[0]
    assert row["kind"] == "vacuum"
    assert row["inclusion_reason"] == "lock_wait"
    assert row["duration_s"] == 1.2505
    assert result.severity_level == "high"


def test_maintenance_keeps_native_autovacuum_cancellation_context() -> None:
    module = _load("maintenance_events")
    for backend in ("autovacuum worker", None):  # CSV before PG13 has no backend_type.
        record = _record(
            1,
            "ERROR",
            "canceling autovacuum task",
            "57014",
            backend_type=backend,
            command_tag=None,
            context='automatic vacuum of table "appdb.public.accounts"',
        )
        result = module.collect(_context(_window([record])))
        row = _by(result)[0]
        assert row["kind"] == "autovacuum"
        assert row["relation"] == "appdb.public.accounts"
        assert row["inclusion_reason"] == "error_or_cancellation"
        assert row["duration_s"] is None
        assert result.severity_level == "high"

    # Autoanalyze uses the same cancellation message but a different context.
    analyzed = replace(record, context='automatic analyze of table "appdb.public.accounts"')
    result = module.collect(_context(_window([analyzed])))
    assert _by(result)[0]["kind"] == "autoanalyze"
    # A missing/truncated context must not suppress the cancellation itself.
    result = module.collect(_context(_window([replace(record, context=None)])))
    assert _by(result)[0]["relation"] is None
    assert result.severity_level == "high"


def test_termination_burst_aggregates_repeats_before_ranking() -> None:
    module = _load("query_termination_events")
    records = [
        _record(
            i,
            "ERROR",
            "canceling statement due to statement timeout",
            "57014",
            query="SELECT pg_sleep(1)",
            application_name="api",
        )
        for i in range(15)
    ]
    result = module.collect(_context(_window(records)))
    data = result.result
    points = [point for series in data["series"] for point in series["points"]]
    assert len(points) == 1
    assert points[0]["value"] == 15
    assert points[0]["tooltip"]["log_time"] == "2026-08-31T10:00:00+00:00"
    assert points[0]["tooltip"]["last_log_time"] == "2026-08-31T10:00:14+00:00"
    assert data["event_count"] == data["displayed_event_count"] == 15
    assert data["omitted_event_count"] == data["omitted_point_count"] == 0


def test_termination_reports_per_minute_and_global_omissions(monkeypatch) -> None:
    module = _load("query_termination_events")
    records = [
        _record(
            i,
            "ERROR",
            "canceling statement due to statement timeout",
            "57014",
            query=f"SELECT pg_sleep({i})",
            application_name="api",
        )
        for i in range(15)
    ]
    result = module.collect(_context(_window(records)))
    data = result.result
    assert data["candidate_point_count"] == data["event_count"] == 15
    assert data["displayed_point_count"] == data["displayed_event_count"] == 10
    assert data["omitted_point_count"] == data["omitted_event_count"] == 5
    assert result.severity_level == "unknown"
    assert "5 groups containing 5 events" in result.issues["summary"]["description"]

    monkeypatch.setattr(module, "CHART_POINT_LIMIT", 3)
    records = [
        replace(
            record,
            log_time=BASE + timedelta(minutes=i),
            last_time=BASE + timedelta(minutes=i),
            repeat_count=2,
        )
        for i, record in enumerate(records[:4])
    ]
    result = module.collect(_context(_window(records)))
    assert result.result["displayed_point_count"] == 3
    assert result.result["omitted_point_count"] == 1
    assert result.result["displayed_event_count"] == 6
    assert result.result["omitted_event_count"] == 2
    assert result.severity_level == "unknown"


def test_termination_keeps_different_query_and_application_groups() -> None:
    module = _load("query_termination_events")
    first = _record(
        1,
        "ERROR",
        "canceling statement due to statement timeout",
        "57014",
        query="SELECT 1",
        application_name="api",
    )
    records = [
        first,
        replace(first, query="SELECT 2"),
        replace(first, application_name="batch"),
        replace(first, user_name="bob"),
    ]
    result = module.collect(_context(_window(records)))
    assert result.result["candidate_point_count"] == 4


def test_resource_separates_parse_bind_and_bare_duration_from_executions() -> None:
    module = _load("query_resource_events")
    messages = [
        "duration: 20.161 ms  statement: SELECT pg_sleep(0.02)",
        "duration: 201.236 ms  execute <unnamed>: SELECT pg_sleep(0.2)",
        'duration: 20.0 ms  plan:\n{"Plan":{"Node Type":"Result"}}',
        "duration: 10.0 ms  parse <unnamed>: SELECT 1",
        "duration: 10.0 ms  bind <unnamed>: SELECT 1",
        "duration: 10.0 ms",
    ]
    records = [_record(i, "LOG", message, "00000") for i, message in enumerate(messages)]
    standalone = module.collect(_context(_window(records[:2])))
    combined = module.collect(_context(_window(records)))
    rows = {row["event_type"]: row for row in _by(combined)}
    assert set(rows) == {"slow_statement", "parse_duration", "bind_duration", "duration_only"}
    assert combined.result["raw_event_count"] == 5  # auto_explain is not an execution
    assert all("query_sample" not in row for row in rows.values())
    assert rows["duration_only"]["query_ref"] is None
    row = rows["slow_statement"]
    assert row == _by(standalone)[0]
    assert row["occurrences"] == 2
    assert row["max_duration_ms"] == 201.236
    assert row["total_duration_ms"] == 221.397


def test_resource_zero_query_id_uses_sql_identity() -> None:
    module = _load("query_resource_events")
    for query_id in (0, None):
        records = [
            _record(
                i, "LOG", f"duration: {duration} ms  statement: {query}", "00000", query_id=query_id
            )
            for i, (duration, query) in enumerate(
                [
                    (30, "SELECT pg_sleep(0.03)"),
                    (40, "SELECT md5('beta')"),
                    (50, "SELECT pg_sleep(0.03)"),
                ]
            )
        ]
        result = module.collect(_context(_window(records)))
        rows = {row["query_id"]: row for row in _by(result)}
        assert len(rows) == 2
        assert rows[query_reference("SELECT pg_sleep(0.03)")]["occurrences"] == 2
        assert rows[query_reference("SELECT pg_sleep(0.03)")]["total_duration_ms"] == 80
        assert rows[query_reference("SELECT md5('beta')")]["total_duration_ms"] == 40
        assert all(row["query_id"] == row["query_ref"] for row in rows.values())


def test_normal_end_of_wal_is_lifecycle_evidence_not_corruption() -> None:
    incidents = _load("system_incidents")
    lifecycle = _load("server_lifecycle")
    message = "invalid record length at 0/5E15058: expected at least 24, got 0"
    for backend in ("startup", None):
        record = _record(1, "LOG", message, "00000", backend_type=backend)
        result = incidents.collect(_context(_window([record])))
        assert result.collection_status == "empty"
        assert result.severity_level == "ok"
        result = lifecycle.collect(_context(_window([record])))
        assert _by(result)[0]["event_type"] == "recovery_wal_end"
        assert result.severity_level == "ok"

    # Keep explicit errors, nonzero lengths and messages outside startup.
    for record in (
        _record(1, "PANIC", message, "XX001", backend_type="startup"),
        _record(1, "LOG", message.replace("got 0", "got 12"), "00000", backend_type="startup"),
        _record(1, "ERROR", message, "00000", backend_type="startup"),
        _record(1, "LOG", message, "00000", backend_type="client backend"),
    ):
        result = incidents.collect(_context(_window([record])))
        assert len(_by(result)) == 1


def test_system_incidents_do_not_classify_application_identifiers_as_incidents() -> None:
    module = _load("system_incidents")
    records = [
        _record(1, message='relation "out of memory" does not exist', sql_state="42P01"),
        _record(2, message='column "could not write" does not exist', sql_state=None),
        _record(3, message="out of memory", sql_state="42P01"),
        _record(4, message="out of memory", sql_state=None),
        _record(5, message="не хватает памяти", sql_state="53200"),
        _record(6, message='could not fsync file "base/1/2": Input/output error', sql_state=None),
        _record(7, message='could not write to file "pg_wal/xlogtemp.12": No space left on device',
                sql_state=None),
    ]
    rows = _by(module.collect(_context(_window(records))))
    assert len(rows) == 4
    assert sorted(row["incident_type"] for row in rows) == [
        "disk_full", "fsync_failure", "out_of_memory", "out_of_memory",
    ]


def test_checkpoint_item_preserves_cap_and_rle_coverage() -> None:
    module = _load("checkpoints")
    records = [
        _record(n, "LOG", "checkpoint starting: time", sql_state=None)
        for n in range(module.EVENT_LIMIT + 1)
    ]
    records[-1] = _record(module.EVENT_LIMIT, "LOG", "checkpoint starting: wal", repeat=3,
                          sql_state=None, count_complete=False)
    result = module.collect(_context(_window(records)))
    assert result.result["matched_series_count"] == module.EVENT_LIMIT + 1
    assert result.result["omitted_series_count"] == 1
    assert result.result["row_limit"] == module.EVENT_LIMIT
    latest = _by(result)[0]
    assert latest["repeat_count"] == 3
    assert latest["count_complete"] is False
    assert latest["last_time"] > latest["log_time"]
    assert "3 checkpoint(s)" in result.issues["summary"]["description"]
    empty = module.collect(_context(_window([])))
    assert empty.result["omitted_series_count"] == 0


def test_explicit_checkpoints_and_sql_fragments_are_not_wal_pressure() -> None:
    module = _load("checkpoints")
    records = [
        _record(1, "LOG", "checkpoint starting: immediate force wait", sql_state=None),
        _record(2, message='relation "checkpoint starting: wal" does not exist'),
    ]
    result = module.collect(_context(_window(records)))
    assert len(_by(result)) == 1
    assert result.severity_level == "ok"
    assert result.result["omitted_series_count"] == 0


def test_checkpoint_item_carries_server_timezone_offset() -> None:
    module = _load("checkpoints")
    window = _window([_record(1, "LOG", "checkpoint starting: time", sql_state=None)])
    result = module.collect(_context(window, inventory={"settings": {"log_utc_offset_seconds": 10800}}))
    assert result.result["log_utc_offset_seconds"] == 10800
    legacy = module.collect(_context(window))
    assert legacy.result["log_utc_offset_seconds"] is None


def test_maintenance_events_without_block_size_qualifies_by_pages_conservatively() -> None:
    module = _load("maintenance_events")
    message = (
        "automatic vacuum of table \"appdb.public.big\": index scans: 1\n"
        "pages: 0 removed, 12000 remain, 10000 scanned (83.33% of total)\n"
        "tuples: 5 removed, 100 remain, 0 are dead but not yet removable\n"
        "buffer usage: 100 hits, 10 misses, 5 dirtied\n"
        "WAL usage: 1 records, 0 full page images, 100 bytes\n"
        "system usage: CPU: user: 0.01 s, system: 0.00 s, elapsed: 0.50 s"
    )
    record = _record(0, "LOG", message.split("\n")[0], sql_state="00000", message_full=message,
                     backend_type="autovacuum worker")
    window = _window([record])
    known = module.collect(SimpleNamespace(server_log=SimpleNamespace(
        window=window, marker={"status": "collected"}, inventory={"settings": {"block_size": 8192}})))
    assert known.collection_status == "empty"  # 10000 pages * 8 KiB = 80 MiB < 128 MiB
    assert known.diagnostics == []
    unknown = module.collect(SimpleNamespace(server_log=SimpleNamespace(
        window=window, marker={"status": "collected"}, inventory={"settings": {"block_size": None}})))
    assert unknown.collection_status == "ok"  # 10000 pages * 32 KiB upper bound qualifies
    assert [d["code"] for d in unknown.diagnostics] == ["block_size_unknown"]
    assert unknown.result["block_size_bytes"] is None
    assert unknown.result["block_size_assumed_upper_bound_bytes"] == 32768
    columns = [column["name"] for column in unknown.result["columns"]]
    row = dict(zip(columns, unknown.result["rows"][0]))
    assert row["processed_pages"] == 10000 and row["processed_bytes"] is None


def test_chart_items_flag_an_unresolvable_log_clock_zone() -> None:
    settings = {"log_timezone": "MSK", "log_utc_offset_seconds": None}
    context = SimpleNamespace(server_log=SimpleNamespace(
        window=_window([_record(0, "ERROR", "canceling statement due to statement timeout", sql_state="57014")]),
        marker={"status": "collected"},
        inventory={"settings": settings, "window_from": None, "collected_to": None},
    ))
    result = _load("query_termination_events").collect(context)
    assert [d["code"] for d in result.diagnostics] == ["log_timezone_unknown"]
    result = _load("auto_explain_plans").collect(context)
    assert [d["code"] for d in result.diagnostics] == ["log_timezone_unknown"]
    settings["log_utc_offset_seconds"] = 10800
    assert _load("query_termination_events").collect(context).diagnostics == []


def test_autovacuum_runs_recognizes_aggressive_vacuum() -> None:
    module = _load("autovacuum_runs")
    records = [
        _record(1, "LOG", 'automatic aggressive vacuum of table "appdb.public.ledger": index scans: 1'),
        _record(2, "LOG", 'automatic vacuum of table "appdb.public.orders": index scans: 0'),
    ]
    rows = _by(module.collect(_context(_window(records))))
    assert [(row["kind"], row["aggressive"], row["relation"]) for row in rows] == [
        ("vacuum", False, "appdb.public.orders"),
        ("vacuum", True, "appdb.public.ledger"),
    ]


def test_maintenance_events_keep_aggressive_vacuum_relation() -> None:
    module = _load("maintenance_events")
    record = _record(
        1,
        "LOG",
        'automatic aggressive vacuum of table "appdb.public.ledger": index scans: 1 '
        "pages: 0 removed, 100 remain, 100 scanned system usage: CPU: user: 0.10 s, "
        "system: 0.00 s, elapsed: 9.00 s",
    )
    rows = _by(module.collect(_context(_window([record]))))
    assert rows[0]["relation"] == "appdb.public.ledger"
    assert rows[0]["kind"] == "autovacuum"
    assert rows[0]["aggressive"] is True


def test_query_resource_events_flag_collector_queries_and_merge_databaseless_records() -> None:
    module = _load("query_resource_events")
    records = [
        _record(
            1,
            "LOG",
            'temporary file: path "base/pgsql_tmp/pgsql_tmp1.0", size 5000000',
            query="/* pg_diag:buffer_cache:metadata */ select 1",
            query_id=11,
        ),
        _record(
            2,
            "LOG",
            'temporary file: path "base/pgsql_tmp/pgsql_tmp2.0", size 100',
            query="select * from big order by 1",
            query_id=22,
        ),
        replace(
            _record(
                3,
                "LOG",
                'temporary file: path "base/pgsql_tmp/pgsql_tmp2.1", size 100',
                query="select * from big order by 1",
                query_id=22,
            ),
            database_name=None,
        ),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    assert len(rows) == 2
    workload, collector = rows
    assert workload["query_id"] == "22"
    assert workload["occurrences"] == 2
    assert workload["database_partial"] is True
    assert workload["collector_generated"] is False
    assert collector["collector_generated"] is True
    assert result.result["collector_generated_event_count"] == 1
    assert "generated by pg_diag itself" in result.issues["summary"]["description"]


def test_query_resource_events_keep_known_databases_apart_and_expose_ambiguity() -> None:
    module = _load("query_resource_events")
    base = _record(1, "LOG", "duration: 20.000 ms  statement: SELECT 1", query_id=5)
    records = [
        replace(base, database_name="appdb"),
        replace(
            _record(2, "LOG", "duration: 30.000 ms  statement: SELECT 1", query_id=5),
            database_name="otherdb",
        ),
        replace(
            _record(3, "LOG", "duration: 40.000 ms  statement: SELECT 1", query_id=5),
            database_name=None,
        ),
    ]
    result = module.collect(_context(_window(records)))
    rows = _by(result)
    # two known databases stay two groups; the database-less record is ambiguous between
    # them and stays visible on its own instead of being attributed to the first database
    assert [(row["database_name"], row["total_duration_ms"], row["database_partial"]) for row in rows] == [
        (None, 40.0, True),
        ("otherdb", 30.0, False),
        ("appdb", 20.0, False),
    ]


def test_deadlock_and_archiver_rows_carry_detail() -> None:
    deadlock = _load("deadlock_events")
    record = replace(
        _record(1, "ERROR", "deadlock detected", sql_state="40P01"),
        detail="Process 10 waits for ShareLock on transaction 5; blocked by process 11.",
    )
    assert _by(deadlock.collect(_context(_window([record]))))[0]["detail"].startswith("Process 10")
    archiver = _load("archiver_failures")
    record = replace(
        _record(2, "LOG", "archive command failed with exit code 1"),
        detail='The failed archive command was: test -f /tmp/flag && exit 1',
    )
    assert _by(archiver.collect(_context(_window([record]))))[0]["detail"].startswith("The failed")


def test_replication_and_lifecycle_recognize_retry_warning_and_lock_file() -> None:
    replication = _load("replication_events")
    rows = _by(
        replication.collect(
            _context(
                _window(
                    [
                        _record(
                            1,
                            "WARNING",
                            'archiving write-ahead log file "000000010000000300000080" failed too many times, will try again later',
                        )
                    ]
                )
            )
        )
    )
    assert rows[0]["event_type"] == "archive_failure"
    lifecycle = _load("server_lifecycle")
    rows = _by(
        lifecycle.collect(
            _context(_window([_record(1, "FATAL", 'lock file "postmaster.pid" already exists')]))
        )
    )
    assert rows[0]["event_type"] == "startup_failure"


def test_top_errors_identity_arrays_honor_item_settings_and_report_omissions() -> None:
    module = _load("top_errors")
    records = [replace(_record(i, user=f"user{i:02d}"), database_name=f"db{i:02d}")
               for i in reversed(range(35))]
    records.append(records[0])  # repeated identities must not consume list slots
    for limit in (30, 3):
        context = _context(_window(records))
        context.source = {"settings": {"distinct_names_limit": limit}}
        result = module.collect(context)
        row = _by(result)[0]
        assert row["distinct_users"] == [f"user{i:02d}" for i in range(limit)]
        assert row["distinct_databases"] == [f"db{i:02d}" for i in range(limit)]
        assert row["occurrences"] == 36
        assert "count_complete" not in row
        assert result.result["omitted_user_name_count"] == 35 - limit
        assert result.result["omitted_database_name_count"] == 35 - limit
        assert f"at most {limit} names" in result.issues["summary"]["description"]


def test_top_errors_missing_identities_and_incomplete_counts() -> None:
    module = _load("top_errors")
    record = replace(_record(1, count_complete=False), user_name=None, database_name=None)
    result = module.collect(_context(_window([record])))
    assert _by(result)[0]["distinct_users"] == []
    assert _by(result)[0]["distinct_databases"] == []
    assert result.result["count_complete"] is False
    assert result.result["distinct_names_limit"] == 30


def test_top_errors_links_every_sql_variant_in_a_fingerprint() -> None:
    records = [_record(i, message="missing table", query_id=0, query=query)
               for i, query in enumerate(("select a", "select b", "select a"))]
    result = _load("top_errors").collect(_context(_window(records)))
    row = _by(result)[0]
    assert row["occurrences"] == 3
    assert row["query_id"] == [query_reference("select a"), query_reference("select b")]
    assert row["query_ref"] == [query_reference("select a"), query_reference("select b")]


def test_grouped_queries_deduplicate_native_ids_across_text_variants() -> None:
    records = [_record(i, message="missing table", query_id=5582924868496553877, query=query)
               for i, query in enumerate((None, "select a", "select b", "select a"))]
    result = _load("top_errors").collect(_context(_window(records)))
    row = _by(result)[0]
    assert row["occurrences"] == 4
    assert row["query_id"] == "5582924868496553877"
    assert row["query_ref"] == row["query_id"]
    resource_records = [replace(record, message="duration: 10 ms statement: SELECT 1")
                        for record in records]
    row = _by(_load("query_resource_events").collect(_context(_window(resource_records))))[0]
    assert row["query_id"] == "5582924868496553877"
    assert row["query_ref"] == row["query_id"]
    assert "query_sample" not in row


def _merge_evidence(records):
    from pg_diag.logscan.phase import _can_merge_client_records, _merge_records
    from pg_diag.logscan.rle import merge_client_series
    return list(merge_client_series(
        records, gap_seconds=60, merge=_merge_records, can_merge=_can_merge_client_records,
    ))


def test_maintenance_keeps_slow_run_after_fast_run_and_real_duplicates():
    records = [_record(i, "LOG", f'automatic vacuum of table "appdb.public.t": elapsed: {s}.00 s',
                       query_id=None, backend_type="autovacuum worker")
               for i, s in enumerate((1, 9, 9))]
    merged = _merge_evidence(records)
    vacuum = _by(_load("autovacuum_runs").collect(_context(_window(merged))))
    assert [(r["elapsed_s"], r["repeat_count"]) for r in vacuum] == [(9.0, 2), (1.0, 1)]
    maintenance = _by(_load("maintenance_events").collect(_context(_window(merged))))
    assert len(maintenance) == 1
    assert maintenance[0]["duration_s"] == 9.0
    assert maintenance[0]["occurrences"] == 2


def test_deadlock_details_and_incident_applications_survive_series_merge():
    deadlocks = [_record(i, message="deadlock detected", sql_state="40P01",
                         query="UPDATE t SET x=1", detail=f"Process {i+10} waits for process {i+20}")
                 for i in (0, 1)]
    result = _load("deadlock_events").collect(_context(_window(_merge_evidence(deadlocks))))
    assert {r["detail"] for r in _by(result)} == {r.detail for r in deadlocks}
    incidents = [_record(i, message="out of memory", sql_state="53200", application_name=app)
                 for i, app in enumerate(("billing", "warehouse"))]
    result = _load("system_incidents").collect(_context(_window(_merge_evidence(incidents))))
    assert {r["application_name"] for r in _by(result)} == {"billing", "warehouse"}


def test_resource_groups_keep_all_users_including_databaseless_events():
    # Preserve the existing query-level group and metrics even with >30 users.
    records = [_duration(i, i + 1, user=f"user{i:02d}") for i in range(35)]
    records.append(replace(_duration(40, 40, user="exiting_user"), database_name=None))
    records.append(replace(_duration(41, 41), user_name=None))
    result = _load("query_resource_events").collect(_context(_window(records)))
    row, = _by(result)
    assert row["distinct_users"] == ["exiting_user"] + [f"user{i:02d}" for i in range(35)]
    assert "user_name" not in row
    assert row["occurrences"] == 37
    assert row["max_duration_ms"] == 41
    assert row["total_duration_ms"] == sum(range(1, 36)) + 40 + 41
    assert row["database_partial"] is True


def test_resource_unknown_users_stay_empty():
    result = _load("query_resource_events").collect(_context(_window([
        replace(_duration(1, 42), user_name=None),
    ])))
    assert _by(result)[0]["distinct_users"] == []


def test_wal_pressure_is_assessed_before_checkpoint_row_limit():
    records = [_record(0, "LOG", "checkpoint starting: wal", repeat=3)]
    records += [_record(i+10, "LOG", "checkpoint starting: time") for i in range(200)]
    result = _load("checkpoints").collect(_context(_window(records)))
    assert len(_by(result)) == 200
    assert all(r["reason"] == "time" for r in _by(result))
    assert result.severity_level == "medium"
    assert result.result["forced_checkpoint_count"] == 3
    assert result.result["matched_event_count"] == 203
    assert result.result["omitted_event_count"] == 3
    assert "3 checkpoint(s)" in result.issues["summary"]["description"]
    assert "3 events omitted" in result.issues["summary"]["description"]


def test_archiver_totals_include_events_outside_row_limit():
    records = [_record(i, "LOG", "archive command failed with exit code 1", repeat=2)
               for i in range(101)]
    result = _load("archiver_failures").collect(_context(_window(records)))
    assert len(_by(result)) == 100
    assert result.result["matched_event_count"] == 202
    assert result.result["displayed_event_count"] == 200
    assert result.result["omitted_event_count"] == 2
    assert "202 failed" in result.issues["summary"]["description"]
    assert "2 events omitted" in result.issues["summary"]["description"]


def test_wraparound_stop_stage_survives_row_limit_and_metrics_stay_separate():
    messages = ['database "appdb" is not accepting commands to avoid wraparound']
    messages += [f'database "appdb" must be vacuumed within {1000-i} transactions'
                 for i in range(100)]
    records = [_record(i, "WARNING", msg) for i, msg in enumerate(messages)]
    result = _load("wraparound_pressure").collect(_context(_window(_merge_evidence(records))))
    assert len(_by(result)) == 100
    assert {r["transactions_left"] for r in _by(result)} == set(range(901, 1001))
    assert result.result["stop_stage_detected"] is True
    assert result.result["matched_event_count"] == 101
    assert result.result["omitted_event_count"] == 1
    assert "refusing commands" in result.issues["summary"]["title"]
