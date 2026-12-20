# Cumulative Lock Waits By Type

This instruction belongs to report item `activity_locks.lock_statistics`.

## What this item shows
- Cluster totals from PostgreSQL 19 pg_stat_lock since stats_reset. The mean is total wait time divided by recorded waits. It is undefined when waits is zero.
- PostgreSQL counts a wait only on successful acquisition after waiting longer than the session's `deadlock_timeout`. Short, cancelled and ongoing waits can be absent.

## What to watch
- Compare time lost by lock type with the length of the statistics window. Fast path exhaustion counts acquisitions that could not use a fast path slot. A full slot array alone does not establish contention.

## Automatic evaluation
- No fixed severity is assigned. Impact depends on concurrency, transaction latency and the configured threshold.

## Common fault causes
- Hot rows, long transactions, competing DDL and heavy use of advisory locks.

## Related report items
- [snapshot_delta_workload.lock_waits_delta](#item-snapshot_delta_workload.lock_waits_delta) — Compare wait counts and time over the full window.
- [snapshot_charts_db.lock_wait_time_rate](#item-snapshot_charts_db.lock_wait_time_rate) — Locate spikes in recorded wait time.
- [activity_locks.blocking_lock_tree](#item-activity_locks.blocking_lock_tree) — Identify current blockers.
- [server_log.lock_waits](#item-server_log.lock_waits) — Find individual events when logging is enabled.

## Checklist
- Check the reset time and reproduce the affected workload during a snapshot window.
- Check `deadlock_timeout` and the visibility of current sessions before treating a quiet interval as evidence of low contention.
