select
  statement_timestamp() as snapshot_time,
  current_database() as datname,
  case when current_setting('server_version_num')::int >= 190000
    then (to_jsonb(pg_statio_all_tables)->>'stats_reset')::timestamptz
    else (select stats_reset from pg_stat_database where datname = current_database())
  end as counter_epoch,
  relid,
  schemaname,
  relname,
  heap_blks_read::int8 as heap_blks_read
from pg_statio_all_tables
where schemaname not in ('pg_catalog', 'information_schema')
  and schemaname !~ '^pg_toast'
order by heap_blks_read desc nulls last, schemaname, relname
limit 200
