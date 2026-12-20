select
  d.datname,
  coalesce(r.rolname, s.userid::text) as rolname,
  s.dbid,
  s.userid,
  s.toplevel,
  s.queryid::text as query_id,
  case when s.queryid is null then 'statistics_only' else 'full' end as identity_visibility,
  s.calls::int8 as calls,
  s.generic_count as generic_plan_calls,
  s.custom_count as custom_plan_calls,
  100::numeric * s.generic_count / nullif(s.generic_count + s.custom_count, 0) as generic_plan_pct,
  (s.total_exec_time::numeric) as total_exec_time_ms,
  (s.mean_exec_time::numeric) as mean_exec_time_ms,
  (s.max_exec_time::numeric) as max_exec_time_ms,
  (s.total_plan_time::numeric) as total_plan_time_ms,
  s.rows::int8 as rows,
  s.shared_blks_hit::int8 as shared_blks_hit,
  s.shared_blks_read::int8 as shared_blks_read,
  s.shared_blks_dirtied::int8 as shared_blks_dirtied,
  s.shared_blks_written::int8 as shared_blks_written,
  s.temp_blks_read::int8 as temp_blks_read,
  s.temp_blks_written::int8 as temp_blks_written,
  (s.shared_blk_read_time::numeric) as blk_read_time_ms,
  (s.shared_blk_write_time::numeric) as blk_write_time_ms,
  s.wal_records::int8 as wal_records,
  s.wal_fpi::int8 as wal_fpi,
  s.wal_bytes::numeric as wal_bytes,
  s.parallel_workers_to_launch::int8 as parallel_workers_to_launch,
  s.parallel_workers_launched::int8 as parallel_workers_launched,
  s.stats_since,
  s.minmax_stats_since,
  left(coalesce(s.query, ''), 8000) as query,
  case when s.queryid is null then 'unknown' else 'ok' end as pg_diag_internal_severity,
  case
    when s.queryid is null then 'Query ID and SQL text are hidden for this statement owner'
    else ''
  end as pg_diag_internal_reason
-- Resolve each optional column in the extension view first. With an older
-- extension the unqualified name resolves to the typed NULL in the outer
-- scope. This avoids serializing statement text or scanning the view twice.
from (values (null::int8, null::int8)) fallback(generic_plan_calls, custom_plan_calls)
cross join lateral (
  select p.*, generic_plan_calls as generic_count, custom_plan_calls as custom_count
  from pg_stat_statements p
) s
join pg_database d on d.oid = s.dbid
left join pg_roles r on r.oid = s.userid
where d.datname = current_database()
order by s.total_exec_time desc nulls last
limit 50
