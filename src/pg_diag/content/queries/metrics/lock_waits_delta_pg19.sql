select
  statement_timestamp() as snapshot_time,
  locktype,
  stats_reset,
  waits,
  wait_time as wait_time_ms,
  fastpath_exceeded
from pg_catalog.pg_stat_lock
order by locktype
