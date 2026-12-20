"""Contracts for PG19 cumulative observations and derived metrics."""

from pathlib import Path

import pytest

from pg_diag.content_loader import load_content
from pg_diag.metric_engine import build_chart_result, build_table_result
from pg_diag.planner import build_plan
from pg_diag.versioning import select_query_variant


def _source(content, metric_id, version=190000):
    metric = content.metrics[metric_id]
    query_id = metric["source_query"]
    variant = select_query_variant(query_id, content.queries[query_id], version).variant
    return metric, variant["semantic_columns"]


def _samples(*rows):
    return [
        {"timestamp": f"2026-10-01T04:00:{i*5:02d}Z", "rows": [row]} for i, row in enumerate(rows)
    ]


def _row(result):
    (row,) = result["rows"]
    return dict(zip((column["name"] for column in result["columns"]), row, strict=True))


def test_lock_items_are_independently_selectable(content_path: Path) -> None:
    content = load_content(content_path)
    ids = [
        "activity_locks.lock_statistics",
        "snapshot_delta_workload.lock_waits_delta",
        "snapshot_charts_db.lock_wait_time_rate",
    ]
    once = build_plan(content, 190000, item_id=ids)
    assert not once.source_jobs
    assert [(i.item_id, i.collection_scope) for i in once.items if i.status == "planned"] == [
        (ids[0], "once")
    ]
    for item_id, scope in zip(ids[1:], ("window_endpoints", "every_snapshot"), strict=True):
        plan = build_plan(content, 190000, mode="snapshots", item_id=item_id)
        (job,) = plan.source_jobs
        assert job.collection_scope == scope
        assert job.status == "planned"
    older = build_plan(content, 180000, mode="snapshots", item_id=ids)
    assert older.items[0].status == "unsupported"
    assert all(j.status == "unsupported" and not j.sql_file for j in older.source_jobs)
    auto = build_plan(content, 190000, item_id="storage_vacuum.autovacuum_queue")
    assert auto.items[0].source_metadata["display"]["default_sort"]["column"] == "score"


def test_lock_rate_and_mean_use_different_denominators(content_path: Path) -> None:
    content = load_content(content_path)
    table, refs = _source(content, "locks.waits_delta")
    chart, chart_refs = _source(content, "locks.wait_time_rate")
    first = dict(
        locktype="tuple", waits=10, wait_time_ms=12_000, fastpath_exceeded=7, stats_reset="a"
    )
    last = dict(first, waits=12, wait_time_ms=25_000)
    samples = _samples(first, last)
    assert _row(build_table_result(table, samples, refs)) == {
        "locktype": "tuple",
        "waits_delta": 2,
        "wait_time_ms_delta": 13_000,
        "mean_wait_ms": 6500,
        "fastpath_exceeded_delta": 0,
    }
    reset = dict(last, waits=15, wait_time_ms=40_000, stats_reset="b")
    result = build_chart_result(chart, _samples(first, last, reset), chart_refs)
    (series,) = result["series"]
    assert series["name"] == "tuple"
    assert [p["value"] for p in series["points"]] == [None, 2600, None]
    assert not build_table_result(table, _samples(first, reset), refs)["rows"]
    fast_only = _samples(first, dict(first, fastpath_exceeded=9))
    row = _row(build_table_result(table, fast_only, refs))
    assert row["fastpath_exceeded_delta"] == 2
    assert row["mean_wait_ms"] is None


def test_fpi_share_uses_bytes_and_same_epoch(content_path: Path) -> None:
    content = load_content(content_path)
    table, refs = _source(content, "wal.activity_delta")
    chart, chart_refs = _source(content, "wal.growth_rate")
    first = dict(
        scope="cluster",
        stats_reset="a",
        wal_bytes=2**55,
        wal_fpi_bytes=2**54,
        wal_fpi=8,
        wal_records=20,
        wal_buffers_full=0,
    )
    last = dict(first, wal_bytes=2**55 + 1001, wal_fpi_bytes=2**54 + 200, wal_fpi=9, wal_records=22)
    samples = _samples(first, last)
    row = _row(build_table_result(table, samples, refs))
    assert row["wal_fpi_bytes_delta"] == 200 and row["wal_fpi_bytes_per_sec"] == 40
    assert row["wal_fpi_pct"] == pytest.approx(20000 / 1001)
    assert _row(build_table_result(table, _samples(first, first), refs))["wal_fpi_pct"] is None
    reset = dict(last, stats_reset="b", wal_bytes=2**56, wal_fpi_bytes=2**55)
    assert not build_table_result(table, _samples(first, reset), refs)["rows"]
    result = build_chart_result(chart, _samples(first, last, reset), chart_refs)
    assert result["chart"]["kind"] == "line"
    assert [[p["value"] for p in s["points"]] for s in result["series"]] == [
        [None, 200.2, None],
        [None, 40, None],
    ]
    _, old_refs = _source(content, "wal.growth_rate", 180000)
    old = build_chart_result(chart, samples, old_refs)
    assert [s["name"] for s in old["series"]] == ["wal bytes (cluster)"]


def test_plan_mix_excludes_unclassified_calls_and_recreated_entries(content_path: Path) -> None:
    content = load_content(content_path)
    table, refs = _source(content, "statements.total_time_delta")
    first = dict(
        dbid=1,
        userid=2,
        query_id="3",
        toplevel=True,
        global_stats_reset="a",
        entry_stats_since="b",
        calls=100,
        total_exec_time_ms=200,
        rows=100,
        generic_plan_calls=80,
        custom_plan_calls=5,
    )
    last = dict(
        first,
        calls=120,
        total_exec_time_ms=260,
        rows=120,
        generic_plan_calls=82,
        custom_plan_calls=6,
    )
    row = _row(build_table_result(table, _samples(first, last), refs))
    assert row["generic_plan_pct"] == pytest.approx(200 / 3)
    assert row["calls_delta"] == 20
    ordinary = dict(first, calls=110)
    assert (
        _row(build_table_result(table, _samples(first, ordinary), refs))["generic_plan_pct"] is None
    )
    for epoch in ("entry_stats_since", "global_stats_reset"):
        assert not build_table_result(table, _samples(first, {**last, epoch: "new"}), refs)["rows"]
    source = content.queries[table["source_query"]]
    variant = select_query_variant(table["source_query"], source, 180000).variant
    result = build_table_result(table, _samples(first, last), refs, variant["column_statuses"])
    assert _row(result)["calls_delta"] == 20
    assert _row(result)["generic_plan_calls_delta"] is None
    assert result["column_statuses"]["generic_plan_pct"]["status"] == "unsupported"
