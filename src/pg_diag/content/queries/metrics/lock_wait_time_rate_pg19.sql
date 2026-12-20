select
  statement_timestamp() as snapshot_time,
  locktype,
  stats_reset,
  wait_time as wait_time_ms
from pg_catalog.pg_stat_lock
order by locktype
