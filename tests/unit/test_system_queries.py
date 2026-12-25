from __future__ import annotations

import pytest

from pg_diag.logscan.sanitize import sanitize_text
from pg_diag.logscan.system_queries import is_fast_system_query


@pytest.mark.parametrize("query", [
    "SELECT version();",
    "SELECT NOT pg_is_in_recovery()",
    "select pg_catalog.pg_is_in_recovery()",
    'SELECT "pg_catalog"."version"() AS "Server Version";',
    "/* health /* nested */ probe */ SELECT /* test */ NOT (pg_is_in_recovery()); -- end",
    "SELECT pg_is_in_recovery()::int AS role, pg_last_xact_replay_timestamp() replay_time",
    "SELECT pg_current_wal_lsn(), pg_current_wal_insert_lsn(), pg_current_wal_flush_lsn()",
    "SELECT pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()",
    "SELECT pg_is_wal_replay_paused(), pg_get_wal_replay_pause_state()",
    "SELECT pg_postmaster_start_time(), pg_conf_load_time(), pg_backend_pid()::pg_catalog.text",
    "SELECT current_database(), current_schema, CURRENT_USER, session_user, current_role",
    "SELECT inet_server_addr(), inet_server_port(), inet_client_addr(), inet_client_port()",
    "SELECT current_setting('server_version'), current_setting('transaction_read_only', true)",
    "SELECT current_setting($1, false), current_schemas(true)",
    "SELECT current_setting('custom.name; /* not a comment */ -- nor this')",
    "SELECT 1",
    "SELECT (1) AS alive;",
    "SELECT 1 -- probe\r, current_database()",
    "SHOW server_version;",
    "show transaction_read_only",
    "SHOW TRANSACTION ISOLATION LEVEL",
])
def test_recognizes_complete_lightweight_probes(query):
    assert is_fast_system_query(query)
    assert is_fast_system_query(sanitize_text(query))


@pytest.mark.parametrize("query", [
    None, "", "SELECT", "SELECT version(", "SELECT version() /* unfinished",
    "SELECT version(); SELECT pg_sleep(10)",
    "SELECT pg_is_in_recovery() FROM huge_table",
    "SELECT current_database(), count(*) FROM pg_stat_activity",
    "SELECT pg_catalog.pg_database_size(current_database())",
    "SELECT pg_sleep(1), version()",
    "SELECT public.version()",
    'SELECT "VERSION"()',
    "SELECT custom_probe(pg_is_in_recovery())",
    "SELECT current_setting(pg_read_file('file'))",
    "SELECT pg_is_in_recovery(pg_sleep(10))",
    "SELECT 'version()'",
    "SELECT $$pg_is_in_recovery()$$",
    "SELECT * FROM pg_stat_activity /* version() */",
    "SELECT version()::public.slow_type",
    "SELECT version() UNION SELECT version()",
    "SELECT 1 FROM generate_series(1, 1000000)",
    "SELECT 1 -- probe\rFROM huge_table",
    "SELECT 1 -- probe\r\nFROM huge_table",
    "SELECT 1, pg_advisory_lock(1)",
    "SELECT pg_backup_start('backup')",
    "SELECT pg_switch_wal()",
    "SHOW ALL",
    "SET application_name = 'version()'",
    "EXPLAIN SELECT version()",
    "SELECT version(),",
    "SELECT version() AS",
    "SELECT version()" + " " * 3000,
    "SELECT " + "(" * 40 + "version()" + ")" * 40,
])
def test_rejects_expensive_ambiguous_and_incomplete_sql(query):
    assert not is_fast_system_query(query)
