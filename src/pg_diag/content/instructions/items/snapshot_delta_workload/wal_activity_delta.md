# WAL Activity Delta

This instruction belongs to report item `snapshot_delta_workload.wal_activity_delta`.

## What this item shows
- On PostgreSQL 19, `wal_fpi_bytes_delta` and `wal_fpi_bytes_per_sec` measure actual full-page image volume. `wal_fpi_pct` divides the change in FPI bytes by the change in all WAL bytes and multiplies by 100. No WAL activity leaves the percentage undefined. Earlier servers only report image counts.
- WAL records, full-page images, bytes, buffer-full events, and WAL byte rate generated during the window.

## What to watch
- High full-page-image volume after checkpoints and any increase in `wal_buffers_full_delta` under sustained write load.

## Automatic evaluation
- No severity is assigned because WAL volume must be evaluated against workload and recovery requirements.

## Interval coverage
- Values require unchanged `pg_stat_wal.stats_reset`; a reset invalidates the interval.

## Common fault causes
- Bulk DML, index maintenance, full-page writes after checkpoints, logical decoding, and undersized WAL buffers.

## Related report items
- [snapshot_delta_workload.sql_wal_delta](#item-snapshot_delta_workload.sql_wal_delta) — Attribute WAL to statements where possible.
- [snapshot_delta_workload.checkpointer_delta](#item-snapshot_delta_workload.checkpointer_delta) — Check checkpoint response to WAL volume.
- [snapshot_delta_workload.wal_archiver_delta](#item-snapshot_delta_workload.wal_archiver_delta) — Verify that archive progress keeps pace.

## Checklist
- Compare WAL bytes with SQL WAL Delta and checkpoint activity.
- Confirm whether the observed volume matches expected transaction throughput.
