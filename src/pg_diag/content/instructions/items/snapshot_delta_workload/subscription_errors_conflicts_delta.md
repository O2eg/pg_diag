# Subscription Errors And Conflicts Delta

This instruction belongs to report item `snapshot_delta_workload.subscription_errors_conflicts_delta`.

## What this item shows
- Apply errors, synchronization errors, and supported logical-replication conflict counters per subscription.

- PostgreSQL 19+ combines table and sequence synchronization errors and includes `confl_update_deleted` in conflicts. Apply errors and conflicts may overlap.

## What to watch
- Any new error or conflict and repeated failures for the same subscription.

## Automatic evaluation
- Any increase in apply errors, synchronization errors, or available conflict counters produces `medium` severity.

## Interval coverage
- Available on PostgreSQL 15 and newer and scoped to the connected database.
- Values require matching subscription OID and unchanged subscription statistics reset time.
- PostgreSQL 15-17 expose apply and synchronization errors but not conflict counters; the conflict Delta is `Unsupported`, never a fabricated zero.

## Common fault causes
- Constraint violations, missing rows, permissions, row-level security, schema drift, and worker failures.

## Related report items
- [replication.subscription_workers](#item-replication.subscription_workers) — Inspect current subscription-worker state.
- [snapshot_delta_workload.logical_decoding_slot_delta](#item-snapshot_delta_workload.logical_decoding_slot_delta) — Check related logical-slot progress.
- [replication.log_replication_commands](#item-replication.log_replication_commands) — Verify replication-command logging for investigation.

## Checklist
- Inspect subscriber logs and the subscription worker item.
- Correct the underlying data or schema conflict before restarting or skipping work.
