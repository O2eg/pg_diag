select
  statement_timestamp() as snapshot_time,
  (select oid from pg_database where datname = current_database()) as datid,
  current_database() as datname,
  relid,
  schemaname,
  relname,
  -- Total block counters include the heap, TOAST and both sets of indexes.
  (
    select jsonb_build_array(
      io.stats_reset, h.reltoastrelid, pg_catalog.pg_stat_get_stat_reset_time(h.reltoastrelid),
      (select jsonb_agg(jsonb_build_array(i.indexrelid, pg_catalog.pg_stat_get_stat_reset_time(i.indexrelid))
                        order by i.indexrelid)
       from pg_catalog.pg_index i
       where i.indrelid in (h.oid, h.reltoastrelid))
    )::text
    from pg_catalog.pg_class h where h.oid = io.relid
  ) as counter_epoch,
  heap_blks_read::int8 as heap_blks_read,
  idx_blks_read::int8 as idx_blks_read,
  (heap_blks_read + idx_blks_read + toast_blks_read + tidx_blks_read)::int8 as total_blks_read,
  (heap_blks_hit + idx_blks_hit + toast_blks_hit + tidx_blks_hit)::int8 as total_blks_hit
from pg_statio_all_tables io
where schemaname not in ('pg_catalog', 'information_schema')
  and schemaname !~ '^pg_toast'
order by (heap_blks_read + idx_blks_read + toast_blks_read + tidx_blks_read) desc nulls last, schemaname, relname
limit 200
