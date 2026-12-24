# Top Ordinary Queries By Duration

This instruction belongs to report item `server_log.top_duration_queries`.

## What this item shows

- The top 100 ordinary duration groups across the entire collected CSV window,
  ranked by maximum duration, then total duration and occurrence count.
- One row per SQL identity, database, user, application and exact logged stage.
  The same SQL in another database/application/stage remains a separate row.
  Repeated executions contribute to counts and totals rather than consuming
  all 100 rows. SQL identity uses a nonzero PostgreSQL query ID, otherwise a
  hash of sanitized SQL. Without both SQL and an ID, events remain separate.
- `query_id` opens the shared sanitized SQL sample when text is available.
  A native ID with no saved text is shown without a link. Hash IDs also open SQL.
- `max_duration_ms`, `total_duration_ms`, `occurrences`, `first_time` and
  `last_time` describe all observed events in the group, before row selection.
  Duration values use the same units and display formatting as other log items.
- `event_type` preserves the exact stage: `statement`, `execute`, `parse`,
  `bind`, or `duration_only` when the stage is unknown. Database, user and
  application columns identify the group; `count_complete` describes whether
  the record counts are complete within the parsed data.
- This table reads the full collected log window independently of the chart's
  global limit and per-bucket cap. The table's own `omitted_aggregate_count`
  reports groups beyond its 100-row limit; the counters and log coverage describe
  any additional collection or report-memory limits.

## What to watch

- A high maximum with few occurrences indicates isolated delays; a high total
  and many occurrences indicate repeated observed cost.
- Compare first/last times, database and application before attributing a delay
  to a particular workload.
- Parse/bind delays are protocol-stage evidence, not additional query executions.
  Do not sum stages to infer end-to-end query latency or execution counts.
- Only logged durations contribute. These are not totals for unlogged work.

## Common fault causes

- Locks, resource pressure and commit waits may delay otherwise simple SQL.
- Logging thresholds, sampling and incomplete files may hide other delays.
- Auto_explain plan records are excluded, but an ordinary duration record may
  refer to an execution that also has a plan; do not add the sources together.

## Automatic evaluation

- Ranking alone does not classify a duration as a fault.
- Incomplete collection produces unknown severity with the coverage reason.
- The 100-row ranking cap explicitly reports omitted groups without claiming
  a parser or collection failure.

## Related report items

- [server_log.top_system_duration_queries](#item-server_log.top_system_duration_queries) — Independent top 100 of lightweight system-probe groups.
- [server_log.duration_queries](#item-server_log.duration_queries) — Duration-priority chart of ordinary events by time bucket and stage.
- [server_log.query_resource_events](#item-server_log.query_resource_events) — Query timings together with temporary-file activity.
- [server_log.lock_waits](#item-server_log.lock_waits) — Lock waits that may explain delays.
- [server_log.auto_explain_plans](#item-server_log.auto_explain_plans) — Separately logged execution plans.

## Checklist

- Check coverage and omitted-group counts before interpreting absence.
- Open Query ID and review database, user, application and exact stage.
- Compare maximum duration with total duration and the number of occurrences.
- Correlate the time range with waits, server events and operating-system metrics.
