# Ordinary Query Durations By Time Bucket

This instruction belongs to report item `server_log.duration_queries`.

This item consumes ordinary PostgreSQL CSV-log `duration` records. It does not
require auto_explain or a database connection in `logs` mode.

## What this item shows

- Clock-aligned time buckets, 60 seconds by default (`settings.bucket_seconds`).
- Separate, adjacent stacked columns for statement/execute, parse, bind and bare
  duration records whose stage is unknown. Only groups present in the result
  appear; the caption gives their order from left to right.
- Each block represents the longest recorded event for one SQL identity,
  database and exact stage within that bucket. Repetitions are grouped before
  ranking so repeated COMMIT or application SQL cannot occupy every rank.
  The tooltip reports the representative event's exact timestamp, duration,
  stage, database, user, application, PID and session, plus the number of events
  represented in that group. A click opens the shared sanitized SQL sample.
- SQL identity uses a nonzero PostgreSQL query ID, otherwise a hash of sanitized
  SQL. Events with neither text nor ID remain separate. Application and session
  fields describe the longest event, not every occurrence in the group.
- A global min-heap retains up to `settings.point_limit` representatives
  (default 2000), ranked by their maximum duration over all buckets and stages.
  A longer representative evicts a shorter one. Equal-duration ties retain the
  first encountered group. The grouping and occurrence counts are computed
  before selection and still include every event in a retained group.
- After global selection, each column displays up to 15 longest retained
  representatives per bucket, longest on top, with the same red-to-yellow rank
  gradient as the auto_explain chart. Per-bucket omissions do not refill the
  global selection with shorter groups. The limit is shared by all stages,
  not applied independently to each stage.
- `raw_event_count` and `event_counts_by_stage` count all matched records before
  selection. `grouped_repeat_count` counts repetitions represented by maxima.
  `candidate_point_count` counts groups, `display_point_count` counts retained
  representatives, and `omitted_point_count` counts omitted groups. The latter
  is split into per-bucket and global omissions. `global_retained_point_count`
  and `minimum_retained_duration_ms` describe the global selection before
  the bucket cap. A report memory limit may
  further reduce displayed points, with an explicit incomplete-output warning.

## Interpretation

Parse and bind are protocol stages, not additional statement executions. Never
sum their counts or durations with statement/execute to estimate execution
counts or end-to-end latency. Bare duration records have an unknown stage.
Stack height is a sum of selected group maxima, not total workload, throughput,
or elapsed wall time. Omitted groups and repetitions are not added to heights.

Auto_explain `duration ... plan:` messages are excluded. An ordinary duration
record is retained even if that execution also has an auto_explain record;
there is no heuristic cross-source matching. Do not add the two charts together.
The shared SQL catalog may contain a representative sample for the same ID.

This chart describes only logged events. Logging thresholds and sampling may
hide other executions; a lack of bars does not prove a lack of database work.

## What to watch

- Simultaneous delays in simple system queries, SET, COMMIT, and application SQL.
- Parse/bind spikes alongside slow statements, which an execution-plan chart
  alone cannot describe.
- Correlation with lock waits, query termination and auto_explain events.
- Per-bucket/global omission counts and the minimum retained duration before
  assuming a particular SQL was absent. A global duration-priority limit can
  exclude short delays and entire time intervals. Narrow the input time window
  or increase `point_limit` to inspect them; the chart is not a workload timeline.

## Common fault causes

- Missing or sampled duration logging hides query delays from this chart.
- Sparse, truncated or inaccessible CSV files limit observed time coverage.
- Lock contention, resource pressure or commit waits may delay simple SQL;
  the duration records alone do not establish the underlying wait event.

## Automatic evaluation

- Recorded durations are evidence, not an automatic fault classification.
- Incomplete collection produces unknown severity with the coverage reason.
- Deliberate ranking limits report omitted groups without claiming parser failure.

## Checklist

- Review coverage and omission counters before drawing conclusions from absence.
- Open the SQL and inspect the exact stage and selected event timestamp.
- Correlate delays with lock waits, server events and host metrics.
- Keep statement executions, protocol stages and auto_explain observations separate.

## Related report items

- [server_log.system_duration_queries](#item-server_log.system_duration_queries) — Lightweight system probes with independent ranking so application SQL cannot evict them.
- [server_log.top_duration_queries](#item-server_log.top_duration_queries) — Top 100 SQL groups with full-window duration and occurrence statistics.
- [server_log.lock_waits](#item-server_log.lock_waits) — Recorded lock waits that may explain delays.
- [server_log.query_termination_events](#item-server_log.query_termination_events) — Timeouts, cancellations and disconnected sessions.
- [server_log.auto_explain_plans](#item-server_log.auto_explain_plans) — Execution-plan evidence from a separate logging source.

## Logging

Ordinary durations are produced by `log_min_duration_statement`,
`log_min_duration_sample`/`log_statement_sample_rate`, or `log_duration`.
The extended protocol logs Parse, Bind and Execute durations independently.
See the [PostgreSQL logging documentation](https://www.postgresql.org/docs/current/runtime-config-logging.html#GUC-LOG-MIN-DURATION-STATEMENT).
