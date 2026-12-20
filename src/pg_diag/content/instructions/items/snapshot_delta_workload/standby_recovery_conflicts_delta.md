# Standby Recovery Conflicts Delta

This instruction belongs to report item `snapshot_delta_workload.standby_recovery_conflicts_delta`.

## What this item shows
- Queries cancelled on a standby during the window, split by recovery-conflict reason and database.

## What to watch
- Snapshot conflicts from long reads, lock conflicts during replay, buffer-pin conflicts, and logical-slot conflicts.

## Automatic evaluation
- Any new recovery conflict produces `medium` severity because at least one standby query was cancelled.

## Interval coverage
- Values require matching database identity and an unchanged reset timestamp from `pg_stat_database_conflicts` on PostgreSQL 19+ or `pg_stat_database` on earlier versions.
- The source returns no rows on a primary (`pg_stat_database_conflicts` only counts on a standby), so the item is empty there instead of listing zero rows.

## Common fault causes
- Long standby queries, vacuum cleanup on the primary, DDL replay, pinned buffers, and logical decoding horizons.

## Related report items
- [replication.standby_conflicts](#item-replication.standby_conflicts) — Compare interval conflicts with cumulative totals.
- [replication.wal_receiver](#item-replication.wal_receiver) — Check receive and replay state on the standby.
- [snapshot_delta_workload.physical_replication_progress_delta](#item-snapshot_delta_workload.physical_replication_progress_delta) — Inspect replication progress during conflicts.

## Checklist
- Correlate the conflict category with standby logs and query workload.
- Review feedback or recovery-delay settings only after considering retained-WAL and bloat impact.
