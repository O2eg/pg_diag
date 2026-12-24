# Top System Queries By Duration

This instruction belongs to report item `server_log.top_system_duration_queries`.

## What this item shows

An independent top 100 of ordinary durations for lightweight system probes.
It uses the exact same query classifier as
`server_log.system_duration_queries`;
that instruction lists every supported function and SQL form.

- One row per SQL identity, database, user, application and exact logged stage.
- Groups are ranked by maximum duration, then total duration and occurrence
  count. A longer group evicts a shorter group beyond the 100-row limit.
- Application SQL cannot consume this item's rows. Both chart limits and the
  ordinary top-100 selection are independent of this table.
- Maximum and total duration, occurrences, first/last timestamps and
  count-completeness cover the group's full collected window before ranking.
- Query ID opens the shared sanitized SQL sample. Missing/zero native IDs use
  the same SQL hash as other log items.
- Omitted-group counters describe the table's own 100-row cap. Collection or
  report-memory limits remain visible separately through coverage warnings.

All matching logged durations are eligible, including millisecond records.
There is no extra duration threshold. The classifier requires complete SQL and
excludes table scans, arbitrary function calls and auto_explain plan records.

## What to watch

Compare the maximum with occurrences and total duration to distinguish isolated
delays from repeated observations. First/last timestamps describe the full group,
not the time of its maximum; use the chart tooltip for the selected event time.
Inspect database, user, application and stage before attributing the delay.

## Common fault causes

- Resource pressure or contention may delay lightweight system probes.
- Logging thresholds, sampling and inaccessible files may hide other events.
- SQL forms outside the conservative allowlist remain in the ordinary items.

## Automatic evaluation

Durations are evidence for review, not automatic proof of a particular fault.
Incomplete collection produces unknown severity. Display ranking caps report
omissions without claiming a collection failure.

Statement/execute, parse and bind remain separate groups; stages must not be
summed as independent executions or as end-to-end latency. This table is a
subset of the ordinary durations and may also overlap auto_explain observations.
Do not add counts across these items.

## Related report items

- [server_log.system_duration_queries](#item-server_log.system_duration_queries) — System-probe timeline and the complete classification list.
- [server_log.top_duration_queries](#item-server_log.top_duration_queries) — Independent top 100 of all ordinary duration groups.
- [server_log.lock_waits](#item-server_log.lock_waits) — Lock wait evidence.

## Checklist

- Check coverage, group omissions and the exact logged stage.
- Open Query ID and compare maximum, total, count and time range.
- Correlate the chart's event timestamps with waits and server/host evidence.
