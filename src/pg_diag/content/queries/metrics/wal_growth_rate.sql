select
  statement_timestamp() as snapshot_time,
  'cluster'::text as scope,
  stats_reset,
  wal_bytes
from pg_catalog.pg_stat_wal
