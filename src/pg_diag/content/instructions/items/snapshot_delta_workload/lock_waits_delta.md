# Lock Waits Delta

This instruction belongs to report item `snapshot_delta_workload.lock_waits_delta`.

## What this item shows
- Changes in cluster-wide pg_stat_lock counters by lock type between the first and last snapshot. The mean divides the change in milliseconds by the change in waits.
- PostgreSQL counts a wait only on successful acquisition after waiting longer than the session's `deadlock_timeout`. Short, cancelled and ongoing waits can be absent.

## What to watch
- Look for types with high total time or a few long waits. Fast path exhaustion alone keeps a row visible even if the wait count is zero and the mean is undefined.

## Automatic evaluation
- No fixed severity is assigned. Impact depends on concurrency, transaction latency and the configured threshold.

## Interval coverage
- Only compare samples with matching lock type and unchanged stats_reset. A reset or missing endpoint leaves a gap. A decrease invalidates the affected counter.

## Common fault causes
- Hot rows, long transactions, competing DDL and heavy use of advisory locks.

## Related report items
- [activity_locks.lock_statistics](#item-activity_locks.lock_statistics) — Check cumulative counts and reset time.
- [snapshot_charts_db.lock_wait_time_rate](#item-snapshot_charts_db.lock_wait_time_rate) — Locate spikes in recorded wait time.
- [activity_locks.blocking_lock_tree](#item-activity_locks.blocking_lock_tree) — Identify current blockers.
- [server_log.lock_waits](#item-server_log.lock_waits) — Find individual events when logging is enabled.

## Checklist
- Compare totals with the time chart and inspect the server log for the relevant interval.
- Check `deadlock_timeout` and the visibility of current sessions before treating a quiet interval as evidence of low contention.
