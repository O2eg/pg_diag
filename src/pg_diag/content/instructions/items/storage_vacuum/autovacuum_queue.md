# Autovacuum Queue Pressure

This instruction belongs to report item `storage_vacuum.autovacuum_queue`. The item is backed by `vacuum.autovacuum_queue` (SQL query).

## What this item shows
- A bounded current-database ranking of up to 200 tables by dead-tuple, insert-trigger, transaction-ID, and multixact vacuum eligibility.
- Effective global/table thresholds, the PostgreSQL 18+ maximum threshold, table autovacuum enablement, active vacuum state, and last vacuum times.
- PostgreSQL 19 uses `pg_stat_autovacuum_scores` once per report. The initial sort uses the server's weighted `score`. Its five components cover dead tuples, insertions, ANALYZE, XID and multixact age. The separate `priority_factor` is the unweighted vacuum-only estimate used by earlier releases.
- Read `do_vacuum`, `do_analyze` and `for_wraparound` for current eligibility. A worker can see different statistics by the time it chooses a table. A table with autovacuum disabled can still have a positive score.
- PostgreSQL 19 prioritizes wraparound and eligible candidates before the 200-row limit. `candidates_truncated` flags a partial list. System schemas, temporary and TOAST relations are outside the scope.
- Estimates from `pg_stat_all_tables` and `pg_class`; they are not exact row counts.

## What to watch
- Due tables without an active vacuum, especially wraparound eligibility, disabled table autovacuum, or repeatedly growing factors.
- Worker saturation and xmin blockers before treating the threshold itself as the cause.

## Automatic evaluation
- `high`: an XID/multixact freeze threshold is crossed without an active vacuum.
- `medium` applies to a vacuum candidate without an active vacuum. On PostgreSQL 19 the server's `do_vacuum` flag determines eligibility. A pending ANALYZE alone carries no warning.
- A due row already being vacuumed is `ok`; threshold crossing alone does not justify cancellation or manual VACUUM.

## Common fault causes
- Worker saturation, long transactions/slots, disabled or conservative table settings, high DML, or stale statistics estimates.

## Related report items
- [maintenance_progress.vacuum_progress](#item-maintenance_progress.vacuum_progress) — Inspect vacuum operations already running.
- [storage_vacuum.xmin_horizon_blockers](#item-storage_vacuum.xmin_horizon_blockers) — Find transactions or slots preventing cleanup.
- [snapshot_delta_workload.table_maintenance_delta](#item-snapshot_delta_workload.table_maintenance_delta) — Measure recent vacuum and analyze activity.

## Checklist
- Check active Vacuum Progress, xmin blockers, worker slots, and logs.
- Check lower-ranked candidates separately when the result reaches 200 rows.
- Prefer table-level changes only after repeated evidence.
