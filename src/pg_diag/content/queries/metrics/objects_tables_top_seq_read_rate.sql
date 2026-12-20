select
  statement_timestamp() as snapshot_time,
  current_database() as datname,
  case when current_setting('server_version_num')::int >= 190000
    then (to_jsonb(st)->>'stats_reset')::timestamptz
    else (select stats_reset from pg_stat_database where datname = current_database())
  end as counter_epoch,
  st.relid,
  st.schemaname,
  st.relname,
  st.seq_tup_read::int8 as seq_tup_read
from pg_stat_all_tables st
join pg_class c on c.oid = st.relid
join pg_namespace n on n.oid = c.relnamespace
where n.nspname not in ('pg_catalog', 'information_schema')
  and n.nspname !~ '^pg_toast'
  and c.relkind in ('r', 'p', 'm')
order by st.seq_tup_read desc nulls last, st.schemaname, st.relname
limit 200
