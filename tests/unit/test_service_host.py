"""Local discovery must distinguish instances and unavailable metadata."""
from __future__ import annotations

import asyncio

import asyncpg
import pytest

from pg_diag.service import host


def test_postmaster_discovery_uses_pid_file_and_ignores_backend_titles(tmp_path):
    proc = tmp_path / 'proc'
    proc.mkdir()
    data = tmp_path / 'data'
    data.mkdir()
    (data / 'postmaster.pid').write_text(f'12\n{data}\n123\n5544\n/tmp\n127.0.0.1\n')
    (data / 'PG_VERSION').write_text('16\n')
    for pid, command in ((12, f'/usr/bin/postgres\0-D\0{data}\0'),
                         (13, 'postgres: checkpointer\0'), (14, '/usr/bin/postgres\0-p5545\0')):
        process = proc / str(pid)
        process.mkdir()
        (process / 'comm').write_text('postgres\n')
        (process / 'cmdline').write_bytes(command.encode())
        (process / 'cwd').symlink_to(data, target_is_directory=True)
    found, _ = host.discover(proc)
    instances = {item['pid']: item for item in found}
    assert set(instances) == {12, 14}
    assert instances[12]['port'] == 5544 and instances[12]['version'] == '16 (data directory)'
    assert instances[14]['port'] == 5545 and 'discovery_error' in instances[14]


@pytest.mark.parametrize('failed_query', ['slots', 'databases'])
def test_inventory_deduplicates_target_and_reports_query_errors(service_files, monkeypatch, failed_query):
    monkeypatch.setattr(host, 'discover', lambda: ([
        {'pid': 10, 'port': 5432, 'data_directory': '/data/a'},
        {'pid': 20, 'port': 5433, 'data_directory': '/data/b', 'socket_directory': '/tmp'}], []))
    monkeypatch.setattr(host, 'backend_parent', lambda pid: pid)
    connections = []
    class Connection:
        def __init__(self, db):
            self.port = db.get('port', 5432)
            self.closed = False
        async def fetchrow(self, sql):
            return {'version': '18.4' if self.port == 5432 else '16.10', 'cluster_name': f'cluster-{self.port}',
                    'port': self.port, 'in_recovery': self.port == 5433, 'backend_pid': 10 if self.port == 5432 else 20,
                    'address': '127.0.0.1', 'database': 'postgres', 'database_user': 'pgdiag'}
        async def fetchval(self, sql):
            return '/data/a' if self.port == 5432 else '/data/b'
        async def fetch(self, sql):
            if 'FROM pg_settings' in sql:
                return [('log_directory', 'log'), ('log_timezone', 'UTC'), ('logging_collector', 'on'), ('log_destination', 'csvlog')]
            databases = 'FROM pg_database' in sql
            if self.port == 5433 and databases == (failed_query == 'databases'):
                raise asyncpg.InsufficientPrivilegeError(f'{failed_query} cannot be read')
            if databases:
                return [{'name': 'app', 'total': 3, 'active': 1, 'idle': 1, 'idle_in_transaction': 1}]
            return [{'slot_name': 'replica_a', 'slot_type': 'physical', 'active': True}]
        def terminate(self):
            self.closed = True
    async def connect(**kwargs):
        assert kwargs['server_settings']['default_transaction_read_only'] == 'on'
        connection = Connection(kwargs)
        connections.append(connection)
        return connection
    monkeypatch.setattr(host.asyncpg, 'connect', connect)
    result = asyncio.run(host.Inventory(service_files).collect())
    assert len(result['instances']) == 2
    primary, standby = result['instances']
    assert primary['configured'] and primary['slots'][0]['slot_name'] == 'replica_a'
    assert standby['port'] == 5433 and standby['role'] == 'standby' and not standby['configured']
    assert standby[f'{failed_query}_error'] == f'{failed_query} cannot be read' and standby['status'] == 'connected'
    other_query = 'databases' if failed_query == 'slots' else 'slots'
    assert standby[other_query] and standby[f'{other_query}_error'] is None
    assert primary['databases'][0]['total'] == 3
    assert primary['log_directory'] == '/data/a/log'
    assert standby['log_directory'] == '/data/b/log'
    assert all(connection.closed for connection in connections)
    assert result['host']['hostname'] and result['host']['addresses']


def test_target_resolution_rechecks_identity_database_and_logs(service_files, monkeypatch):
    from pg_diag.service.common import ServiceError
    instance = {'id': 'configured', 'identity': 'identity-a', 'status': 'connected', 'host': '/tmp',
                'port': 5545, 'name': 'second', 'database_user': 'pgdiag', 'data_directory': '/data/b',
                'log_directory': '/data/b/log', 'log_timezone': 'UTC', 'logs_error': None,
                'databases': [{'name': '--strange / db?&<x>', 'allow_connections': True, 'can_connect': True}]}
    inventory = host.Inventory(service_files)
    async def get(*, fresh=False):
        assert fresh
        return {'instances': [instance]}
    inventory.get = get
    connections = []
    class Connection:
        def terminate(self):
            pass
    async def connect(**kwargs):
        connections.append(kwargs)
        return Connection()
    monkeypatch.setattr(host.asyncpg, 'connect', connect)
    async def run():
        selection = {'instance_id': 'configured', 'identity': 'identity-a', 'database': '--strange / db?&<x>'}
        target = await inventory.resolve_target(selection, logs=True)
        assert target['database'] == connections[0]['database'] == selection['database']
        assert connections[0]['host'] == '/tmp' and connections[0]['port'] == 5545
        for invalid in (None, {}, {**selection, 'host': 'remote'}, {**selection, 'database': ['postgres']}):
            with pytest.raises(ServiceError, match='Choose'):
                await inventory.resolve_target(invalid)
        for changes in ({'instance_id': 'missing'}, {'identity': 'stale'}, {'database': 'missing'}):
            with pytest.raises(ServiceError):
                await inventory.resolve_target({**selection, **changes})
        instance['databases'][0]['can_connect'] = False
        with pytest.raises(ServiceError, match='does not allow'):
            await inventory.resolve_target(selection)
        instance['databases'][0]['can_connect'] = True
        instance['log_directory'] = '/other/logs'
        with pytest.raises(ServiceError, match='original target settings changed'):
            await inventory.resolve_target(selection, previous=target)
        instance['logs_error'] = 'Not readable'
        with pytest.raises(ServiceError, match='Not readable'):
            await inventory.resolve_target(selection, logs=True)
        assert (await inventory.resolve_target(selection))['database'] == selection['database']
    asyncio.run(run())


def test_cli_arguments_keep_target_names_literal(service_files, tmp_path):
    from pg_diag.cli import build_parser
    from pg_diag.service.runner import argv_for
    target = {'host': '/tmp', 'port': 5545, 'database': '--strange / db?&<x>',
              'log_directory': '/different/logs', 'log_timezone': 'UTC'}
    profile = {'command': 'one-shot', 'selection': {'all': True}, 'parameters': {'output_format': ['json']}}
    args = argv_for(service_files, profile, tmp_path, target)
    parsed = build_parser().parse_args(args[1:])
    assert parsed.database == target['database'] and parsed.port == target['port']
    assert parsed.host == target['host']
    profile.update(command='logs', log_source='instance')
    parsed = build_parser().parse_args(argv_for(service_files, profile, tmp_path, target)[1:])
    assert parsed.log_dir == target['log_directory'] and parsed.log_timezone == 'UTC'
