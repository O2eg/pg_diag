-- The score function inspects the database once. Limit the ranked candidates
-- before expanding reloptions and fetching per-table statistics.
with candidates as materialized (
  select s.*, c.reloptions, c.relfrozenxid, c.relminmxid,
    greatest(c.reltuples, 0) as reltuples,
    case when c.relpages > 0 then 1 - least(c.relallfrozen, c.relpages)::real / c.relpages
         else 1 end as unfrozen_fraction
  from pg_catalog.pg_stat_autovacuum_scores s
  join pg_catalog.pg_class c on c.oid = s.relid
  where c.relkind in ('r', 'm')
    and c.relpersistence <> 't'
    and s.schemaname not in ('pg_catalog', 'information_schema')
    and s.schemaname !~ '^pg_toast'
    and (s.do_vacuum or s.do_analyze or s.for_wraparound
      or s.vacuum_score > 0 or s.vacuum_insert_score > 0 or s.analyze_score > 0
      or age(c.relfrozenxid) >= current_setting('autovacuum_freeze_max_age')::int8 / 2
      or mxid_age(c.relminmxid) >= current_setting('autovacuum_multixact_freeze_max_age')::int8 / 2)
  order by s.for_wraparound desc, (s.do_vacuum or s.do_analyze) desc, s.score desc, s.relid
  limit 201
),
bounded as materialized (
  select *, count(*) over () > 200 as candidates_truncated
  from candidates
  order by for_wraparound desc, (do_vacuum or do_analyze) desc, score desc, relid
  limit 200
),
options as (
  select b.*, o.settings,
    coalesce((o.settings->>'autovacuum_vacuum_threshold')::real,
      current_setting('autovacuum_vacuum_threshold')::real) as vacuum_base,
    coalesce((o.settings->>'autovacuum_vacuum_scale_factor')::real,
      current_setting('autovacuum_vacuum_scale_factor')::real) as vacuum_scale,
    coalesce((o.settings->>'autovacuum_vacuum_max_threshold')::real,
      current_setting('autovacuum_vacuum_max_threshold')::real) as vacuum_cap,
    coalesce((o.settings->>'autovacuum_vacuum_insert_threshold')::real,
      current_setting('autovacuum_vacuum_insert_threshold')::real) as insert_base,
    coalesce((o.settings->>'autovacuum_vacuum_insert_scale_factor')::real,
      current_setting('autovacuum_vacuum_insert_scale_factor')::real) as insert_scale
  from bounded b
  cross join lateral (
    select jsonb_object_agg(option_name, option_value) as settings
    from pg_catalog.pg_options_to_table(b.reloptions)
  ) o
),
thresholds as (
  select o.*,
    age(relfrozenxid)::int8 as xid_age,
    mxid_age(relminmxid)::int8 as mxid_age,
    least((settings->>'autovacuum_freeze_max_age')::int8,
      current_setting('autovacuum_freeze_max_age')::int8) as freeze_max_age,
    least((settings->>'autovacuum_multixact_freeze_max_age')::int8,
      current_setting('autovacuum_multixact_freeze_max_age')::int8) as mx_freeze_max_age,
    least(vacuum_base + vacuum_scale * reltuples, nullif(vacuum_cap, -1)) as vacuum_threshold,
    case when insert_base >= 0 then insert_base + insert_scale * reltuples * unfrozen_fraction
    end as insert_threshold,
    st.n_live_tup, st.n_dead_tup, st.n_ins_since_vacuum, st.last_vacuum, st.last_autovacuum,
    exists (
      select 1 from pg_catalog.pg_stat_progress_vacuum p
      where p.datname = current_database() and p.relid = o.relid
    ) as vacuum_in_progress
  from options o
  join pg_catalog.pg_stat_all_tables st on st.relid = o.relid
),
pressure as (
  select t.*,
    n_dead_tup::numeric / nullif(vacuum_threshold, 0) as dead_tuple_overdue_factor,
    n_ins_since_vacuum::numeric / nullif(insert_threshold, 0) as insert_overdue_factor,
    xid_age::numeric / nullif(freeze_max_age, 0) as xid_overdue_factor,
    mxid_age::numeric / nullif(mx_freeze_max_age, 0) as mxid_overdue_factor
  from thresholds t
)
select
  current_database() as datname, relid, schemaname, relname,
  score, do_vacuum, do_analyze, for_wraparound, vacuum_in_progress,
  vacuum_score, vacuum_insert_score, analyze_score, xid_score, mxid_score,
  reltuples::int8 as estimated_rows, n_live_tup, n_dead_tup, n_ins_since_vacuum,
  coalesce((settings->>'autovacuum_enabled')::boolean, true) as autovacuum_enabled,
  vacuum_threshold, insert_threshold, xid_age, freeze_max_age, mxid_age, mx_freeze_max_age,
  n_dead_tup > vacuum_threshold as dead_tuple_vacuum_due,
  insert_threshold is not null and n_ins_since_vacuum > insert_threshold as insert_vacuum_due,
  for_wraparound as wraparound_vacuum_due,
  dead_tuple_overdue_factor, insert_overdue_factor, xid_overdue_factor, mxid_overdue_factor,
  greatest(0, xid_overdue_factor, mxid_overdue_factor, dead_tuple_overdue_factor,
           insert_overdue_factor) as priority_factor,
  last_vacuum, last_autovacuum, candidates_truncated,
  case
    when for_wraparound and not vacuum_in_progress then 'high'
    when do_vacuum and not vacuum_in_progress then 'medium'
    else 'ok'
  end as pg_diag_internal_severity,
  case
    when for_wraparound and not vacuum_in_progress then 'wraparound protection requires vacuum'
    when do_vacuum and not vacuum_in_progress then 'server reports vacuum eligibility without an active vacuum'
    else ''
  end as pg_diag_internal_reason
from pressure
order by score desc, relid
