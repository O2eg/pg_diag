select
  locktype,
  waits,
  wait_time as wait_time_ms,
  wait_time / nullif(waits, 0) as mean_wait_ms,
  fastpath_exceeded,
  stats_reset
from pg_catalog.pg_stat_lock
order by wait_time desc, locktype
