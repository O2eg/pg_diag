select
  p.datid,
  p.datname,
  p.relid,
  n.nspname as schemaname,
  c.relname as relname,
  p.pid,
  a.backend_type,
  p.started_by,
  p.mode,
  case p.started_by
    when 'autovacuum_wraparound' then 'aggressive_autovacuum'
    when 'autovacuum' then 'autovacuum'
    when 'manual' then 'manual_vacuum'
    else 'unknown'
  end as vacuum_mode,
  a.state,
  coalesce(a.wait_event_type || '.' || a.wait_event, '') as waiting,
  p.phase,
  case
    when p.heap_blks_total = 0 then null
    else (p.heap_blks_scanned::numeric * 100 / p.heap_blks_total)
  end as heap_scanned_pct,
  case
    when p.heap_blks_total = 0 then null
    else (p.heap_blks_vacuumed::numeric * 100 / p.heap_blks_total)
  end as heap_vacuumed_pct,
  p.heap_blks_total,
  p.heap_blks_scanned,
  p.heap_blks_vacuumed,
  p.index_vacuum_count,
  p.max_dead_tuple_bytes,
  p.dead_tuple_bytes,
  p.num_dead_item_ids,
  p.indexes_total,
  p.indexes_processed,
  extract(epoch from clock_timestamp() - a.query_start)::numeric as query_age_seconds,
  p.started_by = 'autovacuum_wraparound' as anti_wraparound,
  case when p.mode = 'failsafe' then 'high' else 'ok' end as pg_diag_internal_severity,
  case when p.mode = 'failsafe' then 'vacuum entered failsafe mode to prevent wraparound'
       else '' end as pg_diag_internal_reason,
  left(coalesce(a.query, ''), 8000) as query
from pg_catalog.pg_stat_progress_vacuum p
join pg_catalog.pg_stat_activity a on a.pid = p.pid
join pg_catalog.pg_class c on c.oid = p.relid
join pg_catalog.pg_namespace n on n.oid = c.relnamespace
where p.datid = (select oid from pg_catalog.pg_database where datname = current_database())
  and p.pid <> pg_catalog.pg_backend_pid()
order by query_age_seconds desc
