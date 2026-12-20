select
  statement_timestamp() as snapshot_time,
  current_database() as datname,
  -- Index counters are aggregated by table and can reset independently.
  coalesce((
    select jsonb_agg(jsonb_build_array(i.indexrelid, pg_catalog.pg_stat_get_stat_reset_time(i.indexrelid))
                     order by i.indexrelid)
    from pg_catalog.pg_index i where i.indrelid = io.relid
  ), '[]'::jsonb)::text as counter_epoch,
  relid,
  schemaname,
  relname,
  idx_blks_read::int8 as idx_blks_read
from pg_statio_all_tables io
where schemaname not in ('pg_catalog', 'information_schema')
  and schemaname !~ '^pg_toast'
order by idx_blks_read desc nulls last, schemaname, relname
limit 200
