# Lock Wait Time By Type

This instruction belongs to report item `snapshot_charts_db.lock_wait_time_rate`.

## What this item shows
- Stacked columns show the increase in cluster-wide pg_stat_lock wait time in milliseconds per elapsed second between adjacent samples.
- PostgreSQL counts a wait only on successful acquisition after waiting longer than the session's `deadlock_timeout`. Short, cancelled and ongoing waits can be absent.

## What to watch
- Concurrent waits and waits that started before the interval can push the total above 1000 ms/s. A spike marks when the statistics were reported. It need not coincide with the start of the blockage.

## Automatic evaluation
- No fixed severity is assigned. Impact depends on concurrency, transaction latency and the configured threshold.

## Interval coverage
- Only compare samples with matching lock type and unchanged stats_reset. A reset or missing endpoint leaves a gap. A decrease invalidates the affected counter.

## Common fault causes
- Hot rows, long transactions, competing DDL and heavy use of advisory locks.

## Related report items
- [activity_locks.lock_statistics](#item-activity_locks.lock_statistics) — Check cumulative counts and reset time.
- [snapshot_delta_workload.lock_waits_delta](#item-snapshot_delta_workload.lock_waits_delta) — Compare wait counts and time over the full window.
- [activity_locks.blocking_lock_tree](#item-activity_locks.blocking_lock_tree) — Identify current blockers.
- [server_log.lock_waits](#item-server_log.lock_waits) — Find individual events when logging is enabled.

## Checklist
- Compare spikes with transaction throughput and timestamps of completed waits in the server log.
- Check `deadlock_timeout` and the visibility of current sessions before treating a quiet interval as evidence of low contention.
