# Diagnostic presets

The example [automation.yaml](../examples/service/automation.yaml) contains 34
editable profiles for DBA, developer and security workflows. Fourteen existing
profiles have shared `DBA / Dev` or `DBA / Dev / Security` labels, and four dedicated
`Dev` profiles cover functions, bulk writes, schema checks and recorded plans.
Audience labels help choose a starting point and do not change reader/writer
permissions. Shared profiles retain their IDs and collector selections, so
existing automation rules keep the same behavior. The **Preset**
selector on **New report**, the default profile and automation rules all read the
same `profiles` mapping. Existing installations can copy missing entries from the
example into their own YAML, or edit it through **Settings → Automation YAML**;
upgrading the package does not overwrite local profiles or rules.

All profiles produce HTML and JSON. The full report retains DDL extraction and
10 minutes of server logs. Targeted profiles disable DDL extraction and
incidental server-log collection; the authentication-failures and recorded-plans
profiles explicitly read the selected instance's logs for the last 10 minutes.
Snapshot profiles observe for 300 seconds at a 5-second interval. For debugging,
change the duration to 30 seconds in the form without saving over the preset.
Current-state profiles use `one-shot`, without an observation wait.

Presets select diagnostic collectors; they do not change database configuration,
permissions or data. SQL checks run against the selected database, with
cluster-wide catalogs/settings where applicable. Logs and OS checks describe the
instance/host. Changing a preset preserves the instance/database selection.
Regular tables, including maintenance-progress tables, capture a point in time;
charts and deltas cover the observation window.

Some checks need PostgreSQL-version-specific views, privileges or existing
extensions (for example `pg_stat_statements` or `pg_buffercache`). Missing
prerequisites appear in collection output/report status; choosing a preset does
not install extensions. Security results are evidence for review, not a
compliance certificate. Ownership/ACL drift checks compare catalog relationships,
not a saved historical baseline. Password checks report metadata and findings,
not password hashes.

## Choosing a preset as a developer

| Application symptom or task | Preset(s) | What to inspect |
| --- | --- | --- |
| Slow endpoint, frequent SQL, suspected ORM N+1 | `sql_hotspots_5m`, `cpu_sql_5m` | Call counts, total/mean execution time, planning and I/O deltas. High call counts are a clue; correlate with request traces to confirm N+1. |
| Hanging requests, deadlocks or migration blocking | `locks_now`, `waits_5m`, `transactions_now` | Blocking tree, waits and long/idle transactions. |
| Connection-pool exhaustion or leaked transactions | `connections_now`, `transactions_now` | Database connections, per-role usage and idle sessions. Application-side pool queue/wait time needs application telemetry. |
| Too many scans, missing indexes, bad constraints | `tables_5m`, `indexes_now` | Table access/DML, index usage, FK support and invalid/unvalidated objects. |
| Sort/hash spills or temporary-file growth | `io_5m` | SQL temp/shared I/O, database temp bytes and storage latency. |
| Expensive PL/pgSQL or other database functions | `dev_functions_5m` | Function calls, total/self time and interval deltas. `track_functions` must already cover the functions; inlined SQL functions may be absent. |
| Bulk INSERT/UPDATE, UPSERT or excessive WAL | `dev_bulk_writes_5m` | DML, table/index I/O, SQL WAL and HOT versus total update rates. HOT is an event rate, not a percentage; compare both update series. |
| Check database state after a schema migration | `dev_schema_now` | Invalid indexes, unvalidated constraints, FK indexes, missing keys, disabled user triggers and sequence headroom. This inspects current catalogs; it does not compare migration files or a historical schema. |
| Inspect recorded execution plans and SQL timeouts | `dev_recorded_plans` | Plans already logged by `auto_explain`, query-resource events and terminations. No plans appear unless logging was already configured and matching events exist in the selected window; the preset does not run EXPLAIN/ANALYZE or enable logging. |
| Permission denied, unexpected RLS visibility or SECURITY DEFINER behavior | `security_privileges_now`, `security_rls_definer_now`, `security_ownership_now` | Grants, owners, policies and privileged functions. Catalog findings need verification using the application's role/session context. |
| Application login errors | `security_auth_failures`, `logs_recent` | Authentication failures and surrounding server-log events. |

## Full catalog

| Profile ID | Audience | Task and scope | Collection |
| --- | --- | --- | --- |
| `full_5m` | DBA | Complete compatible diagnostic report, including DDL and recent logs | 5-minute snapshots; 10 minutes of logs |
| `tables_5m` | DBA / Dev | Table DML, scans, I/O and workload rates | 5-minute snapshots |
| `cpu_sql_5m` | DBA / Dev | CPU, SQL and waits selected by tags | 5-minute snapshots |
| `waits_5m` | DBA / Dev | Sessions, wait sampling, blocking tree and deadlock counters | 5-minute snapshots |
| `locks_now` | DBA / Dev | Current lock waits and blocking tree | Current state |
| `logs_recent` | DBA / Dev | All compatible server-log diagnostics | Last 10 minutes of logs |
| `health_now` | DBA | Health and capacity: database/disk size, connection pressure, sequence and transaction ID headroom, configuration errors | Current state |
| `connections_now` | DBA / Dev | Connection exhaustion: session states, backend activity, role usage and connection limits | Current state |
| `transactions_now` | DBA / Dev | Long/idle transactions, prepared transactions, blockers and retained xmin | Current state |
| `sql_hotspots_5m` | DBA / Dev | SQL hotspots: execution/planning time, calls, shared/temp I/O and WAL deltas | 5-minute snapshots |
| `io_5m` | DBA / Dev | Storage latency/throughput, PostgreSQL I/O and temporary-file pressure | 5-minute snapshots |
| `memory_5m` | DBA | RAM/swap, container limits, huge pages, buffer-cache residency and dirty buffers | 5-minute snapshots |
| `wal_checkpoints_5m` | DBA | WAL generation, archive failures, checkpoint timing and background-writer pressure | 5-minute snapshots |
| `replication_5m` | DBA | Physical/logical replication progress, sender/replay lag and recovery/subscription conflicts | 5-minute snapshots |
| `slots_now` | DBA | Replication-slot retention, capacity, senders and xmin blockers | Current state |
| `vacuum_5m` | DBA | Autovacuum backlog, current maintenance progress and table-maintenance/DML deltas | 5-minute snapshots |
| `wraparound_now` | DBA | Transaction ID age, old transactions, prepared transactions and slots blocking cleanup | Current state |
| `bloat_now` | DBA | Table/index size, bloat candidates and filesystem capacity; estimates, not a page-level bloat scan | Current state |
| `indexes_now` | DBA / Dev | Invalid/duplicate/redundant indexes, FK support, constraints and collation mismatches | Current state |
| `configuration_now` | DBA | Version/EOL, settings, pending restart, configuration errors, extensions and collations | Current state |
| `dev_functions_5m` | Dev | Function calls, total/self time and SQL/function interval costs; requires existing function tracking | 5-minute snapshots |
| `dev_bulk_writes_5m` | Dev | Bulk-write DML/I/O, index activity, WAL generation and HOT versus total update rates | 5-minute snapshots |
| `dev_schema_now` | Dev | Current migration-related catalog checks: indexes, constraints, triggers, sequences and blocking | Current state |
| `dev_recorded_plans` | Dev | Existing auto_explain plans, query resource events and termination events from instance logs | Last 10 minutes of logs |
| `security_baseline_now` | Security | Broad review of the installed Security-tagged checks; server-log collection is disabled | Current state |
| `security_roles_now` | Security | Privileged/login roles, inherited membership, ADMIN OPTION, password metadata and per-role settings | Current state |
| `security_auth_now` | Security | Authentication methods, broad/generic HBA rules, identity maps and remote superuser exposure | Current state |
| `security_tls_now` | Security | Listening interfaces, TLS settings/ciphers, connection encryption, socket and TLS-key permissions | Current state |
| `security_privileges_now` | DBA / Dev / Security | Database/schema/object/column/default privileges, PUBLIC exposure and grant options | Current state |
| `security_rls_definer_now` | DBA / Dev / Security | Row-level security, policies, SECURITY DEFINER ownership/EXECUTE grants and risky extensions | Current state |
| `security_ownership_now` | DBA / Dev / Security | Owner/ACL inconsistencies across schemas, tables, sequences, extensions, publications and subscriptions | Current state |
| `security_os_now` | Security | PGDATA/config/keys/logs/backups, executable paths, OS group/sudo/service policy and secret-file exposure | Current state |
| `security_audit_now` | Security | Security logging, pgAudit, replication-command logging and configuration application | Current state |
| `security_auth_failures` | DBA / Dev / Security | Authentication failures and surrounding error/warning chronology from the selected instance logs | Last 10 minutes of logs |
