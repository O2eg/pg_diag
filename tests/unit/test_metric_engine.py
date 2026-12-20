from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pg_diag.artifact_schema import _validate_result
from pg_diag.content_loader import load_content
from pg_diag.errors import ValidationError
from pg_diag.metric_engine import (
    _metric_source_text,
    build_chart_result,
    build_metric_item,
    build_table_result,
    evaluate_metric_table_findings,
)
from pg_diag.planner import PlannedItem
from pg_diag.security import json_safe
from pg_diag.versioning import select_query_variant


NEW_DELTA_METRICS = {
    "statements.kernel_cpu_delta",
    "statements.filesystem_io_delta",
    "statements.cpu_efficiency_delta",
    "statements.context_switches_delta",
    "statements.page_faults_delta",
    "statements.io_attribution_delta",
    "statements.planning_kernel_delta",
    "statements.temp_io_delta",
    "io.activity_delta",
    "checkpoints.checkpointer_delta",
    "wal.activity_delta",
    "objects.table_maintenance_delta",
    "replication.recovery_conflicts_delta",
    "database.session_outcomes_delta",
    "replication.physical_progress_delta",
    "statements.planning_delta",
    "checkpoints.bgwriter_delta",
    "slru.activity_delta",
    "wal.archiver_delta",
    "replication.logical_slot_delta",
    "replication.subscription_errors_delta",
}


@pytest.mark.parametrize(("transform", "expected"), [("delta", 120), ("rate", 4.0)])
def test_chart_intervals_accept_serialized_utc_timestamps(transform: str, expected: float) -> None:
    start = datetime(2026, 9, 5, tzinfo=timezone.utc)
    samples = json_safe([
        {"timestamp": start, "rows": [{"value": 10}]},
        {"timestamp": start + timedelta(seconds=30), "rows": [{"value": 130}]},
    ])
    assert all(sample["timestamp"].endswith("Z") for sample in samples)
    result = build_chart_result(
        {"series": [{"name": "count", "value_ref": "value", "transform": transform}]},
        samples,
        {},
    )
    assert result["series"][0]["points"][-1]["value"] == expected
    assert result["interval_coverage"]["comparable"] == 1


@pytest.mark.parametrize("fraction", ["2", "25", "259", "2591", "25914", "259141"])
def test_rates_accept_postgres_json_fractional_seconds(fraction: str) -> None:
    # PostgreSQL JSON omits trailing zeros, even within a single sampling window.
    result = build_chart_result(
        {"series": [{"name": "count", "value_ref": "value", "transform": "rate"}]},
        [
            {"timestamp": f"2026-12-20T21:57:43.{fraction}+00:00", "rows": [{"value": 1}]},
            {"timestamp": "2026-12-20T21:57:43.280464+00:00", "rows": [{"value": 2}]},
        ],
        {},
    )
    expected_us = 280464 - int(fraction.ljust(6, "0"))
    assert result["interval_coverage"]["comparable"] == 1
    assert result["series"][0]["points"][-1]["value"] == pytest.approx(1_000_000 / expected_us)


@pytest.mark.parametrize("entry", [
    {"name": "rx", "sample_count": 2, "missing_count": -1},
    {"name": "rx", "sample_count": True, "missing_count": 0},
    {"name": "rx", "sample_count": 0, "missing_count": 0},
    {"name": [], "sample_count": 2, "missing_count": 0},
])
def test_invalid_zero_series_metadata_is_rejected(entry: dict) -> None:
    with pytest.raises(ValidationError, match="zero_series"):
        _validate_result("network", {"kind": "chart", "series": [], "zero_series": [entry]}, {})


def test_new_delta_metric_contracts_resolve_all_columns(content_path: Path) -> None:
    content = load_content(content_path)

    for metric_id in sorted(NEW_DELTA_METRICS):
        metric = content.metrics[metric_id]
        source = content.queries[metric["source_query"]]
        selected = select_query_variant(source["title"], source, 180000)
        semantics = selected.variant.get("semantic_columns") or {}
        first_row = {"snapshot_time": "2026-07-12T00:00:00+00:00"}
        last_row = {"snapshot_time": "2026-07-12T00:00:10+00:00"}

        for semantic_name, column_name in (semantics.get("dimensions") or {}).items():
            value = "2026-07-01T00:00:00+00:00" if "reset" in semantic_name or "start" in semantic_name else f"{semantic_name}-1"
            first_row[column_name] = value
            last_row[column_name] = value
        for column_name in (semantics.get("counters") or {}).values():
            first_row[column_name] = 10
            last_row[column_name] = 20

        result = build_table_result(
            metric,
            [
                {"timestamp": first_row["snapshot_time"], "rows": [first_row]},
                {"timestamp": last_row["snapshot_time"], "rows": [last_row]},
            ],
            semantics,
        )

        assert result["row_count"] == 1, metric_id
        assert result["delta_window"]["duration_seconds"] == 10.0, metric_id
        assert [column["name"] for column in result["columns"]] == [
            column["name"] for column in metric["table"]["columns"]
        ], metric_id


def test_delta_table_metric_uses_first_and_last_samples() -> None:
    metric = {
        "table": {
            "key_refs": ["dimensions.database"],
            "sort": {"column": "commits_per_sec", "direction": "desc"},
            "columns": [
                {"name": "datname", "role": "key", "key_index": 0},
                {"name": "commit_delta", "value_ref": "counters.xact_commit", "transform": "delta"},
                {"name": "commits_per_sec", "value_ref": "counters.xact_commit", "transform": "rate"},
            ],
        }
    }
    semantic_columns = {
        "dimensions": {"database": "datname"},
        "counters": {"xact_commit": "xact_commit"},
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"datname": "db", "xact_commit": 10}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"datname": "db", "xact_commit": 30}]},
    ]

    result = build_table_result(metric, samples, semantic_columns)

    assert result["rows"] == [["db", 20.0, 4.0]]


def test_delta_table_ratio_uses_counter_deltas_and_scale() -> None:
    metric = {
        "table": {
            "key_refs": ["dimensions.query_id"],
            "columns": [
                {"name": "query_id", "role": "key", "key_index": 0},
                {
                    "name": "cpu_ms_per_call",
                    "transform": "delta_ratio",
                    "numerator_refs": ["counters.user_cpu", "counters.system_cpu"],
                    "denominator_ref": "counters.calls",
                    "scale": 1000,
                },
            ],
        }
    }
    semantics = {
        "dimensions": {"query_id": "query_id"},
        "counters": {
            "user_cpu": "user_cpu",
            "system_cpu": "system_cpu",
            "calls": "calls",
        },
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"query_id": "1", "user_cpu": 10.0, "system_cpu": 2.0, "calls": 100}],
        },
        {
            "timestamp": "2026-07-05T00:00:10+00:00",
            "rows": [{"query_id": "1", "user_cpu": 11.5, "system_cpu": 2.5, "calls": 110}],
        },
    ]

    result = build_table_result(metric, samples, semantics)

    assert result["rows"] == [["1", 200.0]]


def test_delta_table_ratio_omits_row_when_denominator_has_no_activity() -> None:
    metric = {
        "table": {
            "key_refs": ["query_id"],
            "columns": [
                {"name": "query_id", "role": "key", "key_index": 0},
                {
                    "name": "bytes_per_call",
                    "transform": "delta_ratio",
                    "numerator_ref": "bytes",
                    "denominator_ref": "calls",
                },
            ],
        }
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"query_id": "1", "bytes": 10, "calls": 5}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"query_id": "1", "bytes": 20, "calls": 5}]},
    ]

    result = build_table_result(metric, samples, {})

    assert result["rows"] == []


def test_delta_table_rejects_changed_counter_epoch_even_when_counter_increases() -> None:
    metric = {
        "table": {
            "key_refs": ["dimensions.database_id"],
            "epoch_refs": ["dimensions.stats_reset"],
            "columns": [
                {"name": "datid", "role": "key", "key_index": 0},
                {"name": "delta", "value_ref": "counters.value", "transform": "delta"},
            ],
        }
    }
    semantics = {
        "dimensions": {"database_id": "datid", "stats_reset": "stats_reset"},
        "counters": {"value": "value"},
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"datid": 1, "stats_reset": "2026-07-01", "value": 10}],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [{"datid": 1, "stats_reset": "2026-07-05", "value": 50}],
        },
    ]

    result = build_table_result(metric, samples, semantics)

    assert result["rows"] == []
    assert result["interval_coverage"]["invalid"] == 1
    assert result["interval_coverage"]["counts"] == {"epoch_changed": 1}


def test_delta_table_reports_raw_database_counter_delta_and_rate() -> None:
    metric = {
        "table": {
            "key_refs": ["database"],
            "columns": [
                {"name": "database", "role": "key", "key_index": 0},
                {"name": "delta", "value_ref": "commits", "transform": "delta"},
                {"name": "rate", "value_ref": "commits", "transform": "rate"},
            ],
        }
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"database": "db", "commits": 10}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"database": "db", "commits": 20}]},
    ]

    result = build_table_result(metric, samples, {})

    assert result["rows"] == [["db", 10.0, 2.0]]


def test_delta_table_preserves_exact_integer_beyond_json_safe_range() -> None:
    metric = {
        "table": {
            "key_refs": ["name"],
            "columns": [
                {"name": "name", "role": "key", "key_index": 0},
                {"name": "value_delta", "value_ref": "value", "transform": "delta"},
            ],
        }
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"name": "x", "value": 9007199254740993}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"name": "x", "value": 9007199254740995}]},
    ]

    result = build_table_result(metric, samples, {})

    assert result["rows"] == [["x", 2]]


def test_delta_table_propagates_optional_source_column_status() -> None:
    metric = {
        "table": {
            "drop_zero_rows": False,
            "key_refs": ["dimensions.subscription_id"],
            "columns": [
                {"name": "subid", "role": "key", "key_index": 0},
                {"name": "apply_delta", "value_ref": "counters.apply", "transform": "delta"},
                {"name": "conflict_delta", "value_ref": "counters.conflict", "transform": "delta"},
            ],
        }
    }
    semantics = {
        "dimensions": {"subscription_id": "subid"},
        "counters": {"apply": "apply_count", "conflict": "conflict_count"},
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"subid": 1, "apply_count": 10, "conflict_count": None}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"subid": 1, "apply_count": 12, "conflict_count": None}]},
    ]
    status = {
        "conflict_count": {
            "status": "unsupported",
            "reason": "Conflict counters are available from PostgreSQL 18",
        }
    }

    result = build_table_result(metric, samples, semantics, status)

    assert result["rows"] == [[1, 2, None]]
    assert result["column_statuses"] == {
        "conflict_delta": status["conflict_count"]
    }
    assert result["interval_coverage"]["counts"] == {"ok": 1}


def test_delta_table_keeps_row_when_optional_counter_is_null() -> None:
    metric = {
        "table": {
            "key_refs": ["name"],
            "columns": [
                {"name": "name", "role": "key", "key_index": 0},
                {
                    "name": "optional_delta",
                    "value_ref": "optional_value",
                    "transform": "delta",
                    "optional": True,
                },
                {"name": "required_delta", "value_ref": "required_value", "transform": "delta"},
            ],
        }
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"name": "x", "optional_value": None, "required_value": 10}],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [{"name": "x", "optional_value": None, "required_value": 12}],
        },
    ]

    result = build_table_result(metric, samples, {})

    assert result["rows"] == [["x", None, 2]]
    assert result["interval_coverage"]["counts"] == {"ok": 1}


def test_chart_rate_uses_raw_database_counter_delta() -> None:
    metric = {
        "partition_by": ["dimensions.database"],
        "series": [
            {
                "name": "commits",
                "value_ref": "counters.xact_commit",
                "transform": "rate",
                "unit": "tx/s",
            }
        ],
        "chart": {"kind": "area", "unit": "tx/s"},
    }
    semantics = {
        "dimensions": {"database": "datname"},
        "counters": {"xact_commit": "xact_commit"},
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"datname": "db", "xact_commit": 10}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"datname": "db", "xact_commit": 16}]},
        {"timestamp": "2026-07-05T00:00:10+00:00", "rows": [{"datname": "db", "xact_commit": 17}]},
    ]

    result = build_chart_result(metric, samples, semantics)

    assert result["series"][0]["points"] == [
        {"t": "2026-07-05T00:00:00+00:00", "value": None},
        {"t": "2026-07-05T00:00:05+00:00", "value": 1.2},
        {"t": "2026-07-05T00:00:10+00:00", "value": 0.2},
    ]


def test_optional_chart_series_omits_null_counter_intervals_without_warning() -> None:
    metric = {
        "series": [
            {
                "name": "optional read",
                "value_ref": "read_bytes",
                "transform": "rate",
                "optional": True,
                "unit": "bytes/s",
            },
            {
                "name": "write",
                "value_ref": "write_bytes",
                "transform": "rate",
                "unit": "bytes/s",
            },
        ],
        "chart": {"kind": "stacked_area", "unit": "bytes/s"},
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"read_bytes": None, "write_bytes": 100}],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [{"read_bytes": None, "write_bytes": 150}],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert result["series"] == [
        {
            "name": "write",
            "unit": "bytes/s",
            "color": None,
            "points": [
                {"t": "2026-07-05T00:00:00+00:00", "value": None},
                {"t": "2026-07-05T00:00:05+00:00", "value": 10.0},
            ],
        },
    ]
    assert result["interval_coverage"] == {
        "total": 1,
        "comparable": 1,
        "unmatched": 0,
        "invalid": 0,
        "counts": {"ok": 1},
    }


def test_network_charts_preserve_hidden_zero_and_missing_evidence(content_path: Path) -> None:
    content = load_content(content_path)
    for metric_id, counter in [("os.network_errors", "errors"), ("os.network_drops", "dropped")]:
        metric = content.metrics[metric_id]
        samples = [
            {"timestamp": f"2026-09-05T00:00:0{n}Z", "rows": [
                {"interface": "eth0", f"rx_{counter}_per_sec": 0, f"tx_{counter}_per_sec": None},
                {"interface": "eth1", f"rx_{counter}_per_sec": 12.5, f"tx_{counter}_per_sec": 0},
            ]} for n in range(3)
        ]
        result = build_chart_result(metric, samples, {})
        assert len(result["zero_series"]) == 2
        assert all(s["sample_count"] == 3 and s["missing_count"] == 0 for s in result["zero_series"])
        assert len(result["series"]) == 2  # real errors and the required unknown TX series
        assert all(s["unit"] == "packets/s" for s in result["series"])
        assert {tuple(p["value"] for p in s["points"]) for s in result["series"]} == {
            (12.5, 12.5, 12.5), (None, None, None),
        }
        result = build_chart_result(metric, [{"timestamp": "2026-09-05T00:00:00Z", "rows": []}], {})
        assert "zero_series" not in result


def test_chart_omits_series_when_every_observed_datapoint_is_zero() -> None:
    metric = {
        "partition_by": ["state"],
        "series": [
            {
                "name_from_ref": "state",
                "value_ref": "sessions",
                "transform": "gauge",
                "unit": "sessions",
            }
        ],
        "chart": {"kind": "stacked_area", "unit": "sessions"},
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"state": "active", "sessions": 0},
                {"state": "idle", "sessions": 2},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [
                {"state": "active", "sessions": 0},
                {"state": "idle", "sessions": 3},
            ],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert [series["name"] for series in result["series"]] == ["idle"]
    assert [point["value"] for point in result["series"][0]["points"]] == [2, 3]


def test_metric_table_evaluation_builds_summary_for_matching_rows() -> None:
    result = {
        "kind": "table",
        "columns": [{"name": "seq_scans_per_sec"}, {"name": "seq_tup_read_per_sec"}],
        "rows": [[12.0, 15000.0], [1.0, 100.0]],
    }
    evaluation = {
        "summary_title": "Sequential scans require review",
        "recommendation": "Inspect representative plans.",
        "rules": [
            {
                "severity": "medium",
                "reason": "Sustained sequential scans",
                "all": [
                    {"column": "seq_scans_per_sec", "operator": "gte", "value": 10},
                    {"column": "seq_tup_read_per_sec", "operator": "gte", "value": 10000},
                ],
            }
        ],
    }

    severity, issues = evaluate_metric_table_findings(result, evaluation)

    assert severity == "medium"
    assert issues["summary"]["title"] == "Sequential scans require review"
    assert "Sustained sequential scans" in issues["summary"]["description"]


def test_window_endpoint_metric_source_header_names_endpoint_collection() -> None:
    source = _metric_source_text(
        {
            "title": "SQL WAL Delta",
            "source_query": "metrics.statements_wal_delta",
            "requires_collection": "window_endpoints",
            "table": {"mode": "first_last_delta", "limit": 50},
        },
        "select 1",
        "sql",
    )

    assert "-- requires_collection: window_endpoints" in source
    assert "-- window endpoint source follows" in source
    assert "sampled SQL source follows" not in source


def test_delta_table_metric_uses_row_snapshot_time_for_rate_interval() -> None:
    metric = {
        "table": {
            "key_refs": ["dimensions.database"],
            "columns": [
                {"name": "datname", "role": "key", "key_index": 0},
                {"name": "commits_per_sec", "value_ref": "counters.xact_commit", "transform": "rate"},
            ],
        }
    }
    semantic_columns = {
        "dimensions": {"database": "datname"},
        "counters": {"xact_commit": "xact_commit"},
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"snapshot_time": "2026-07-05T00:00:05+00:00", "datname": "db", "xact_commit": 10}],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [{"snapshot_time": "2026-07-05T00:00:15+00:00", "datname": "db", "xact_commit": 30}],
        },
    ]

    result = build_table_result(metric, samples, semantic_columns)

    assert result["rows"] == [["db", 2.0]]


def test_delta_table_omits_unknown_deltas_and_reports_compact_coverage() -> None:
    metric = {
        "table": {
            "key_refs": ["name"],
            "columns": [
                {"name": "name", "role": "key", "key_index": 0},
                {"name": "delta", "value_ref": "counter", "transform": "delta"},
            ],
        }
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"name": "valid", "counter": 10},
                {"name": "decreased", "counter": 100},
                {"name": "left_limit", "counter": 5},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [
                {"name": "valid", "counter": 30},
                {"name": "decreased", "counter": 1},
                {"name": "entered_limit", "counter": 7},
            ],
        },
    ]

    result = build_table_result(metric, samples, {})

    assert result["rows"] == [["valid", 20.0]]
    assert result["interval_coverage"] == {
        "total": 4,
        "comparable": 1,
        "unmatched": 2,
        "invalid": 1,
        "counts": {
            "ok": 1,
            "missing_start": 1,
            "missing_end": 1,
            "counter_decrease": 1,
        },
    }
    assert result["delta_window"] == {
        "start_time": "2026-07-05T00:00:00+00:00",
        "finish_time": "2026-07-05T00:00:05+00:00",
        "duration_seconds": 5.0,
    }


def test_sample_sum_table_metric_aggregates_all_samples() -> None:
    metric = {
        "table": {
            "mode": "sample_sum",
            "key_refs": ["wait_event"],
            "sort": {"column": "sampled_session_points", "direction": "desc"},
            "columns": [
                {"name": "wait_event", "role": "key", "key_index": 0},
                {"name": "samples_seen", "transform": "sample_count"},
                {"name": "sampled_session_points", "value_ref": "sessions", "transform": "sum"},
                {"name": "max_sessions", "value_ref": "sessions", "transform": "max"},
            ],
        }
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"wait_event": "CPU", "sessions": 2}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"wait_event": "CPU", "sessions": 3}]},
    ]

    result = build_table_result(metric, samples, {})

    assert result["rows"] == [["CPU", 2, 5.0, 3.0]]


def test_sample_sum_table_preserves_unknown_aggregates_as_null() -> None:
    metric = {
        "table": {
            "mode": "sample_sum",
            "key_refs": ["pid"],
            "drop_zero_rows": False,
            "columns": [
                {"name": "pid", "role": "key", "key_index": 0},
                {"name": "io_access", "ref": "io_access", "transform": "last"},
                {"name": "avg_read", "value_ref": "read", "transform": "avg"},
                {"name": "sum_read", "value_ref": "read", "transform": "sum"},
                {"name": "max_read", "value_ref": "read", "transform": "max"},
            ],
        }
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"pid": 101, "io_access": False, "read": None}],
        }
    ]

    result = build_table_result(metric, samples, {})

    assert result["rows"] == [[101, False, None, None, None]]


@pytest.mark.parametrize("mode", ["first_last", "interval"])
@pytest.mark.parametrize("operation", ["sum", "ratio"])
@pytest.mark.parametrize(("start", "end", "reason"), [
    ("old", "new", "epoch_changed"),
    (None, "new", "invalid_value"),
])
def test_top_n_skips_reset_before_ranking_regrown_counters(mode, operation, start, end, reason):
    metric = {
        "epoch_refs": ["dimensions.counter_epoch"],
        "top_n": {
            "mode": mode, "operation": operation, "limit": 1,
            "key_refs": ["name"], "label_refs": ["name"],
            "value_refs": ["rows"], "denominator_ref": "calls",
        },
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00Z", "rows": [
            {"name": "reset", "rows": 100, "calls": 1, "stamp": start},
            {"name": "steady", "rows": 5, "calls": 1, "stamp": None},
        ]},
        {"timestamp": "2026-07-05T00:00:05Z", "rows": [
            {"name": "reset", "rows": 200, "calls": 2, "stamp": end},
            {"name": "steady", "rows": 15, "calls": 3, "stamp": None},
        ]},
    ]
    result = build_chart_result(metric, samples, {"dimensions": {"counter_epoch": "stamp"}})
    assert result["interval_coverage"]["counts"] == {"ok": 1, reason: 1}
    [series] = result["series"]
    assert series["name"] == "steady"
    assert series["points"][0]["value"] == (5 if operation == "ratio" else 2)


def test_top_n_interval_chart_joins_adjacent_snapshots_in_memory() -> None:
    metric = {
        "chart": {"kind": "stacked_column", "unit": "rows/s"},
        "top_n": {
            "mode": "interval",
            "limit": 1,
            "key_refs": ["schema", "table"],
            "label_refs": ["schema", "table"],
            "value_refs": ["inserts", "updates"],
            "transform": "rate",
            "unit": "rows/s",
        },
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"schema": "public", "table": "small", "inserts": 10, "updates": 10},
                {"schema": "public", "table": "hot", "inserts": 100, "updates": 100},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [
                {"schema": "public", "table": "small", "inserts": 15, "updates": 15},
                {"schema": "public", "table": "hot", "inserts": 160, "updates": 140},
            ],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert result["chart"]["kind"] == "stacked_column"
    assert result["series"] == [
        {
            "name": "public.hot",
            "unit": "rows/s",
            "points": [{"t": "2026-07-05T00:00:05+00:00", "value": 20.0}],
        }
    ]


def test_top_n_interval_allows_different_limited_row_sets() -> None:
    metric = {
        "chart": {"kind": "stacked_column", "unit": "rows/s"},
        "top_n": {
            "mode": "interval",
            "limit": 10,
            "key_refs": ["table"],
            "label_refs": ["table"],
            "value_ref": "inserts",
            "transform": "rate",
            "unit": "rows/s",
        },
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"table": "left_limit", "inserts": 10},
                {"table": "shared", "inserts": 20},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [
                {"table": "shared", "inserts": 30},
                {"table": "entered_limit", "inserts": 40},
            ],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert result["series"] == [
        {
            "name": "shared",
            "unit": "rows/s",
            "points": [{"t": "2026-07-05T00:00:05+00:00", "value": 2.0}],
        }
    ]
    assert result["interval_coverage"] == {
        "total": 3,
        "comparable": 1,
        "unmatched": 2,
        "invalid": 0,
        "counts": {"ok": 1, "missing_start": 1, "missing_end": 1},
    }


def test_wait_profile_keeps_databases_separate(content_path: Path) -> None:
    content = load_content(content_path)
    metric = content.metrics["activity.wait_sample_profile"]
    source = content.queries[metric["source_query"]]
    semantics = select_query_variant(source["title"], source, 180000).variant["semantic_columns"]
    samples = [
        {
            "timestamp": timestamp,
            "rows": [
                {"datname": database, "wait_event_type": "Client",
                 "wait_event": "WalSenderWaitForWal", "query_id": None, "sessions": 1}
                for database in ("app_01", "workload_trace")
            ],
        }
        for timestamp in ("2026-09-05T19:45:04Z", "2026-09-05T19:45:09Z")
    ]
    result = build_chart_result(metric, samples, semantics)
    assert {series["name"] for series in result["series"]} == {
        "Client.WalSenderWaitForWal.app_01", "Client.WalSenderWaitForWal.workload_trace",
    }
    assert all(series["points"] == [{"t": samples[1]["timestamp"], "value": 1.0}]
               for series in result["series"])


def test_metric_item_warns_for_invalid_delta_but_not_limited_row_churn() -> None:
    planned = PlannedItem(
        item_id="snapshot_charts_db.tables_top_insert_rate",
        section_id="snapshot_charts_db",
        item_key="tables_top_insert_rate",
        title="Top Tables By Insert Rate",
        source_kind="metric",
        status="planned",
        source_id="objects.tables_top_insert_rate",
    )
    metric = {
        "title": "Top Tables By Insert Rate",
        "source_query": "metrics.objects_tables_top_insert_rate",
        "requires_collection": "every_snapshot",
        "chart": {"kind": "stacked_column", "unit": "rows/s"},
        "top_n": {
            "mode": "interval",
            "limit": 10,
            "key_refs": ["table"],
            "label_refs": ["table"],
            "value_ref": "inserts",
            "transform": "rate",
        },
    }
    source_item_id = "__metric_sources.tables_top_insert_rate"

    def snapshot(timestamp: str, rows: list[list[object]]) -> dict:
        return {
            "timestamp": timestamp,
            "items": {
                source_item_id: {
                    "collection_status": "ok",
                    "result": {
                        "kind": "table",
                        "columns": [{"name": "table"}, {"name": "inserts"}],
                        "rows": rows,
                    },
                }
            },
        }

    common_args = {
        "planned": planned,
        "metric": metric,
        "sampler_samples": {},
        "source_item_by_query": {metric["source_query"]: source_item_id},
        "source_metadata_by_item": {
            source_item_id: {"source_text": "select limited counters", "source_language": "sql"}
        },
    }
    churn_item = build_metric_item(
        db_snapshots=[
            snapshot("2026-07-05T00:00:00+00:00", [["left", 10], ["shared", 20]]),
            snapshot("2026-07-05T00:00:05+00:00", [["shared", 30], ["entered", 40]]),
        ],
        **common_args,
    )

    assert churn_item["collection_status"] == "ok"
    assert churn_item["reason"] is None
    assert churn_item["diagnostics"] == []
    assert churn_item["result"]["interval_coverage"]["unmatched"] == 2

    invalid_item = build_metric_item(
        db_snapshots=[
            snapshot("2026-07-05T00:00:00+00:00", [["shared", 100]]),
            snapshot("2026-07-05T00:00:05+00:00", [["shared", 1]]),
        ],
        **common_args,
    )

    assert invalid_item["collection_status"] == "empty"
    assert "could not be calculated" in invalid_item["reason"]
    assert invalid_item["diagnostics"][0]["code"] == "metric_interval_coverage"


def test_stacked_column_top_n_orders_largest_series_for_top_stack_position() -> None:
    metric = {
        "chart": {"kind": "stacked_column", "unit": "rows/s"},
        "top_n": {
            "mode": "interval",
            "limit": 2,
            "key_refs": ["schema", "table"],
            "label_refs": ["schema", "table"],
            "value_ref": "inserts",
            "transform": "rate",
            "unit": "rows/s",
        },
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"schema": "public", "table": "small", "inserts": 10},
                {"schema": "public", "table": "hot", "inserts": 100},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [
                {"schema": "public", "table": "small", "inserts": 15},
                {"schema": "public", "table": "hot", "inserts": 160},
            ],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert [series["name"] for series in result["series"]] == ["public.small", "public.hot"]
    assert [series["points"][0]["value"] for series in result["series"]] == [1.0, 12.0]


def test_top_n_interval_uses_row_snapshot_time_for_point_and_rate_interval() -> None:
    metric = {
        "chart": {"kind": "stacked_column", "unit": "rows/s"},
        "top_n": {
            "mode": "interval",
            "limit": 1,
            "key_refs": ["table"],
            "label_refs": ["table"],
            "value_ref": "inserts",
            "transform": "rate",
            "unit": "rows/s",
        },
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"snapshot_time": "2026-07-05T00:00:00+00:00", "table": "cold", "inserts": 1},
                {"snapshot_time": "2026-07-05T00:00:05+00:00", "table": "hot", "inserts": 100},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [
                {"snapshot_time": "2026-07-05T00:00:05+00:00", "table": "cold", "inserts": 2},
                {"snapshot_time": "2026-07-05T00:00:15+00:00", "table": "hot", "inserts": 200},
            ],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert result["series"] == [
        {
            "name": "hot",
            "unit": "rows/s",
            "points": [{"t": "2026-07-05T00:00:15+00:00", "value": 10.0}],
        }
    ]


def test_chart_prefers_row_snapshot_time_over_wrapper_time() -> None:
    metric = {
        "chart": {"kind": "line", "unit": "tx/s"},
        "series": [{"name": "commits", "value_ref": "xact_commit", "transform": "rate", "unit": "tx/s"}],
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"snapshot_time": "2026-07-05T00:00:01+00:00", "xact_commit": 10}],
        },
        {
            "timestamp": "2026-07-05T00:00:10+00:00",
            "rows": [{"snapshot_time": "2026-07-05T00:00:06+00:00", "xact_commit": 30}],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert result["series"] == [
        {
            "name": "commits",
            "unit": "tx/s",
            "color": None,
            "points": [
                {"t": "2026-07-05T00:00:01+00:00", "value": None},
                {"t": "2026-07-05T00:00:06+00:00", "value": 4.0},
            ],
        }
    ]


def test_chart_counter_decrease_is_a_gap_with_invalid_coverage() -> None:
    metric = {
        "chart": {"kind": "line", "unit": "tx/s"},
        "series": [
            {"name": "commits", "value_ref": "xact_commit", "transform": "rate"}
        ],
    }
    samples = [
        {"timestamp": "2026-07-05T00:00:00+00:00", "rows": [{"xact_commit": 100}]},
        {"timestamp": "2026-07-05T00:00:05+00:00", "rows": [{"xact_commit": 5}]},
    ]

    result = build_chart_result(metric, samples, {})

    assert result["series"][0]["points"][-1]["value"] is None
    assert result["interval_coverage"] == {
        "total": 1,
        "comparable": 0,
        "unmatched": 0,
        "invalid": 1,
        "counts": {"counter_decrease": 1},
    }


def test_chart_epoch_change_is_a_gap_even_when_counter_increases() -> None:
    metric = {
        "epoch_refs": ["dimensions.stats_since"],
        "chart": {"kind": "line", "unit": "CPU-s/s"},
        "series": [
            {"name": "user CPU", "value_ref": "counters.cpu", "transform": "rate"}
        ],
    }
    semantics = {
        "dimensions": {"stats_since": "stats_since"},
        "counters": {"cpu": "cpu"},
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"stats_since": "2026-07-01T00:00:00+00:00", "cpu": 10}],
        },
        {
            "timestamp": "2026-07-05T00:00:05+00:00",
            "rows": [{"stats_since": "2026-07-05T00:00:01+00:00", "cpu": 20}],
        },
    ]

    result = build_chart_result(metric, samples, semantics)

    assert result["series"][0]["points"][-1]["value"] is None
    assert result["interval_coverage"]["counts"] == {"epoch_changed": 1}


def test_top_n_first_last_ratio_chart_uses_counter_deltas() -> None:
    metric = {
        "chart": {"kind": "bar", "unit": "ratio"},
        "top_n": {
            "mode": "first_last",
            "operation": "ratio",
            "limit": 1,
            "key_refs": ["index"],
            "label_refs": ["index"],
            "numerator_refs": ["idx_tup_read"],
            "denominator_ref": "idx_scan",
            "series_name": "reads / scan",
            "unit": "ratio",
        },
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"snapshot_time": "2026-07-05T00:00:01+00:00", "index": "idx_a", "idx_tup_read": 100, "idx_scan": 10},
                {"snapshot_time": "2026-07-05T00:00:01+00:00", "index": "idx_b", "idx_tup_read": 100, "idx_scan": 10},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:10+00:00",
            "rows": [
                {"snapshot_time": "2026-07-05T00:00:06+00:00", "index": "idx_a", "idx_tup_read": 160, "idx_scan": 20},
                {"snapshot_time": "2026-07-05T00:00:06+00:00", "index": "idx_b", "idx_tup_read": 200, "idx_scan": 30},
            ],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert result["chart"]["x_type"] == "datetime"
    assert result["series"] == [
        {
            "name": "idx_a",
            "unit": "ratio",
            "points": [{"t": "2026-07-05T00:00:06+00:00", "value": 6.0}],
        }
    ]


def test_top_n_interval_ratio_chart_uses_snapshot_time_per_interval() -> None:
    metric = {
        "chart": {"kind": "stacked_column", "unit": "ratio"},
        "top_n": {
            "mode": "interval",
            "operation": "ratio",
            "limit": 1,
            "key_refs": ["index"],
            "label_refs": ["index"],
            "numerator_refs": ["idx_tup_read"],
            "denominator_ref": "idx_scan",
            "unit": "ratio",
        },
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {"snapshot_time": "2026-07-05T00:00:01+00:00", "index": "idx_a", "idx_tup_read": 100, "idx_scan": 10},
                {"snapshot_time": "2026-07-05T00:00:01+00:00", "index": "idx_b", "idx_tup_read": 100, "idx_scan": 10},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:10+00:00",
            "rows": [
                {"snapshot_time": "2026-07-05T00:00:06+00:00", "index": "idx_a", "idx_tup_read": 160, "idx_scan": 20},
                {"snapshot_time": "2026-07-05T00:00:06+00:00", "index": "idx_b", "idx_tup_read": 150, "idx_scan": 20},
            ],
        },
        {
            "timestamp": "2026-07-05T00:00:20+00:00",
            "rows": [
                {"snapshot_time": "2026-07-05T00:00:11+00:00", "index": "idx_a", "idx_tup_read": 170, "idx_scan": 22},
                {"snapshot_time": "2026-07-05T00:00:11+00:00", "index": "idx_b", "idx_tup_read": 230, "idx_scan": 30},
            ],
        },
    ]

    result = build_chart_result(metric, samples, {})

    assert result["chart"]["kind"] == "stacked_column"
    assert result["chart"]["x_type"] == "datetime"
    assert result["series"] == [
        {
            "name": "idx_a",
            "unit": "ratio",
            "points": [{"t": "2026-07-05T00:00:06+00:00", "value": 6.0}],
        },
        {
            "name": "idx_b",
            "unit": "ratio",
            "points": [{"t": "2026-07-05T00:00:11+00:00", "value": 8.0}],
        },
    ]


def test_metric_item_inherits_sql_source_text_from_source_query() -> None:
    planned = PlannedItem(
        item_id="snapshot_charts_db.database_transaction_rate",
        section_id="snapshot_charts_db",
        item_key="database_transaction_rate",
        title="Database Transaction Rate",
        source_kind="metric",
        status="planned",
        source_id="database.transaction_rate",
        source_metadata={"metric_id": "database.transaction_rate"},
    )
    metric = {
        "title": "Database Transaction Rate",
        "source_query": "metrics.database_transaction_rate",
        "series": [{"name": "commits", "value_ref": "counters.xact_commit", "transform": "rate"}],
    }

    item = build_metric_item(
        planned,
        metric,
        db_snapshots=[],
        sampler_samples={},
        source_item_by_query={"metrics.database_transaction_rate": "__metric_sources.metrics_database_transaction_rate"},
        source_metadata_by_item={
            "__metric_sources.metrics_database_transaction_rate": {
                "source_text": "select xact_commit from pg_stat_database",
                "source_language": "sql",
                "semantic_columns": {"counters": {"xact_commit": "xact_commit"}},
            }
        },
    )

    assert item["source_metadata"]["source_language"] == "sql"
    assert "-- pg_diag metric: Database Transaction Rate" in item["source_metadata"]["source_text"]
    assert "-- source_query: metrics.database_transaction_rate" in item["source_metadata"]["source_text"]
    assert "select xact_commit from pg_stat_database" in item["source_metadata"]["source_text"]


def test_chart_can_preserve_configured_series_order() -> None:
    metric = {
        "chart": {"kind": "stacked_area", "unit": "bytes", "series_order": "configured"},
        "series": [
            {
                "name": "Application memory",
                "value_ref": "application_bytes",
                "transform": "gauge",
                "unit": "bytes",
                "color": "#00cc00",
            },
            {"name": "Free", "value_ref": "free_bytes", "transform": "gauge", "unit": "bytes"},
            {"name": "Buffers", "value_ref": "buffers_bytes", "transform": "gauge", "unit": "bytes"},
        ],
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [{"application_bytes": 300, "free_bytes": 100, "buffers_bytes": 50}],
        }
    ]

    result = build_chart_result(metric, samples, {})

    assert [series["name"] for series in result["series"]] == ["Application memory", "Free", "Buffers"]
    assert result["series"][0]["color"] == "#00cc00"


def test_gauge_difference_preserves_signed_changes_and_sparse_membership() -> None:
    metric = {
        "partition_by": ["dimensions.relation"],
        "series": [
            {
                "name_from_ref": "dimensions.relation",
                "value_ref": "gauges.cached_blocks",
                "transform": "difference",
                "unit": "blocks",
            }
        ],
        "chart": {"kind": "stacked_column", "unit": "blocks"},
    }
    semantics = {
        "dimensions": {"relation": "relation_name"},
        "gauges": {"cached_blocks": "cached_blocks"},
    }
    samples = [
        {
            "timestamp": "2026-07-13T00:00:00+00:00",
            "rows": [
                {"relation_name": "public.growing", "cached_blocks": 10},
                {"relation_name": "public.shrinking", "cached_blocks": 20},
                {"relation_name": "public.disappears", "cached_blocks": 5},
            ],
        },
        {
            "timestamp": "2026-07-13T00:00:05+00:00",
            "rows": [
                {"relation_name": "public.growing", "cached_blocks": 17},
                {"relation_name": "public.shrinking", "cached_blocks": 12},
            ],
        },
    ]

    result = build_chart_result(metric, samples, semantics)
    series = {item["name"]: item["points"] for item in result["series"]}

    assert series["public.growing"][-1]["value"] == 7
    assert series["public.shrinking"][-1]["value"] == -8
    assert series["public.disappears"][-1]["value"] is None


def test_metric_item_propagates_missing_pg_buffercache_as_error() -> None:
    source_item_id = "__metric_sources.buffer_cache_utilization"
    planned = PlannedItem(
        item_id="buffer_cache.utilization",
        section_id="buffer_cache",
        item_key="utilization",
        title="Buffer Cache Utilization",
        source_kind="metric",
        status="planned",
        source_id="buffer_cache.utilization",
        source_metadata={"metric_id": "buffer_cache.utilization"},
    )
    metric = {
        "source_query": "buffer_cache.utilization",
        "series": [{"name": "used", "value_ref": "gauges.used_blocks"}],
        "chart": {"kind": "stacked_area", "unit": "blocks"},
    }
    source_error = {
        "collection_status": "error",
        "reason": 'relation "public.pg_buffercache" does not exist',
        "result": {"kind": "table", "columns": [], "rows": [], "row_count": 0},
    }

    item = build_metric_item(
        planned,
        metric,
        db_snapshots=[
            {
                "timestamp": "2026-07-13T00:00:00+00:00",
                "items": {source_item_id: source_error},
            }
        ],
        sampler_samples={},
        source_item_by_query={"buffer_cache.utilization": source_item_id},
        source_metadata_by_item={
            source_item_id: {
                "semantic_columns": {"gauges": {"used_blocks": "used_blocks"}},
                "source_text": "select * from public.pg_buffercache",
                "source_language": "sql",
            }
        },
    )

    assert item["collection_status"] == "error"
    assert item["reason"] == 'relation "public.pg_buffercache" does not exist'
    assert item["result"]["kind"] == "chart"


def test_cpu_utilization_stacked_chart_omits_total_series() -> None:
    metric = {
        "chart": {"kind": "stacked_area", "unit": "%", "series_order": "configured"},
        "series": [
            {"name": "user", "value_ref": "user_pct", "transform": "gauge", "unit": "%", "color": "#00cc00"},
            {"name": "system", "value_ref": "system_pct", "transform": "gauge", "unit": "%", "color": "#ff0000"},
            {"name": "iowait", "value_ref": "iowait_pct", "transform": "gauge", "unit": "%", "color": "#ffcc00"},
            {"name": "steal", "value_ref": "steal_pct", "transform": "gauge", "unit": "%", "color": "#ff6600"},
            {"name": "idle", "value_ref": "idle_pct", "transform": "gauge", "unit": "%", "color": "#9aa0a6"},
        ],
    }
    samples = [
        {
            "timestamp": "2026-07-05T00:00:00+00:00",
            "rows": [
                {
                    "user_pct": 10.0,
                    "system_pct": 3.0,
                    "iowait_pct": 1.0,
                    "steal_pct": 0.5,
                    "idle_pct": 85.5,
                    "util_pct": 13.5,
                }
            ],
        }
    ]

    result = build_chart_result(metric, samples, {})

    assert result["chart"]["kind"] == "stacked_area"
    assert [series["name"] for series in result["series"]] == ["user", "system", "iowait", "steal", "idle"]
    assert [series["color"] for series in result["series"]] == [
        "#00cc00",
        "#ff0000",
        "#ffcc00",
        "#ff6600",
        "#9aa0a6",
    ]


def test_sampler_metric_item_embeds_bash_source_text() -> None:
    planned = PlannedItem(
        item_id="snapshot_charts_os.os_cpu_utilization",
        section_id="snapshot_charts_os",
        item_key="os_cpu_utilization",
        title="CPU Utilization",
        source_kind="metric",
        status="planned",
        source_id="os.cpu_utilization",
        source_metadata={"metric_id": "os.cpu_utilization", "source_sampler": "os.cpu"},
    )
    metric = {
        "title": "CPU Utilization",
        "source_sampler": "os.cpu",
        "series": [{"name": "total", "value_ref": "util_pct", "transform": "gauge"}],
    }

    item = build_metric_item(
        planned,
        metric,
        db_snapshots=[],
        sampler_samples={"os.cpu": []},
        source_item_by_query={},
        source_metadata_by_item={},
        sampler_metadata={
            "source_language": "bash",
            "source_text": "#!/bin/sh\ncat /proc/stat\n",
        },
    )

    assert item["source_metadata"]["source_language"] == "bash"
    assert "# pg_diag metric: CPU Utilization" in item["source_metadata"]["source_text"]
    assert "# source_sampler: os.cpu" in item["source_metadata"]["source_text"]
    assert "cat /proc/stat" in item["source_metadata"]["source_text"]


def test_network_gauges_count_disappeared_and_new_interfaces_as_missing(content_path: Path) -> None:
    from pg_diag.providers.linux_helpers import _network_rows

    metric = load_content(content_path).metrics["os.network_errors"]
    counters = dict.fromkeys(
        ("rx_bytes", "rx_packets", "tx_bytes", "tx_packets", "rx_errors", "rx_dropped",
         "tx_errors", "tx_dropped"),
        0,
    )
    snapshots = [
        {"eth0": counters}, {"eth0": counters}, {"eth0": counters},
        {}, {"eth1": counters}, {"eth1": counters},
    ]
    samples = [
        {"timestamp": f"2026-09-05T00:00:0{n}Z", "rows": _network_rows(previous, current, 1)}
        for n, (previous, current) in enumerate(zip(snapshots, snapshots[1:]))
    ]
    result = build_chart_result(metric, samples, {})
    assert result["sample_count"] == 5
    assert result["series"] == []
    zeros = {entry["name"]: entry for entry in result["zero_series"]}
    for direction in ("rx", "tx"):
        assert zeros[f"{direction} errors (eth0)"] == {
            "name": f"{direction} errors (eth0)", "sample_count": 2, "missing_count": 3,
        }
        assert zeros[f"{direction} errors (eth1)"] == {
            "name": f"{direction} errors (eth1)", "sample_count": 1, "missing_count": 4,
        }


def test_gauge_partitions_keep_null_points_on_the_shared_time_axis() -> None:
    metric = {"partition_by": ["interface"], "series": [
        {"name": "rx", "value_ref": "rate", "transform": "gauge"},
    ]}
    samples = [
        {"timestamp": f"2026-09-05T00:00:0{n}Z", "rows": rows}
        for n, rows in enumerate([
            [{"interface": "eth0", "rate": 10}], [], [{"interface": "eth0", "rate": 20}],
        ])
    ]
    points = build_chart_result(metric, samples, {})["series"][0]["points"]
    assert [point["value"] for point in points] == [10, None, 20]
    assert [point["t"] for point in points] == [sample["timestamp"] for sample in samples]
