# System Query Durations By Time Bucket

This instruction belongs to report item `server_log.system_duration_queries`.

## What this item shows

Ordinary `duration` records for recognized lightweight system probes, with their
own ranking budget. Slow application SQL cannot evict these probes. The chart
is expanded by default and uses the same visualization as
`server_log.duration_queries`.

- Clock-aligned buckets: `settings.bucket_seconds`, default 60 seconds.
- One representative maximum per SQL identity, database and exact stage in a
  bucket. Counts include all observed repetitions before ranking.
- An independent global top `settings.point_limit` (default 2000) retains the
  longest representatives; longer groups evict shorter groups. Equal-duration
  ties keep the first encountered group.
- After global selection, up to 15 representatives per bucket and stage column
  are displayed, with no refill after that cap. The global limit is shared by
  all stages. Counters report global and per-bucket omissions and the minimum
  retained duration, exactly as in the ordinary duration chart.
- Statement/execute, parse, bind and unknown stages have separate stacks.
  Hover for the exact event timestamp, duration, stage, occurrence count,
  database, user, application, PID and session; click for sanitized SQL.

All logged matching durations are eligible; there is no additional minimum
duration filter. Millisecond events remain eligible even when they do not
indicate a problem. Auto_explain plans are excluded; an ordinary duration is
eligible even when that execution also has a plan.

## Recognized queries

The classifier accepts a single `SELECT` containing only the following scalar
expressions, without `FROM`, joins, subqueries or other SQL clauses:

| Group | Accepted expressions |
|---|---|
| Version and recovery | `version()`, `pg_is_in_recovery()`, including `SELECT NOT pg_is_in_recovery()` |
| WAL and replay status | `pg_is_wal_replay_paused()`, `pg_get_wal_replay_pause_state()`, `pg_last_wal_receive_lsn()`, `pg_last_wal_replay_lsn()`, `pg_last_xact_replay_timestamp()`, `pg_current_wal_lsn()`, `pg_current_wal_insert_lsn()`, `pg_current_wal_flush_lsn()` |
| Server and backend identity | `pg_postmaster_start_time()`, `pg_conf_load_time()`, `pg_backend_pid()` |
| Database and session | `current_database()`, `current_schema()`, `current_schemas(true/false)`, `current_user`, `session_user`, `current_role`, `current_catalog`, `current_schema` |
| Connection endpoint | `inet_server_addr()`, `inet_server_port()`, `inet_client_addr()`, `inet_client_port()` |
| Configuration lookup | `current_setting('setting_name' [, true/false])`; a bind parameter such as `$1` may replace the name |
| Liveness | `SELECT 1` |

Multiple accepted expressions, `NOT`, parentheses, aliases, comments, optional
`pg_catalog.` qualification and a trailing semicolon are supported. Quoted
lowercase built-in identifiers are accepted. Simple `::` casts to `text`,
`varchar`, `name`, `bool`/`boolean`, `int`/`integer`/`int4`, `int8`/`bigint`,
`oid` and `pg_lsn` are supported; other schemas and custom cast types are excluded.

Single-setting `SHOW` probes are also recognized: `server_version`,
`server_version_num`, `transaction_read_only`, `default_transaction_read_only`,
`transaction_isolation`, `default_transaction_isolation`, `is_superuser`,
`server_encoding`, `client_encoding`, `search_path`, `standard_conforming_strings`,
`timezone`, `data_checksums` and `in_hot_standby`, plus
`SHOW TRANSACTION ISOLATION LEVEL`.

Recognition uses complete retained SQL, not a function-name substring or a
query-ID lookup. Truncated, partial, encoding-degraded or missing SQL is excluded.
`SHOW ALL`, catalog/table scans, backup operations, size calculations, sleeps,
advisory locks, user-defined functions and multi-statement strings are excluded.
For example, `SELECT current_database(), count(*) FROM pg_stat_activity` remains
in the ordinary duration items. Unknown SQL forms also remain there.

The supported function signatures are described in PostgreSQL's
[system information functions](https://www.postgresql.org/docs/current/functions-info.html)
and [administration functions](https://www.postgresql.org/docs/current/functions-admin.html).
Availability varies with the server version; this item only reads existing logs.

## What to watch

These small probes normally perform little work. Seconds-long delays, especially
across several databases or applications at the same time, merit investigation.
The log duration alone does not identify the cause or establish a universal
latency guarantee. Correlate with host pressure, lock waits and server events.

## Common fault causes

- Resource pressure, scheduling delays or contention may delay simple probes.
- Logging thresholds and sampling can hide faster executions or other delays.
- Incomplete collection or ranking limits can omit events; check coverage and
  omission counters before interpreting an empty interval.

## Automatic evaluation

- Recorded durations are review evidence, without automatic fault severity.
- Incomplete collection produces unknown severity with the coverage reason.
- Ranking omissions do not mean a parser failure. This chart overlaps the
  ordinary duration chart; do not add the charts together.
- Parse/bind are protocol stages, not additional query executions. Stack height
  sums selected maxima, not total workload or end-to-end latency.

## Related report items

- [server_log.top_system_duration_queries](#item-server_log.top_system_duration_queries) — Independent top 100 system-probe groups.
- [server_log.duration_queries](#item-server_log.duration_queries) — All ordinary durations, including other system and application SQL.
- [server_log.lock_waits](#item-server_log.lock_waits) — Recorded lock waits.
- [server_log.server_lifecycle](#item-server_log.server_lifecycle) — Server events near the delays.

## Checklist

- Review log coverage and display omissions.
- Open SQL and check the exact stage, timestamp, database and application.
- Compare simultaneous delays across probes and other diagnostic evidence.
- Keep counts and durations from different protocol stages and charts separate.
