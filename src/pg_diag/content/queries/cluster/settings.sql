with base as (
  select
    name,
    setting as effective_setting,
    unit,
    category,
    vartype,
    pending_restart,
    -- The collector sets its guards (timeouts, read-only mode, search_path, application_name)
    -- in the connection startup packet. PostgreSQL then reports source 'client', or 'session'
    -- during a per-item timeout override, and reset_val holds the same startup value, so the
    -- server-side value of such a row is not visible from this session.
    case
      when source = 'client'
        or (
          source = 'session'
          and name in ('lock_timeout', 'statement_timeout', 'idle_in_transaction_session_timeout')
        )
        then 'collector session'
      else source
    end as effective_source,
    context,
    sourcefile,
    sourceline,
    boot_val,
    reset_val,
    (source = 'default') as is_default_bool
  from pg_settings
), with_numeric as (
  select
    *,
    case
      when effective_setting ~ '^-?[0-9]+(\.[0-9]+)?$' then effective_setting::numeric
      else null
    end as numeric_value
  from base
)
select
  name as setting_name,
  effective_setting as setting_value,
  case
    when numeric_value is null or numeric_value < 0 then null
    when unit = '8kB' then numeric_value * 8192
    when unit = 'kB' then numeric_value * 1024
    when unit = 'MB' then numeric_value * 1024 * 1024
    when unit = 'GB' then numeric_value * 1024 * 1024 * 1024
    when unit = 'B' then numeric_value
    when unit = 'ms' then numeric_value / 1000
    when unit = 's' then numeric_value
    when unit = 'min' then numeric_value * 60
    else numeric_value
  end as setting_normalized,
  case
    when numeric_value is null or numeric_value < 0 then null
    when unit in ('8kB', 'kB', 'MB', 'GB', 'B') then 'bytes'
    when unit in ('ms', 's', 'min') then 'seconds'
    when unit is null then 'none'
    else 'none'
  end as unit_normalized,
  case
    when numeric_value is null or numeric_value < 0 then null
    when unit in ('8kB', 'kB', 'MB', 'GB', 'B') then 'data_volume'
    when unit in ('ms', 's', 'min') then 'seconds'
    else 'measurement'
  end as quantity_normalized,
  unit as source_unit,
  pending_restart as pending_restart,
  category as category,
  vartype as vartype,
  effective_source as source,
  context,
  sourcefile,
  sourceline,
  boot_val,
  reset_val,
  is_default_bool as is_default,
  case
    when pending_restart then 'medium'
    when name = 'work_mem' and is_default_bool then 'medium'
    else 'ok'
  end as pg_diag_internal_severity,
  concat_ws(
    '; ',
    case when pending_restart then 'setting change is pending a PostgreSQL restart' end,
    case
      when name = 'work_mem' and is_default_bool
        then 'work_mem remains at the PostgreSQL default; validate it against the workload before tuning'
    end
  ) as pg_diag_internal_reason
from with_numeric
