"""Build chart payloads from repeated declarative source samples."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import math
from typing import Any

from pg_diag.artifact import item_from_plan
from pg_diag.contracts import (
    INTERVAL_COUNTER_DECREASE,
    INTERVAL_EPOCH_CHANGED,
    INTERVAL_INVALID_INTERVAL,
    INTERVAL_INVALID_VALUE,
    INTERVAL_MISSING_END,
    INTERVAL_MISSING_START,
    INTERVAL_NO_ACTIVITY,
    INTERVAL_OK,
    INTERVAL_STATUS_ORDER,
    interval_coverage_totals,
)
from pg_diag.planner import PlannedItem


SNAPSHOT_TIME_COLUMN = "snapshot_time"
SEVERITY_LEVEL_RANK = {"ok": 0, "unknown": 1, "medium": 2, "high": 3}
# Rates and chart values ultimately use floats. Check decimal magnitude before
# expanding an integral exponent into a Python int (e.g. a WAL name with E).
MAX_METRIC_DECIMAL_EXPONENT = 308


@dataclass(frozen=True)
class IntervalValue:
    value: int | float | Decimal | None
    status: str


def build_metric_item(
    planned: PlannedItem,
    metric: dict[str, Any],
    db_snapshots: list[dict[str, Any]],
    sampler_samples: dict[str, list[dict[str, Any]]],
    source_item_by_query: dict[str, str],
    source_metadata_by_item: dict[str, dict[str, Any]],
    source_diagnostics: list[dict[str, Any]] | None = None,
    sampler_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source_query = metric.get("source_query")
    source_sampler = metric.get("source_sampler")
    source_text: str | None = None
    source_language: str | None = None
    metric_diagnostics: list[dict[str, Any]] = []
    source_failure_status: str | None = None
    source_failure_reason: str | None = None
    source_column_statuses: dict[str, dict[str, str]] = {}
    if source_query:
        source_item_id = source_item_by_query.get(source_query)
        if not source_item_id:
            return item_from_plan(
                planned,
                collection_status="error",
                reason=f"source query {source_query} was not collected",
                result=_empty_metric_result(metric),
                diagnostics=[
                    {
                        "level": "error",
                        "code": "metric_source_missing",
                        "message": f"Source query {source_query} is absent from collected items",
                    }
                ],
            )
        source_metadata = source_metadata_by_item.get(source_item_id, {})
        semantic_columns = source_metadata.get("semantic_columns") or {}
        source_columns = source_metadata.get("_result_columns") or []
        source_column_statuses = source_metadata.get("column_statuses") or {}
        source_text = source_metadata.get("source_text")
        source_language = source_metadata.get("source_language") or "sql"
        source_items = [
            snapshot.get("items", {}).get(source_item_id)
            for snapshot in db_snapshots
            if snapshot.get("items", {}).get(source_item_id) is not None
        ]
        if not source_items:
            declared_status = source_metadata.get("_collection_status")
            status = (
                declared_status
                if declared_status in {"error", "unsupported", "skipped"}
                else "error"
            )
            reason = source_metadata.get("_reason") or (
                f"source query {source_query} produced no samples"
            )
            return item_from_plan(
                planned,
                collection_status=status,
                reason=str(reason),
                result=_empty_metric_result(metric),
                diagnostics=[
                    {
                        "level": "error" if status == "error" else "warning",
                        "code": "metric_source_status",
                        "message": (
                            f"Source query {source_query} produced no sample items; "
                            f"source status is {status}"
                        ),
                    }
                ],
                source_text=(
                    _metric_source_text(metric, source_text, source_language)
                    if source_text else None
                ),
                source_language=source_language,
            )
        source_failure_status, source_failure_reason, metric_diagnostics = _source_health(source_items)
        if source_failure_status and not _has_successful_source_item(source_items):
            return item_from_plan(
                planned,
                collection_status=source_failure_status,
                reason=source_failure_reason,
                result=_empty_metric_result(metric),
                diagnostics=metric_diagnostics,
                source_text=(
                    _metric_source_text(metric, source_text, source_language)
                    if source_text else None
                ),
                source_language=source_language,
            )
        samples = [
            {
                "timestamp": snapshot["timestamp"],
                "rows": _rows_from_item(
                    snapshot.get("items", {}).get(source_item_id),
                    source_columns,
                ),
            }
            for snapshot in db_snapshots
            if snapshot.get("items", {}).get(source_item_id) is not None
        ]
    elif source_sampler:
        samples = sampler_samples.get(source_sampler, [])
        semantic_columns = {}
        if sampler_metadata is None:
            return item_from_plan(
                planned,
                collection_status="error",
                reason=f"source sampler {source_sampler} has no declared metadata",
                result=_empty_metric_result(metric),
                diagnostics=[
                    {
                        "level": "error",
                        "code": "metric_source_missing",
                        "message": f"Source sampler {source_sampler} metadata is absent",
                    }
                ],
            )
        source_text = str(sampler_metadata["source_text"])
        source_language = str(sampler_metadata["source_language"])
        metric_diagnostics = list(source_diagnostics or [])
        if not samples and metric_diagnostics:
            return item_from_plan(
                planned,
                collection_status=_sampler_failure_status(metric_diagnostics),
                reason=str(metric_diagnostics[0].get("message") or "sampler unavailable"),
                result=_empty_metric_result(metric),
                diagnostics=metric_diagnostics,
                source_text=(
                    _metric_source_text(metric, source_text, source_language)
                    if source_text else None
                ),
                source_language=source_language,
            )
    else:
        return item_from_plan(
            planned,
            collection_status="empty",
            reason="metric has no source",
            result=_empty_metric_result(metric),
        )

    source_text = _metric_source_text(metric, source_text, source_language) if source_text else None

    if metric.get("result") == "table" or metric.get("table"):
        table = build_table_result(
            metric,
            samples,
            semantic_columns,
            source_column_statuses,
        )
        severity_level, issues = evaluate_metric_table_findings(
            table,
            metric.get("evaluation") or {},
        )
        coverage_reason, coverage_diagnostic = _interval_coverage_feedback(table)
        if coverage_diagnostic:
            metric_diagnostics.append(coverage_diagnostic)
        status = "ok" if table.get("rows") else "empty"
        if status == "empty" and source_failure_status == "error":
            status = "error"
        return item_from_plan(
            planned,
            collection_status=status,
            reason=source_failure_reason if status == "error" else coverage_reason,
            severity_level=severity_level,
            issues=issues,
            result=table,
            diagnostics=metric_diagnostics,
            source_text=source_text,
            source_language=source_language,
        )

    chart = build_chart_result(metric, samples, semantic_columns)
    coverage_reason, coverage_diagnostic = _interval_coverage_feedback(chart)
    if coverage_diagnostic:
        metric_diagnostics.append(coverage_diagnostic)
    status = "ok" if _chart_has_points(chart) else "empty"
    if status == "empty" and source_failure_status == "error":
        status = "error"
    return item_from_plan(
        planned,
        collection_status=status,
        reason=source_failure_reason if status == "error" else coverage_reason,
        result=chart,
        diagnostics=metric_diagnostics,
        source_text=source_text,
        source_language=source_language,
    )


def _metric_source_text(metric: dict[str, Any], source_text: str | None, source_language: str | None) -> str:
    if source_language == "bash":
        return _metric_source_header(metric, "#", source_language) + "\n" + (source_text or "")
    return _metric_source_header(metric, "--", source_language) + "\n" + (source_text or "")


def _metric_source_header(metric: dict[str, Any], comment_prefix: str, source_language: str | None) -> str:
    lines = [
        f"{comment_prefix} pg_diag metric: {metric.get('title') or '<untitled metric>'}",
    ]
    if metric.get("source_query"):
        lines.append(f"{comment_prefix} source_query: {metric['source_query']}")
    if metric.get("source_sampler"):
        lines.append(f"{comment_prefix} source_sampler: {metric['source_sampler']}")
    if metric.get("requires_collection"):
        lines.append(f"{comment_prefix} requires_collection: {metric['requires_collection']}")
    chart = metric.get("chart") or {}
    if chart:
        lines.append(f"{comment_prefix} chart: {chart.get('kind', 'line')} unit={chart.get('unit', '')}")
    if metric.get("partition_by"):
        lines.append(f"{comment_prefix} partition_by: {', '.join(metric.get('partition_by') or [])}")
    if metric.get("series"):
        lines.append(f"{comment_prefix} series:")
        for series in metric.get("series") or []:
            name = series.get("name") or series.get("name_from_ref") or series.get("value_ref") or "value"
            transform = series.get("transform") or "gauge"
            value_ref = series.get("value_ref") or series.get("name_from_ref") or ""
            unit = series.get("unit") or chart.get("unit") or ""
            color = f" color={series['color']}" if series.get("color") else ""
            lines.append(
                f"{comment_prefix}   - {name}: {transform}({value_ref}) "
                f"unit={unit}{color}"
            )
    if metric.get("top_n"):
        top_n = metric.get("top_n") or {}
        refs = top_n.get("value_refs") or ([top_n.get("value_ref")] if top_n.get("value_ref") else [])
        lines.append(
            f"{comment_prefix} top_n: mode={top_n.get('mode', 'interval')} "
            f"limit={top_n.get('limit', '')} transform={top_n.get('transform', 'rate')}"
        )
        if refs:
            lines.append(f"{comment_prefix} top_n.value_refs: {', '.join(str(ref) for ref in refs if ref)}")
        if top_n.get("numerator_refs") or top_n.get("denominator_refs") or top_n.get("denominator_ref"):
            numerator_refs = top_n.get("numerator_refs") or refs
            denominator_refs = top_n.get("denominator_refs") or [top_n.get("denominator_ref")]
            lines.append(f"{comment_prefix} top_n.numerator_refs: {', '.join(str(ref) for ref in numerator_refs if ref)}")
            lines.append(f"{comment_prefix} top_n.denominator_refs: {', '.join(str(ref) for ref in denominator_refs if ref)}")
    if metric.get("table"):
        table = metric.get("table") or {}
        lines.append(f"{comment_prefix} table_metric: mode={table.get('mode', 'first_last_delta')} limit={table.get('limit', '')}")
    if metric.get("source_sampler"):
        lines.append(f"{comment_prefix} sampler source follows")
    elif metric.get("requires_collection") == "window_endpoints":
        lines.append(f"{comment_prefix} window endpoint source follows")
    else:
        lines.append(f"{comment_prefix} sampled source follows")
    return "\n".join(lines)


def _has_successful_source_item(items: list[dict[str, Any]]) -> bool:
    return any(item.get("collection_status") in {"ok", "empty"} for item in items)


def _source_health(
    items: list[dict[str, Any]],
) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    statuses = Counter(str(item.get("collection_status") or "error") for item in items)
    failures = sum(statuses.get(status, 0) for status in ("error", "unsupported", "skipped"))
    if not failures:
        return None, None, []

    if statuses.get("error"):
        status = "error"
    elif statuses.get("unsupported"):
        status = "unsupported"
    else:
        status = "skipped"
    reason = next(
        (
            str(item.get("reason"))
            for item in items
            if item.get("collection_status") == status and item.get("reason")
        ),
        f"source samples include {failures} unsuccessful collection(s)",
    )
    level = "error" if not _has_successful_source_item(items) and status == "error" else "warning"
    diagnostic = {
        "level": level,
        "code": "metric_source_samples",
        "message": (
            f"Metric source samples: {dict(sorted(statuses.items()))}; "
            f"{failures} unsuccessful collection(s)"
        ),
    }
    return status, reason, [diagnostic]


def _sampler_failure_status(diagnostics: list[dict[str, Any]]) -> str:
    message = " ".join(str(item.get("message") or "") for item in diagnostics).lower()
    return "unsupported" if "not found" in message or "unavailable" in message else "error"


def build_chart_result(
    metric: dict[str, Any],
    samples: list[dict[str, Any]],
    semantic_columns: dict[str, dict[str, str]],
) -> dict[str, Any]:
    if metric.get("top_n"):
        return _without_all_zero_series(
            _build_top_n_chart_result(metric, samples, semantic_columns)
        )

    raw_series: dict[str, dict[str, Any]] = {}
    sorted_samples = sorted(samples, key=lambda sample: str(sample.get("timestamp") or ""))
    sample_timestamps = [_sample_timestamp(sample) for sample in sorted_samples]
    partition_refs = metric.get("partition_by") or []
    epoch_refs = metric.get("epoch_refs") or []

    for sample_index, sample in enumerate(sorted_samples):
        sample_timestamp = sample_timestamps[sample_index]
        for row in sample.get("rows") or []:
            timestamp = _row_timestamp(row, sample_timestamp)
            partition_values = [
                _string_value(_resolve_ref(row, semantic_columns, partition_ref))
                for partition_ref in partition_refs
            ]
            for series_def in metric.get("series") or []:
                value_ref = series_def.get("value_ref")
                if not value_ref:
                    continue
                value = _number_or_none(_resolve_ref(row, semantic_columns, value_ref))
                name = _series_name(row, semantic_columns, series_def, partition_values)
                raw = raw_series.setdefault(
                    name,
                    {
                        "name": name,
                        "unit": series_def.get("unit") or (metric.get("chart") or {}).get("unit"),
                        "color": series_def.get("color"),
                        "quantity": series_def.get("quantity"),
                        "transform": series_def.get("transform") or "gauge",
                        "optional": series_def.get("optional") is True,
                        "raw_points": {},
                    },
                )
                raw["raw_points"][sample_index] = {
                    "t": timestamp,
                    "value": value,
                    "epochs": [
                        _resolve_ref(row, semantic_columns, epoch_ref)
                        for epoch_ref in epoch_refs
                    ],
                }

    series = []
    interval_counts: Counter[str] = Counter()
    for raw in raw_series.values():
        transform = raw.get("transform")
        if transform in {"rate", "delta", "difference"}:
            points, point_counts = _transform_interval_points(
                raw["raw_points"],
                sample_timestamps,
                transform,
                optional=bool(raw.get("optional")),
            )
            interval_counts.update(point_counts)
        else:
            points = [
                {
                    "t": raw["raw_points"].get(index, {}).get("t", timestamp),
                    "value": raw["raw_points"].get(index, {}).get("value"),
                }
                for index, timestamp in enumerate(sample_timestamps)
            ]
        if raw.get("optional") and not any(point.get("value") is not None for point in points):
            continue
        entry = {
            "name": raw["name"],
            "unit": raw.get("unit"),
            "color": raw.get("color"),
            "points": points,
        }
        if raw.get("quantity"):
            # A declared quantity such as "checkpoints" travels with the series
            # so the presentation layer does not fall back to the unit's default.
            entry["quantity"] = raw["quantity"]
        series.append(entry)

    chart = metric.get("chart") or {"kind": "line"}
    ordered_series = series if chart.get("series_order") == "configured" else sorted(series, key=lambda item: item["name"])
    result = {
        "kind": "chart",
        "chart": chart,
        "series": ordered_series,
        "sample_count": len(sorted_samples),
    }
    return _without_all_zero_series(_with_interval_coverage(result, interval_counts))


def _without_all_zero_series(result: dict[str, Any]) -> dict[str, Any]:
    # Keep compact evidence that a hidden series was actually sampled at zero.
    # An empty chart alone cannot distinguish zero errors from no interfaces/data.
    zero_series = [
        {
            "name": series["name"],
            "sample_count": sum(point.get("value") is not None for point in series["points"]),
            "missing_count": sum(point.get("value") is None for point in series["points"]),
        }
        for series in result.get("series") or []
        if _series_is_all_zero(series)
    ]
    if zero_series:
        result["zero_series"] = zero_series
    result["series"] = [
        series
        for series in result.get("series") or []
        if not _series_is_all_zero(series)
    ]
    return result


def _series_is_all_zero(series: dict[str, Any]) -> bool:
    values = [
        point.get("value")
        for point in series.get("points") or []
        if point.get("value") is not None
    ]
    return bool(values) and all(value == 0 for value in values)



def _build_top_n_chart_result(
    metric: dict[str, Any],
    samples: list[dict[str, Any]],
    semantic_columns: dict[str, dict[str, str]],
) -> dict[str, Any]:
    top_n = {**metric["top_n"], "epoch_refs": metric.get("epoch_refs") or []}
    sorted_samples = sorted(samples, key=lambda sample: str(sample.get("timestamp") or ""))
    chart = dict(metric.get("chart") or {"kind": "stacked_column"})
    if top_n.get("mode") == "first_last":
        chart["x_type"] = "datetime"
        series, interval_counts = _top_n_first_last_series(
            top_n,
            sorted_samples,
            semantic_columns,
            chart,
        )
    else:
        chart["x_type"] = "datetime"
        series, interval_counts = _top_n_interval_series(
            top_n,
            sorted_samples,
            semantic_columns,
            chart,
        )

    result = {
        "kind": "chart",
        "chart": chart,
        "series": series,
        "sample_count": len(sorted_samples),
    }
    return _with_interval_coverage(result, interval_counts)


def _top_n_interval_series(
    top_n: dict[str, Any],
    sorted_samples: list[dict[str, Any]],
    semantic_columns: dict[str, dict[str, str]],
    chart: dict[str, Any],
) -> tuple[list[dict[str, Any]], Counter[str]]:
    interval_counts: Counter[str] = Counter()
    if len(sorted_samples) < 2:
        return [], interval_counts

    key_refs = top_n.get("key_refs") or top_n.get("partition_by") or []
    limit = _positive_int(top_n.get("limit"), 10)
    drop_zero = top_n.get("drop_zero", True)
    series_by_label: dict[str, dict[str, Any]] = {}

    for previous, current in zip(sorted_samples, sorted_samples[1:]):
        previous_timestamp = _sample_timestamp(previous)
        current_timestamp = _sample_timestamp(current)
        previous_rows = _rows_by_key(previous.get("rows") or [], key_refs, semantic_columns)
        current_rows = _rows_by_key(current.get("rows") or [], key_refs, semantic_columns)
        candidates: list[tuple[float, str, str]] = []
        for key in _sorted_metric_keys(set(previous_rows) | set(current_rows)):
            first_row = previous_rows.get(key)
            last_row = current_rows.get(key)
            if first_row is None:
                interval_counts[INTERVAL_MISSING_START] += 1
                continue
            if last_row is None:
                interval_counts[INTERVAL_MISSING_END] += 1
                continue
            interval_seconds = _row_interval_seconds(first_row, last_row, previous_timestamp, current_timestamp)
            if interval_seconds <= 0:
                interval_counts[INTERVAL_INVALID_INTERVAL] += 1
                continue
            interval_value = _top_n_metric_value(
                top_n,
                first_row,
                last_row,
                semantic_columns,
                interval_seconds,
            )
            interval_counts[interval_value.status] += 1
            value = interval_value.value
            if interval_value.status != INTERVAL_OK or value is None or (drop_zero and value <= 0):
                continue
            timestamp = _row_timestamp(last_row, current_timestamp)
            candidates.append((value, _top_n_label(top_n, key, last_row, semantic_columns), timestamp))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        for value, label, timestamp in candidates[:limit]:
            series = series_by_label.setdefault(
                label,
                {
                    "name": label,
                    "unit": top_n.get("unit") or chart.get("unit"),
                    "points": [],
                    "_total": 0.0,
                },
            )
            series["points"].append({"t": timestamp, "value": value})
            series["_total"] += value

    series = _strip_private_series_keys(_order_top_n_series(series_by_label.values(), chart))
    return series, interval_counts


def _top_n_first_last_series(
    top_n: dict[str, Any],
    sorted_samples: list[dict[str, Any]],
    semantic_columns: dict[str, dict[str, str]],
    chart: dict[str, Any],
) -> tuple[list[dict[str, Any]], Counter[str]]:
    interval_counts: Counter[str] = Counter()
    if len(sorted_samples) < 2:
        return [], interval_counts

    first = sorted_samples[0]
    last = sorted_samples[-1]
    first_timestamp = _sample_timestamp(first)
    last_timestamp = _sample_timestamp(last)

    key_refs = top_n.get("key_refs") or top_n.get("partition_by") or []
    first_rows = _rows_by_key(first.get("rows") or [], key_refs, semantic_columns)
    last_rows = _rows_by_key(last.get("rows") or [], key_refs, semantic_columns)
    drop_zero = top_n.get("drop_zero", True)
    candidates: list[tuple[float, str, str]] = []
    for key in _sorted_metric_keys(set(first_rows) | set(last_rows)):
        first_row = first_rows.get(key)
        last_row = last_rows.get(key)
        if first_row is None:
            interval_counts[INTERVAL_MISSING_START] += 1
            continue
        if last_row is None:
            interval_counts[INTERVAL_MISSING_END] += 1
            continue
        interval_seconds = _row_interval_seconds(first_row, last_row, first_timestamp, last_timestamp)
        if interval_seconds <= 0:
            interval_counts[INTERVAL_INVALID_INTERVAL] += 1
            continue
        interval_value = _top_n_metric_value(
            top_n,
            first_row,
            last_row,
            semantic_columns,
            interval_seconds,
        )
        interval_counts[interval_value.status] += 1
        value = interval_value.value
        if interval_value.status != INTERVAL_OK or value is None or (drop_zero and value <= 0):
            continue
        timestamp = _row_timestamp(last_row, last_timestamp)
        candidates.append((value, _top_n_label(top_n, key, last_row, semantic_columns), timestamp))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    limit = _positive_int(top_n.get("limit"), 10)
    series = [
        {
            "name": label,
            "unit": top_n.get("unit") or chart.get("unit"),
            "points": [{"t": point_timestamp, "value": value}],
            "_total": value,
        }
        for value, label, point_timestamp in candidates[:limit]
    ]
    return _strip_private_series_keys(_order_top_n_series(series, chart)), interval_counts


def _order_top_n_series(series: Any, chart: dict[str, Any]) -> list[dict[str, Any]]:
    series_list = list(series)
    if chart.get("kind") == "stacked_column":
        return sorted(series_list, key=lambda item: (float(item.get("_total") or 0.0), str(item.get("name") or "")))
    return sorted(series_list, key=lambda item: (-float(item.get("_total") or 0.0), str(item.get("name") or "")))


def _top_n_metric_value(
    top_n: dict[str, Any],
    first_row: dict[str, Any] | None,
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    interval_seconds: float,
) -> IntervalValue:
    if top_n.get("epoch_refs") and first_row is not None:
        status = _row_epoch_status(top_n["epoch_refs"], first_row, last_row, semantic_columns)
        if status != INTERVAL_OK:
            return IntervalValue(None, status)
    operation = top_n.get("operation") or "sum"
    value_refs = _top_n_value_refs(top_n)
    if operation == "ratio":
        numerator_refs = top_n.get("numerator_refs") or value_refs
        denominator_refs = top_n.get("denominator_refs") or [top_n.get("denominator_ref")]
        numerator = _counter_delta_sum(
            first_row,
            last_row,
            semantic_columns,
            [str(ref) for ref in numerator_refs if ref],
        )
        if numerator.status != INTERVAL_OK:
            return numerator
        denominator = _counter_delta_sum(
            first_row,
            last_row,
            semantic_columns,
            [str(ref) for ref in denominator_refs if ref],
        )
        if denominator.status != INTERVAL_OK:
            return denominator
        if denominator.value is None or denominator.value <= 0:
            return IntervalValue(None, INTERVAL_NO_ACTIVITY)
        return IntervalValue(
            float(numerator.value or 0.0) / float(denominator.value),
            INTERVAL_OK,
        )

    transform = top_n.get("transform") or "rate"
    values: list[int | float | Decimal] = []
    for ref in value_refs:
        if not ref:
            continue
        if transform in {"delta", "rate"}:
            interval_value = _counter_delta_for_ref(
                first_row,
                last_row,
                semantic_columns,
                ref,
            )
            if interval_value.status != INTERVAL_OK or interval_value.value is None:
                return interval_value
            values.append(interval_value.value)
        elif transform == "avg":
            average = _average_for_ref(first_row, last_row, semantic_columns, ref)
            if average is None:
                return IntervalValue(None, INTERVAL_INVALID_VALUE)
            values.append(average)
        else:
            value = _number_or_none(_resolve_ref(last_row, semantic_columns, ref))
            if value is None:
                return IntervalValue(None, INTERVAL_INVALID_VALUE)
            values.append(value)
    value = sum(values)
    if transform == "rate":
        return IntervalValue(float(value) / interval_seconds, INTERVAL_OK)
    return IntervalValue(value, INTERVAL_OK)


def _top_n_value_refs(top_n: dict[str, Any]) -> list[str]:
    if isinstance(top_n.get("value_refs"), list):
        return [str(ref) for ref in top_n["value_refs"] if ref]
    if top_n.get("value_ref"):
        return [str(top_n["value_ref"])]
    return []


def _counter_delta_for_ref(
    first_row: dict[str, Any] | None,
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    ref: str,
) -> IntervalValue:
    first_value = _number_or_none(_resolve_ref(first_row or {}, semantic_columns, ref)) if first_row else None
    last_value = _number_or_none(_resolve_ref(last_row, semantic_columns, ref))
    return _counter_delta_value(first_value, last_value)


def _counter_delta_sum(
    first_row: dict[str, Any] | None,
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    refs: list[str],
) -> IntervalValue:
    values: list[int | float | Decimal] = []
    statuses: list[str] = []
    for ref in refs:
        interval_value = _counter_delta_for_ref(
            first_row,
            last_row,
            semantic_columns,
            ref,
        )
        statuses.append(interval_value.status)
        if interval_value.value is not None:
            values.append(interval_value.value)
    status = _combined_interval_status(statuses)
    if status != INTERVAL_OK:
        return IntervalValue(None, status)
    return IntervalValue(sum(values), INTERVAL_OK)


def _average_for_ref(
    first_row: dict[str, Any] | None,
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    ref: str,
) -> float | None:
    last_value = _number_or_none(_resolve_ref(last_row, semantic_columns, ref))
    first_value = _number_or_none(_resolve_ref(first_row or {}, semantic_columns, ref)) if first_row else None
    if first_value is None or last_value is None:
        return None
    return float(first_value + last_value) / 2.0


def _top_n_label(
    top_n: dict[str, Any],
    key: tuple[Any, ...],
    row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
) -> str:
    label_refs = top_n.get("label_refs") or []
    if label_refs:
        parts = [_string_value(_resolve_ref(row, semantic_columns, ref)) for ref in label_refs]
    else:
        parts = [_string_value(value) for value in key]
    label = ".".join(part for part in parts if part)
    return label or "<unknown>"


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _strip_private_series_keys(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned = []
    for entry in series:
        cleaned.append({key: value for key, value in entry.items() if not key.startswith("_")})
    return cleaned


def build_table_result(
    metric: dict[str, Any],
    samples: list[dict[str, Any]],
    semantic_columns: dict[str, dict[str, str]],
    source_column_statuses: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    table = metric.get("table") or {}
    result_column_statuses = _metric_result_column_statuses(
        table,
        semantic_columns,
        source_column_statuses or {},
    )
    sorted_samples = sorted(samples, key=lambda sample: str(sample.get("timestamp") or ""))
    columns = _table_columns(table)
    if table.get("mode") == "sample_sum":
        return _build_sample_sum_table(table, sorted_samples, semantic_columns, columns)
    if len(sorted_samples) < 2:
        result = {"kind": "table", "columns": columns, "rows": [], "row_count": 0}
        if result_column_statuses:
            result["column_statuses"] = result_column_statuses
        return result

    first = sorted_samples[0]
    last = sorted_samples[-1]
    first_timestamp = _sample_timestamp(first)
    last_timestamp = _sample_timestamp(last)

    key_refs = table.get("key_refs") or table.get("partition_by") or []
    first_rows = _rows_by_key(first.get("rows") or [], key_refs, semantic_columns)
    last_rows = _rows_by_key(last.get("rows") or [], key_refs, semantic_columns)

    rows: list[list[Any]] = []
    interval_counts: Counter[str] = Counter()
    for key in _sorted_metric_keys(set(first_rows) | set(last_rows)):
        first_row = first_rows.get(key)
        last_row = last_rows.get(key)
        if first_row is None:
            interval_counts[INTERVAL_MISSING_START] += 1
            continue
        if last_row is None:
            interval_counts[INTERVAL_MISSING_END] += 1
            continue
        interval_seconds = _row_interval_seconds(first_row, last_row, first_timestamp, last_timestamp)
        if interval_seconds <= 0:
            interval_counts[INTERVAL_INVALID_INTERVAL] += 1
            continue
        interval_status = _table_row_interval_status(
            table,
            first_row,
            last_row,
            semantic_columns,
            set(result_column_statuses),
        )
        interval_counts[interval_status] += 1
        if interval_status != INTERVAL_OK:
            continue
        rendered: list[Any] = []
        nonzero_metric = False
        for column in table.get("columns") or []:
            column_name = str(column.get("name") or column.get("ref") or "value")
            value = None
            if column_name not in result_column_statuses:
                value = _table_column_value(
                    column,
                    key,
                    first_row,
                    last_row,
                    semantic_columns,
                    interval_seconds,
                )
            rendered.append(value)
            if (
                column.get("role") != "key"
                and isinstance(value, (int, float, Decimal))
                and not isinstance(value, bool)
                and value != 0
            ):
                nonzero_metric = True
        if table.get("drop_zero_rows", True) and not nonzero_metric:
            continue
        rows.append(rendered)

    rows = _sort_table_rows(rows, columns, table.get("sort") or {})
    limit = table.get("limit")
    if isinstance(limit, int) and limit > 0:
        rows = rows[:limit]
    result = {"kind": "table", "columns": columns, "rows": rows, "row_count": len(rows)}
    if result_column_statuses:
        result["column_statuses"] = result_column_statuses
    result = _with_interval_coverage(result, interval_counts)
    if any(column.get("transform") == "delta" for column in table.get("columns") or []):
        result["delta_window"] = {
            "start_time": first_timestamp,
            "finish_time": last_timestamp,
            "duration_seconds": _seconds_between(first_timestamp, last_timestamp),
        }
    return result


def _build_sample_sum_table(
    table: dict[str, Any],
    sorted_samples: list[dict[str, Any]],
    semantic_columns: dict[str, dict[str, str]],
    columns: list[dict[str, Any]],
) -> dict[str, Any]:
    key_refs = table.get("key_refs") or table.get("partition_by") or []
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for sample in sorted_samples:
        for row in sample.get("rows") or []:
            key = tuple(_metric_key_value(_resolve_ref(row, semantic_columns, ref)) for ref in key_refs)
            if not key:
                continue
            group = groups.setdefault(key, {"rows": [], "last": row})
            group["rows"].append(row)
            group["last"] = row

    rendered_rows: list[list[Any]] = []
    for key in _sorted_metric_keys(set(groups)):
        group = groups[key]
        rendered: list[Any] = []
        nonzero_metric = False
        for column in table.get("columns") or []:
            value = _sample_sum_column_value(column, key, group["rows"], group["last"], semantic_columns)
            rendered.append(value)
            if column.get("role") != "key" and isinstance(value, (int, float)) and value != 0:
                nonzero_metric = True
        if table.get("drop_zero_rows", True) and not nonzero_metric:
            continue
        rendered_rows.append(rendered)

    rendered_rows = _sort_table_rows(rendered_rows, columns, table.get("sort") or {})
    limit = table.get("limit")
    if isinstance(limit, int) and limit > 0:
        rendered_rows = rendered_rows[:limit]
    return {"kind": "table", "columns": columns, "rows": rendered_rows, "row_count": len(rendered_rows)}


def _sample_sum_column_value(
    column: dict[str, Any],
    key: tuple[Any, ...],
    rows: list[dict[str, Any]],
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
) -> Any:
    if column.get("role") == "key":
        key_index = int(column.get("key_index") or 0)
        return key[key_index] if key_index < len(key) else ""

    ref = column.get("value_ref") or column.get("ref")
    transform = column.get("transform") or "last"
    if transform == "sample_count":
        return len(rows)
    if transform not in {"sum", "avg", "max"}:
        return _resolve_ref(last_row, semantic_columns, ref) if ref else None
    values = [_number_or_none(_resolve_ref(row, semantic_columns, ref)) for row in rows] if ref else []
    numeric_values = [value for value in values if value is not None]
    if transform == "sum":
        return sum(numeric_values) if numeric_values else None
    if transform == "avg":
        return sum(numeric_values) / len(numeric_values) if numeric_values else None
    if transform == "max":
        return max(numeric_values) if numeric_values else None


def _table_columns(table: dict[str, Any]) -> list[dict[str, Any]]:
    columns = []
    for column in table.get("columns") or []:
        result_column = {
            "name": column.get("name") or column.get("ref") or "value",
            "pg_type": column.get("pg_type") or "",
        }
        for key in (
            "label",
            "value_kind",
            "semantic_role",
            "quantity",
            "quantity_ref",
            "unit",
            "unit_ref",
            "quality",
            "nullable",
            "encoding",
        ):
            if key in column:
                result_column[key] = column[key]
        columns.append(result_column)
    return columns


def evaluate_metric_table_findings(
    result: dict[str, Any],
    evaluation: dict[str, Any],
) -> tuple[str | None, dict[str, Any]]:
    rules = evaluation.get("rules") or []
    if not rules:
        return None, {}

    column_names = [str(column.get("name") or "") for column in result.get("columns") or []]
    findings: list[tuple[str, str]] = []
    for row in result.get("rows") or []:
        values = {
            name: row[index] if index < len(row) else None
            for index, name in enumerate(column_names)
        }
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            severity = str(rule.get("severity") or "").lower()
            conditions = rule.get("all") or []
            if severity not in {"medium", "high"} or not conditions:
                continue
            if all(_metric_evaluation_condition_matches(values, condition) for condition in conditions):
                findings.append((severity, str(rule.get("reason") or "Review derived metric values")))

    if not findings:
        return "ok", {}
    severity_level = max(findings, key=lambda finding: SEVERITY_LEVEL_RANK[finding[0]])[0]
    reasons = list(dict.fromkeys(reason for _severity, reason in findings if reason))
    description = f"{len(findings)} finding row(s); highest severity is {severity_level}."
    if reasons:
        description += " " + "; ".join(reasons[:3])
    return severity_level, {
        "summary": {
            "severity": severity_level,
            "status": "fail" if severity_level == "high" else "review",
            "title": str(evaluation.get("summary_title") or "Derived metric findings require review"),
            "description": description,
            "recommendation": str(
                evaluation.get("recommendation")
                or "Review the derived rows and item instruction before remediation."
            ),
        },
        "items": [],
    }


def _metric_evaluation_condition_matches(
    values: dict[str, Any],
    condition: Any,
) -> bool:
    if not isinstance(condition, dict):
        return False
    actual = _number_or_none(values.get(str(condition.get("column") or "")))
    expected = _number_or_none(condition.get("value"))
    if actual is None or expected is None:
        return False
    operator = str(condition.get("operator") or "")
    if operator == "gt":
        return actual > expected
    if operator == "gte":
        return actual >= expected
    if operator == "lt":
        return actual < expected
    if operator == "lte":
        return actual <= expected
    if operator == "eq":
        return actual == expected
    return False


def _rows_by_key(
    rows: list[dict[str, Any]],
    key_refs: list[str],
    semantic_columns: dict[str, dict[str, str]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    keyed: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        key = tuple(_metric_key_value(_resolve_ref(row, semantic_columns, ref)) for ref in key_refs)
        if key:
            keyed[key] = row
    return keyed


def _metric_key_value(value: Any) -> Any:
    if value is None:
        return ""
    try:
        hash(value)
    except TypeError:
        return str(value)
    return value


def _sorted_metric_keys(keys: set[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    return sorted(
        keys,
        key=lambda key: tuple((type(value).__name__, _string_value(value)) for value in key),
    )


def _table_column_value(
    column: dict[str, Any],
    key: tuple[Any, ...],
    first_row: dict[str, Any] | None,
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    interval_seconds: float,
) -> Any:
    role = column.get("role")
    if role == "key":
        key_index = int(column.get("key_index") or 0)
        return key[key_index] if key_index < len(key) else ""

    ref = column.get("value_ref") or column.get("ref")
    transform = column.get("transform") or "last"
    if transform == "first":
        return _resolve_ref(first_row or {}, semantic_columns, ref) if ref and first_row else None
    if transform not in {"delta", "rate", "pct_delta", "delta_ratio"}:
        return _resolve_ref(last_row, semantic_columns, ref) if ref else None
    last_value = _number_or_none(_resolve_ref(last_row, semantic_columns, ref)) if ref else None
    first_value = _number_or_none(_resolve_ref(first_row or {}, semantic_columns, ref)) if ref and first_row else None
    if transform == "delta":
        return _counter_delta_value(first_value, last_value).value
    if transform == "rate":
        delta = _counter_delta_value(first_value, last_value).value
        return float(delta) / interval_seconds if delta is not None else None
    if transform == "pct_delta":
        previous = first_value or 0.0
        delta = _counter_delta_value(first_value, last_value).value
        return float(delta) * 100.0 / float(previous) if delta is not None and previous > 0 else None
    if transform == "delta_ratio":
        numerator = _counter_delta_sum(
            first_row,
            last_row,
            semantic_columns,
            _table_column_refs(column, "numerator"),
        )
        denominator = _counter_delta_sum(
            first_row,
            last_row,
            semantic_columns,
            _table_column_refs(column, "denominator"),
        )
        if (
            numerator.status != INTERVAL_OK
            or denominator.status != INTERVAL_OK
            or denominator.value is None
            or denominator.value <= 0
        ):
            return None
        scale = _number_or_none(column.get("scale"))
        return (
            float(numerator.value or 0.0)
            / float(denominator.value)
            * float(scale if scale is not None else 1.0)
        )
    return _resolve_ref(last_row, semantic_columns, ref) if ref else None


def _table_column_refs(column: dict[str, Any], prefix: str) -> list[str]:
    refs = column.get(f"{prefix}_refs")
    if isinstance(refs, list):
        return [str(ref) for ref in refs if ref]
    ref = column.get(f"{prefix}_ref")
    return [str(ref)] if ref else []


def _counter_delta_value(
    first_value: int | float | Decimal | None,
    last_value: int | float | Decimal | None,
) -> IntervalValue:
    if first_value is None or last_value is None:
        return IntervalValue(None, INTERVAL_INVALID_VALUE)
    if last_value < first_value:
        return IntervalValue(None, INTERVAL_COUNTER_DECREASE)
    return IntervalValue(last_value - first_value, INTERVAL_OK)


def _table_row_interval_status(
    table: dict[str, Any],
    first_row: dict[str, Any],
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    unavailable_output_columns: set[str] | None = None,
) -> str:
    statuses: list[str] = []
    if table.get("epoch_refs"):
        statuses.append(_row_epoch_status(table["epoch_refs"], first_row, last_row, semantic_columns))
    for column in table.get("columns") or []:
        output_name = str(column.get("name") or column.get("ref") or "value")
        if output_name in (unavailable_output_columns or set()):
            continue
        transform = column.get("transform")
        if transform not in {"delta", "rate", "pct_delta", "delta_ratio"}:
            continue
        refs = (
            _table_column_refs(column, "numerator")
            + _table_column_refs(column, "denominator")
            if transform == "delta_ratio"
            else [column.get("value_ref") or column.get("ref")]
        )
        if not refs:
            statuses.append(INTERVAL_INVALID_VALUE)
            continue
        for ref in refs:
            if not ref:
                statuses.append(INTERVAL_INVALID_VALUE)
                continue
            first_value = _number_or_none(_resolve_ref(first_row, semantic_columns, ref))
            last_value = _number_or_none(_resolve_ref(last_row, semantic_columns, ref))
            status = _counter_delta_value(first_value, last_value).status
            if column.get("optional") is True and status == INTERVAL_INVALID_VALUE:
                continue
            statuses.append(status)
    return _combined_interval_status(statuses)


def _metric_result_column_statuses(
    table: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    source_column_statuses: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    statuses: dict[str, dict[str, str]] = {}
    for column in table.get("columns") or []:
        refs = [str(column.get("value_ref") or column.get("ref") or "")]
        if column.get("transform") == "delta_ratio":
            refs = _table_column_refs(column, "numerator") + _table_column_refs(column, "denominator")
        status = next(
            (
                source_column_statuses.get(_source_column_for_ref(ref, semantic_columns))
                for ref in refs
                if isinstance(
                    source_column_statuses.get(_source_column_for_ref(ref, semantic_columns)),
                    dict,
                )
            ),
            None,
        )
        if not isinstance(status, dict):
            continue
        output_name = str(column.get("name") or column.get("ref") or "value")
        statuses[output_name] = {
            "status": str(status["status"]),
            "reason": str(status["reason"]),
        }
    return statuses


def _source_column_for_ref(
    ref: str,
    semantic_columns: dict[str, dict[str, str]],
) -> str:
    parts = ref.split(".", 1)
    if len(parts) == 2:
        column = (semantic_columns.get(parts[0]) or {}).get(parts[1])
        if column:
            return str(column)
    return ref


def _combined_interval_status(statuses: list[str]) -> str:
    if not statuses:
        return INTERVAL_OK
    for status in (
        INTERVAL_EPOCH_CHANGED,
        INTERVAL_COUNTER_DECREASE,
        INTERVAL_INVALID_VALUE,
        INTERVAL_INVALID_INTERVAL,
        INTERVAL_MISSING_START,
        INTERVAL_MISSING_END,
        INTERVAL_NO_ACTIVITY,
    ):
        if status in statuses:
            return status
    return INTERVAL_OK


def _with_interval_coverage(
    result: dict[str, Any],
    counts: Counter[str],
) -> dict[str, Any]:
    coverage = interval_coverage_totals(counts)
    if coverage["total"] <= 0:
        return result
    result["interval_coverage"] = {
        **coverage,
        "counts": {
            status: counts[status]
            for status in INTERVAL_STATUS_ORDER
            if counts.get(status, 0) > 0
        },
    }
    return result


def _interval_coverage_feedback(
    result: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    coverage = result.get("interval_coverage") or {}
    invalid = int(coverage.get("invalid") or 0)
    counts = coverage.get("counts") or {}
    if invalid > 0:
        invalid_parts = [
            f"{status}={counts.get(status, 0)}"
            for status in (
                INTERVAL_EPOCH_CHANGED,
                INTERVAL_COUNTER_DECREASE,
                INTERVAL_INVALID_VALUE,
                INTERVAL_INVALID_INTERVAL,
            )
            if counts.get(status, 0)
        ]
        message = (
            f"{invalid} interval value(s) could not be calculated and were omitted"
            + (f" ({', '.join(invalid_parts)})" if invalid_parts else "")
        )
        return message, {
            "level": "warning",
            "code": "metric_interval_coverage",
            "message": message,
        }

    comparable = int(coverage.get("comparable") or 0)
    unmatched = int(coverage.get("unmatched") or 0)
    has_output = bool(result.get("rows")) if result.get("kind") == "table" else _chart_has_points(result)
    if comparable == 0 and unmatched > 0 and not has_output:
        return (
            "No keys were present in both limited endpoint selections; "
            "the row set may legitimately differ between samples",
            None,
        )
    return None, None


def _sort_table_rows(rows: list[list[Any]], columns: list[dict[str, Any]], sort: dict[str, Any]) -> list[list[Any]]:
    column_name = sort.get("column")
    direction = sort.get("direction") if sort.get("direction") in {"asc", "desc"} else "desc"
    if not column_name:
        return rows
    column_index = next((idx for idx, column in enumerate(columns) if column.get("name") == column_name), -1)
    if column_index < 0:
        return rows

    def key(row: list[Any]) -> tuple[int, Any]:
        value = row[column_index] if column_index < len(row) else None
        if isinstance(value, (int, float)):
            return (0, value)
        return (1, "" if value is None else str(value))

    return sorted(rows, key=key, reverse=direction == "desc")


def _rows_from_item(
    item: dict[str, Any] | None,
    shared_columns: list[Any] | None = None,
) -> list[dict[str, Any]]:
    if not item:
        return []
    result = item.get("result") or {}
    if result.get("kind") != "table":
        return []
    raw_columns = result.get("columns")
    if raw_columns is None:
        raw_columns = shared_columns
    if raw_columns is None:
        return []
    columns = [
        column.get("name") if isinstance(column, dict) else str(column)
        for column in raw_columns
    ]
    rows = []
    for raw_row in result.get("rows") or []:
        rows.append({column: raw_row[index] if index < len(raw_row) else None for index, column in enumerate(columns)})
    return rows


def _sample_timestamp(sample: dict[str, Any]) -> str:
    sample_timestamp = str(sample.get("timestamp") or "")
    for row in sample.get("rows") or []:
        timestamp = _row_timestamp(row, "")
        if timestamp:
            return timestamp
    return sample_timestamp


def _row_timestamp(row: dict[str, Any], sample_timestamp: str) -> str:
    value = row.get(SNAPSHOT_TIME_COLUMN)
    return str(value) if value not in (None, "") else sample_timestamp


def _row_interval_seconds(
    first_row: dict[str, Any] | None,
    last_row: dict[str, Any],
    first_sample_timestamp: str,
    last_sample_timestamp: str,
) -> float:
    first_timestamp = (
        _row_timestamp(first_row or {}, first_sample_timestamp)
        if first_row
        else first_sample_timestamp
    )
    last_timestamp = _row_timestamp(last_row, last_sample_timestamp)
    return _seconds_between(first_timestamp, last_timestamp)


def _resolve_ref(row: dict[str, Any], semantic_columns: dict[str, dict[str, str]], ref: str) -> Any:
    parts = ref.split(".", 1)
    if len(parts) == 2:
        column = (semantic_columns.get(parts[0]) or {}).get(parts[1])
        if column:
            return row.get(column)
    return row.get(ref)


def _series_name(
    row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
    series_def: dict[str, Any],
    partition_values: list[str],
) -> str:
    if series_def.get("name_from_ref"):
        base = _string_value(_resolve_ref(row, semantic_columns, series_def["name_from_ref"]))
    else:
        base = str(series_def.get("name") or series_def.get("value_ref") or "value")
    suffix = [value for value in partition_values if value and value != base]
    if suffix:
        return f"{base} ({', '.join(suffix)})"
    return base


def _transform_interval_points(
    raw_points: dict[int, dict[str, Any]],
    sample_timestamps: list[str],
    transform: str,
    *,
    optional: bool = False,
) -> tuple[list[dict[str, Any]], Counter[str]]:
    points: list[dict[str, Any]] = []
    interval_counts: Counter[str] = Counter()
    previous: dict[str, Any] | None = None
    seen = False
    for sample_index, sample_timestamp in enumerate(sample_timestamps):
        point = raw_points.get(sample_index)
        if point is None:
            if previous is not None:
                interval_counts[INTERVAL_MISSING_END] += 1
                points.append({"t": sample_timestamp, "value": None})
            previous = None
            continue

        if not seen:
            points.append({"t": point["t"], "value": None})
            if sample_index > 0:
                interval_counts[INTERVAL_MISSING_START] += 1
            seen = True
            previous = point
            continue

        if previous is None:
            interval_counts[INTERVAL_MISSING_START] += 1
            points.append({"t": point["t"], "value": None})
            previous = point
            continue

        epoch_status = _epoch_status(previous.get("epochs") or [], point.get("epochs") or [])
        seconds = _seconds_between(str(previous["t"]), str(point["t"]))
        if epoch_status != INTERVAL_OK:
            interval_counts[epoch_status] += 1
            points.append({"t": point["t"], "value": None})
        elif seconds <= 0:
            interval_counts[INTERVAL_INVALID_INTERVAL] += 1
            points.append({"t": point["t"], "value": None})
        else:
            previous_value = _number_or_none(previous.get("value"))
            current_value = _number_or_none(point.get("value"))
            interval_value = (
                _gauge_difference_value(previous_value, current_value)
                if transform == "difference"
                else _counter_delta_value(previous_value, current_value)
            )
            if not (optional and interval_value.status == INTERVAL_INVALID_VALUE):
                interval_counts[interval_value.status] += 1
            if interval_value.status != INTERVAL_OK or interval_value.value is None:
                points.append({"t": point["t"], "value": None})
            else:
                transformed = (
                    float(interval_value.value) / seconds
                    if transform == "rate"
                    else interval_value.value
                )
                points.append({"t": point["t"], "value": transformed})
        previous = point
    return points, interval_counts


def _row_epoch_status(
    refs: list[str],
    first_row: dict[str, Any],
    last_row: dict[str, Any],
    semantic_columns: dict[str, dict[str, str]],
) -> str:
    return _epoch_status(
        [_resolve_ref(first_row, semantic_columns, ref) for ref in refs],
        [_resolve_ref(last_row, semantic_columns, ref) for ref in refs],
    )


def _epoch_status(previous_epochs: list[Any], current_epochs: list[Any]) -> str:
    if len(previous_epochs) != len(current_epochs):
        return INTERVAL_INVALID_VALUE
    for first_epoch, last_epoch in zip(previous_epochs, current_epochs):
        if first_epoch in (None, "") and last_epoch in (None, ""):
            continue
        if first_epoch in (None, "") or last_epoch in (None, ""):
            return INTERVAL_INVALID_VALUE
        if str(first_epoch) != str(last_epoch):
            return INTERVAL_EPOCH_CHANGED
    return INTERVAL_OK


def _metric_timestamp(value: str) -> datetime:
    # Python 3.10 needs an explicit UTC offset and accepts only 3 or 6
    # fractional digits in fromisoformat. PostgreSQL JSON trims trailing zeros.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


def _seconds_between(start: str, end: str) -> float:
    try:
        return max((_metric_timestamp(end) - _metric_timestamp(start)).total_seconds(), 0.0)
    except ValueError:
        return 0.0


def _gauge_difference_value(
    first_value: int | float | Decimal | None,
    last_value: int | float | Decimal | None,
) -> IntervalValue:
    if first_value is None or last_value is None:
        return IntervalValue(None, INTERVAL_INVALID_VALUE)
    difference = last_value - first_value
    status = INTERVAL_NO_ACTIVITY if difference == 0 else INTERVAL_OK
    return IntervalValue(difference, status)


def _number_or_none(value: Any) -> int | float | Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return (
            value
            if value.is_finite() and value.adjusted() <= MAX_METRIC_DECIMAL_EXPONENT
            else None
        )
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite() or parsed.adjusted() > MAX_METRIC_DECIMAL_EXPONENT:
        return None
    if parsed == parsed.to_integral_value():
        return int(parsed)
    return parsed


def _string_value(value: Any) -> str:
    return "" if value is None else str(value)


def _empty_chart(metric: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "chart",
        "chart": metric.get("chart") or {"kind": "line"},
        "series": [],
        "sample_count": 0,
    }


def _empty_metric_result(metric: dict[str, Any]) -> dict[str, Any]:
    if metric.get("result") == "table" or metric.get("table"):
        return {
            "kind": "table",
            "columns": _table_columns(metric.get("table") or {}),
            "rows": [],
            "row_count": 0,
        }
    return _empty_chart(metric)


def _chart_has_points(chart: dict[str, Any]) -> bool:
    for series in chart.get("series") or []:
        for point in series.get("points") or []:
            if point.get("value") is not None:
                return True
    return False
