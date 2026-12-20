select
  statement_timestamp() as snapshot_time,
  d.datname,
  coalesce(r.rolname, s.userid::text) as rolname,
  s.dbid,
  s.userid,
  s.toplevel,
  (select stats_reset from pg_stat_statements_info) as global_stats_reset,
  s.stats_since as entry_stats_since,
  s.queryid::text as query_id,
  s.calls::int8 as calls,
  s.generic_count as generic_plan_calls,
  s.custom_count as custom_plan_calls,
  (s.total_exec_time::numeric) as total_exec_time_ms,
  s.rows::int8 as rows,
  ''::text as query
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
where d.datname = current_database() and s.queryid is not null
order by s.total_exec_time desc nulls last
limit 50
