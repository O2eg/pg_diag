"""Opt-in real local PostgreSQL tests; creates and stops its own temporary cluster."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from pg_diag.service.config import load_settings, read_yaml
from pg_diag.service.metrics import Metrics
from pg_diag.service.runner import Runtime
from pg_diag.service.state import State

pytestmark = pytest.mark.skipif(os.environ.get('PG_DIAG_SERVICE_INTEGRATION') != '1',
                               reason='set PG_DIAG_SERVICE_INTEGRATION=1 for a temporary local cluster')


@pytest.fixture
def local_postgres(service_files, monkeypatch):
    binary = Path(os.environ.get('PG_DIAG_SERVICE_PG_BIN', '/usr/lib/postgresql/18/bin'))
    if not binary.joinpath('initdb').is_file():
        pytest.skip('Set PG_DIAG_SERVICE_PG_BIN to a PostgreSQL bin directory')
    # Host items discover pg_config through PATH, independently of pg_ctl.
    monkeypatch.setenv('PATH', str(binary), prepend=os.pathsep)
    base = service_files.path.parent
    data = base / 'cluster'
    subprocess.run([str(binary / 'initdb'), '-D', str(data), '-U', 'diag_test', '-A', 'trust',
                    '--no-locale', '-E', 'UTF8'], check=True, capture_output=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    with (data / 'postgresql.conf').open('a') as config:
        config.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\nunix_socket_directories=''\n"
                     "logging_collector=on\nlog_destination='csvlog'\nlog_min_duration_statement=0\n")
    subprocess.run([str(binary / 'pg_ctl'), '-D', str(data), '-l', str(base / 'postgres.log'), '-w', 'start'],
                   check=True, capture_output=True)
    cfg = yaml.safe_load(service_files.path.read_text())
    cfg['database'] = {'host': '127.0.0.1', 'port': port, 'user': 'diag_test', 'database': 'postgres'}
    cfg['log_sources']['postgres_csv']['directory'] = str(data / 'log')
    service_files.path.write_text(yaml.safe_dump(cfg))
    try:
        yield load_settings(service_files.path)
    finally:
        subprocess.run([str(binary / 'pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                       check=True, capture_output=True)


async def eventually(fn, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await fn()
        if value:
            return value
        await asyncio.sleep(.1)
    raise AssertionError('Timed out waiting for PostgreSQL/service state')


def test_inventory_two_real_clusters_and_replication_slots(local_postgres):
    import asyncpg
    from pg_diag.service.host import Inventory
    binary = Path('/usr/lib/postgresql/16/bin')
    if not (binary / 'initdb').is_file():
        binary = Path(os.environ.get('PG_DIAG_SERVICE_PG_BIN', '/usr/lib/postgresql/18/bin'))
    data = local_postgres.path.parent / 'second-cluster'
    subprocess.run([str(binary / 'initdb'), '-D', str(data), '-U', 'diag_test', '-A', 'trust',
                    '--no-locale', '-E', 'UTF8'], check=True, capture_output=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    with (data / 'postgresql.conf').open('a') as config:
        config.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\nunix_socket_directories=''\ncluster_name='inventory_second'\n"
                     f"logging_collector=on\nlog_destination='csvlog'\nlog_directory='{data.parent}/second-logs'\nlog_min_duration_statement=0\n")
    subprocess.run([str(binary / 'pg_ctl'), '-D', str(data), '-l', str(data.parent / 'second.log'), '-w', 'start'],
                   check=True, capture_output=True)
    async def check():
        first = await asyncpg.connect(**local_postgres.database)
        second = await asyncpg.connect(**{**local_postgres.database, 'port': port})
        sessions = []
        active = None
        runtime = None
        try:
            await first.execute("SELECT pg_create_physical_replication_slot('inventory_first')")
            await second.execute("SELECT pg_create_physical_replication_slot('inventory_second')")
            await first.execute('CREATE DATABASE inventory_busy')
            await first.execute('CREATE DATABASE inventory_empty')
            await second.execute('CREATE DATABASE inventory_busy')
            await second.execute('CREATE DATABASE "--strange / db?&<x>"')
            for session_port in [local_postgres.database['port']] * 5 + [port]:
                sessions.append(await asyncpg.connect(**{**local_postgres.database, 'port': session_port,
                                                        'database': 'inventory_busy'}))
            await sessions[2].execute('BEGIN')
            await sessions[3].execute('BEGIN')
            with pytest.raises(asyncpg.DivisionByZeroError):
                await sessions[3].execute('SELECT 1/0')
            active = asyncio.create_task(sessions[4].execute('SELECT pg_sleep(30)'))
            async def active_started():
                return await first.fetchval("SELECT state = 'active' FROM pg_stat_activity WHERE pid = $1",
                                            sessions[4].get_server_pid())
            await eventually(active_started)
            result = await Inventory(local_postgres).collect()
            ours = {item['port']: item for item in result['instances'] if item.get('data_directory') in
                    (str(data), str(data.parent / 'cluster'))}
            assert len(ours) == 2, result
            current, other = ours[local_postgres.database['port']], ours[port]
            assert current['configured'] and not other['configured']
            assert current['version'] == await first.fetchval('SHOW server_version')
            assert other['version'] == await second.fetchval('SHOW server_version')
            assert other['name'] == 'inventory_second'
            assert current['log_directory'] == str(data.parent / 'cluster' / 'log')
            assert other['log_directory'] == str(data.parent / 'second-logs')
            assert not current['logs_error'] and not other['logs_error']
            assert [slot['slot_name'] for slot in current['slots']] == ['inventory_first']
            assert [slot['slot_name'] for slot in other['slots']] == ['inventory_second']
            databases = {db['name']: db for db in current['databases']}
            counts = ('total', 'active', 'idle', 'idle_in_transaction', 'idle_in_transaction_aborted', 'other', 'hidden')
            assert [databases['inventory_busy'][k] for k in counts] == [5, 1, 2, 2, 1, 0, 0]
            assert all(databases['inventory_empty'][k] == 0 for k in counts)
            assert databases['template0']['is_template'] and not databases['template0']['allow_connections']
            assert databases['postgres']['total'] == 1  # excludes the inventory observer
            other_busy = next(db for db in other['databases'] if db['name'] == 'inventory_busy')
            assert [other_busy[k] for k in counts] == [1, 0, 1, 0, 0, 0, 0]
            await first.execute('CREATE ROLE inventory_limited LOGIN')
            limited = await Inventory(local_postgres).inspect({}, {**local_postgres.database, 'user': 'inventory_limited'})
            hidden = next(db for db in limited['databases'] if db['name'] == 'inventory_busy')
            assert hidden['hidden'] == 5 and hidden['total'] == 0  # unknown types must not become zero load
            assert limited['databases_error'] is None
            inventory = Inventory(local_postgres)
            selection = {'instance_id': other['id'], 'identity': other['identity'], 'database': '--strange / db?&<x>'}
            target = await inventory.resolve_target(selection)
            runtime = Runtime(local_postgres, 'web')
            runtime.start()
            profile = {'label': 'Explicit second instance', 'command': 'one-shot', 'timeout': '30s',
                       'selection': {'item_ids': ['overview.server_version']},
                       'parameters': {'output_format': ['json'], 'log_depth_time_min': 0, 'disable_ddl': True}}
            for mode in ('one-shot', 'logs'):
                if mode == 'logs':
                    target = await inventory.resolve_target(selection, logs=True)
                    profile = {'command': 'logs', 'timeout': '30s', 'log_source': 'instance',
                               'selection': {'all': True}, 'parameters': {'output_format': ['json'], 'log_depth_time_min': 1}}
                job = runtime.submit(profile, 'integration', target=target)
                async def complete():
                    current_job = runtime.state.job(job['id'])
                    return current_job if current_job['phase'] == 'finished' else None
                finished = await eventually(complete)
                assert finished['result'] in ('success', 'item_errors'), finished
                import tarfile
                with tarfile.open(runtime.archives.path(job['id'])) as archive:
                    manifest = json.load(archive.extractfile('manifest.json'))
                    artifact = json.load(archive.extractfile('report.json'))
                assert manifest['target']['port'] == port
                assert manifest['target']['database'] == selection['database']
                assert manifest['target']['log_directory'] == other['log_directory']
                if mode == 'one-shot':
                    assert selection['database'] in json.dumps(artifact['runtime']), artifact['runtime']
                else:
                    assert other['log_directory'] in json.dumps(artifact), 'Logs must come from the second instance'
            await second.execute('DROP DATABASE "--strange / db?&<x>"')
            from pg_diag.service.common import ServiceError
            with pytest.raises(ServiceError, match='missing'):
                await inventory.resolve_target(selection)
            print(json.dumps({'instances': [{k: i.get(k) for k in ('name', 'port', 'version', 'configured', 'slots', 'databases')} for i in ours.values()]}))
        finally:
            if runtime:
                runtime.stop()
            if active:
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)
            for session in sessions:
                await session.close()
            await first.close()
            await second.close()
    try:
        asyncio.run(check())
    finally:
        subprocess.run([str(binary / 'pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'], check=True, capture_output=True)


def test_real_metrics_wait_age_and_visibility(local_postgres):
    import asyncpg
    from pg_diag.service.config import METRICS

    async def run():
        holder = await asyncpg.connect(**local_postgres.database)
        waiter = await asyncpg.connect(**local_postgres.database)
        metrics = Metrics(local_postgres)
        blocked = None
        try:
            await holder.execute('SELECT pg_advisory_lock(918271)')
            blocked = asyncio.create_task(waiter.execute('SELECT pg_advisory_lock(918271)'))
            await asyncio.sleep(.25)
            sample = await metrics.sample(set(METRICS), 2)
            assert sample['pg.active_sessions'] >= 1 and sample['pg.waiting_sessions'] >= 1
            assert sample['pg.lock_waiting_sessions'] == 1
            assert sample['pg.lock_wait_max_seconds'] >= .2
            assert metrics.status['lock_age_source'] == ['waitstart']
            sample = await metrics.sample(set(METRICS), 2)
            assert 0 <= sample['host.cpu_busy_pct'] <= 100
            assert 0 < sample['host.memory_available_pct'] <= 100
            metrics.waitstart = False
            metrics.observed.clear()
            sample = await metrics.sample(set(METRICS), 2)
            assert sample['pg.lock_wait_max_seconds'] < .1
            await asyncio.sleep(.25)
            sample = await metrics.sample(set(METRICS), 2)
            assert sample['pg.lock_wait_max_seconds'] >= .2
            assert metrics.status['lock_age_source'] == ['observed']
            # Removing the lock-age rule must break its fallback observation even
            # if other PostgreSQL metrics keep the observer connection alive.
            await metrics.sample({'pg.active_sessions'}, 2)
            sample = await metrics.sample(set(METRICS), 2)
            assert sample['pg.lock_wait_max_seconds'] < .1
            await holder.execute('SELECT pg_advisory_unlock_all()')
            await blocked
            await waiter.execute('SELECT pg_advisory_unlock_all()')
            sample = await metrics.sample(set(METRICS), 2)
            assert sample['pg.lock_wait_max_seconds'] == 0 and not metrics.observed
            await holder.execute('SELECT pg_advisory_lock(918272)')
            blocked = asyncio.create_task(waiter.execute('SELECT pg_advisory_lock(918272)'))
            await asyncio.sleep(.15)
            sample = await metrics.sample(set(METRICS), 2)
            assert sample['pg.lock_wait_max_seconds'] < .1  # same backend, new lock
            await holder.execute('CREATE ROLE diag_limited LOGIN')
            limited = Metrics(replace(local_postgres, database={**local_postgres.database, 'user': 'diag_limited'}))
            try:
                sample = await limited.sample({'pg.active_sessions'}, 2)
                assert sample['pg.active_sessions'] is None
                assert 'PermissionError' in limited.status['errors']['database']
            finally:
                await limited.close()
        finally:
            await holder.close()
            if blocked:
                await blocked
            await waiter.close()
            await metrics.close()
    asyncio.run(run())


@pytest.mark.parametrize('privilege_change', ['noinherit', 'revoke'])
def test_observer_requires_effective_privileges_on_every_sample(local_postgres, privilege_change):
    import asyncpg

    async def run():
        admin = await asyncpg.connect(**local_postgres.database)
        metrics = Metrics(replace(local_postgres, database={**local_postgres.database, 'user': 'diag_observer'}))
        try:
            await admin.execute('CREATE ROLE diag_observer LOGIN ' +
                                ('NOINHERIT' if privilege_change == 'noinherit' else 'INHERIT'))
            await admin.execute('GRANT pg_read_all_stats TO diag_observer')
            wanted = {'pg.active_sessions', 'pg.lock_wait_max_seconds'}
            if privilege_change == 'revoke':
                sample = await metrics.sample(wanted, 2)
                assert all(value is not None for value in sample.values())
                await admin.execute('REVOKE pg_read_all_stats FROM diag_observer')
            sample = await metrics.sample(wanted, 2)
            assert all(value is None for value in sample.values()), sample
            assert 'PermissionError' in metrics.status['errors']['database']
        finally:
            await metrics.close()
            await admin.close()
    asyncio.run(run())


def test_real_daemon_trigger_parallel_collection_and_owner_death(local_postgres):
    import asyncpg
    from pg_diag.service.common import is_alive

    cfg = read_yaml(local_postgres.automation_file.read_text())
    cfg['sampling'] = {'interval': '1s', 'timeout': '1s', 'max_gap': '3s'}
    cfg['profiles']['waits_5m']['parameters']['duration_seconds'] = 30
    rule = cfg['rules'][1]
    rule.update(enabled=True, **{'for': '0s'})
    rule['condition']['value'] = .2
    cfg['rules'] = [rule]
    local_postgres.automation_file.write_text(yaml.safe_dump(cfg))
    state = State(local_postgres.data_dir)

    async def run():
        holder = await asyncpg.connect(**local_postgres.database)
        waiter = await asyncpg.connect(**local_postgres.database)
        daemon = None
        owner = None
        blocked = None
        try:
            await holder.execute('SELECT pg_advisory_lock(918273)')
            blocked = asyncio.create_task(waiter.execute('SELECT pg_advisory_lock(918273)'))
            daemon = subprocess.Popen([sys.executable, '-m', 'pg_diag.service.daemon', '--config', str(local_postgres.path)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            async def automatic_job():
                jobs = state.jobs()
                return jobs[0] if jobs and jobs[0]['phase'] == 'collecting' else None
            automatic = await eventually(automatic_job)
            assert automatic['trigger']['rule_id'] == 'long_lock_wait'
            owner_code = '''
import json, sys, time
from pg_diag.service.config import load_settings
from pg_diag.service.runner import Runtime
r=Runtime(load_settings(sys.argv[1]), 'web')
r.start()
r.submit(json.loads(sys.argv[2]), 'writer')
while True: r.tick(); time.sleep(.1)
'''
            owner = subprocess.Popen([sys.executable, '-c', owner_code, str(local_postgres.path),
                                      json.dumps(cfg['profiles']['waits_5m'])])
            async def two_collectors():
                count = await holder.fetchval("SELECT count(*) FROM pg_stat_activity WHERE application_name='pg_diag'")
                jobs = state.jobs()
                return jobs if count >= 2 and len(jobs) == 2 else None
            jobs = await eventually(two_collectors)
            manual = next(j for j in jobs if j['source'] == 'web')
            owner.kill()
            owner.wait(timeout=5)
            async def stopped():
                job = state.job(manual['id'])
                return job if job['phase'] == 'finished' else None
            interrupted = await eventually(stopped)
            assert interrupted['result'] == 'interrupted', interrupted
            assert not any(is_alive(p) for p in manual.get('descendants', []))
            assert state.job(automatic['id'])['phase'] == 'collecting'
            async def one_collector():
                return await holder.fetchval("SELECT count(*)=1 FROM pg_stat_activity WHERE application_name='pg_diag'")
            await eventually(one_collector)
            async def completed():
                job = state.job(automatic['id'])
                return job if job['phase'] == 'finished' else None
            job = await eventually(completed, 65)
            assert job['result'] in ('success', 'item_errors'), job
            assert job['archive_status'] == 'ready', job
            runtime = Runtime(local_postgres, 'web')
            manifest = runtime.archives.verify(runtime.archives.path(job['id']))
            assert {'report.json', 'report.html', 'trigger.json'} <= {f['name'] for f in manifest['files']}
            assert manifest['missing_outputs'] == []
            await asyncio.sleep(2)
            assert len(state.jobs()) == 2  # continuously high condition never queues another job
            assert await holder.fetchval("SELECT count(*)=0 FROM pg_stat_activity WHERE application_name='pg_diag'")
        finally:
            if owner and owner.poll() is None:
                owner.kill()
                owner.wait(timeout=5)
            if daemon:
                daemon.send_signal(signal.SIGTERM)
                _, stderr = daemon.communicate(timeout=30)
                assert daemon.returncode == 0, stderr.decode()
            await holder.close()
            if blocked:
                await blocked
            await waiter.close()
    asyncio.run(run())


def test_real_full_report_and_other_cli_modes(local_postgres):
    import tarfile
    import asyncpg

    async def prepare_full_report():
        conn = await asyncpg.connect(**local_postgres.database)
        try:
            # Buffer-cache items intentionally fail when their extension is missing.
            await conn.execute("create extension pg_buffercache")
        finally:
            await conn.close()

    asyncio.run(prepare_full_report())
    cfg = read_yaml(local_postgres.automation_file.read_text())
    runtime = Runtime(local_postgres, 'web')
    runtime.start()
    try:
        for profile_id in ('full_5m', 'locks_now', 'logs_recent'):
            profile = cfg['profiles'][profile_id]
            if profile['command'] == 'snapshots':
                profile['parameters']['duration_seconds'] = 30
            profile['timeout'] = '180s'
            job = runtime.submit(profile, 'integration')
            deadline = time.monotonic() + 200
            while time.monotonic() < deadline:
                runtime.tick()
                job = runtime.state.job(job['id'])
                if job['phase'] == 'finished':
                    break
                time.sleep(.1)
            assert job['phase'] == 'finished', job
            assert job['result'] in ('success', 'item_errors'), job
            assert job['archive_status'] == 'ready', job
            archive = runtime.archives.path(job['id'])
            manifest = runtime.archives.verify(archive)
            assert not manifest['missing_outputs']
            with tarfile.open(archive) as source:
                artifact = json.load(source.extractfile('report.json'))
            errors = {key: item.get('reason') for key, item in artifact['items'].items()
                      if item['collection_status'] == 'error'}
            assert not errors, errors
            assert job['result'] == 'success', job
            assert any(item.get('result') for item in artifact['items'].values())
            print(f"{profile_id}: {job['result']}, {len(artifact['items'])} items, {archive.stat().st_size} compressed bytes")
    finally:
        runtime.stop()


@pytest.mark.skipif(os.environ.get('PG_DIAG_SERVICE_LOAD_TESTS') != '1',
                   reason='set PG_DIAG_SERVICE_LOAD_TESTS=1 for the bounded pgbench probe')
def test_observer_cost_and_two_collectors_under_load(local_postgres):
    import re
    from pg_diag.service.config import METRICS
    binary = Path(os.environ.get('PG_DIAG_SERVICE_PG_BIN', '/usr/lib/postgresql/18/bin')) / 'pgbench'
    db = local_postgres.database
    connection = ['-h', db['host'], '-p', str(db['port']), '-U', db['user'], db['database']]
    subprocess.run([str(binary), '-i', '-s', '1', *connection], check=True, capture_output=True)
    async def run():
        metrics = Metrics(local_postgres)
        web, daemon = Runtime(local_postgres, 'web'), Runtime(local_postgres, 'daemon')
        web.start()
        daemon.start()
        results = {}
        try:
            cfg = read_yaml(local_postgres.automation_file.read_text())
            profile = cfg['profiles']['waits_5m']
            profile['parameters']['duration_seconds'] = 30
            for phase in ('baseline', 'observer', 'two_collectors'):
                cpu = time.process_time()
                durations = []
                children = []
                if phase == 'two_collectors':
                    for runtime in (web, daemon):
                        started = time.monotonic()
                        job = runtime.submit(profile, 'load-test')
                        async def collecting():
                            return runtime.state.job(job['id'])['phase'] == 'collecting'
                        await eventually(collecting)
                        children.append(job['id'])
                        results[f'{runtime.slot}_startup_ms'] = round((time.monotonic() - started) * 1000, 2)
                process = await asyncio.create_subprocess_exec(str(binary), '-S', '-c', '2', '-j', '1', '-T', '10',
                    *connection, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                output_task = asyncio.create_task(process.communicate())
                while not output_task.done():
                    if phase != 'baseline':
                        start = time.monotonic()
                        values = await metrics.sample(set(METRICS), 2)
                        durations.append((time.monotonic() - start) * 1000)
                        assert not metrics.status['errors'], metrics.status
                        assert values['pg.active_sessions'] is not None
                    await asyncio.sleep(1)
                stdout, stderr = await output_task
                assert process.returncode == 0, stderr.decode()
                text = stdout.decode()
                results[phase] = {'tps': float(re.search(r'tps = ([\d.]+)', text)[1]),
                                  'observer_mean_ms': round(sum(durations) / len(durations), 3) if durations else None,
                                  'owner_cpu_seconds': round(time.process_time() - cpu, 3)}
                for job_id in children:
                    web.state.cancel(job_id, 'load-test')
                for job_id in children:
                    async def finished():
                        return web.state.job(job_id)['phase'] == 'finished'
                    await eventually(finished)
            print(json.dumps(results, sort_keys=True))
            (local_postgres.path.parent / 'load-results.json').write_text(json.dumps(results, indent=2))
        finally:
            await metrics.close()
            web.stop()
            daemon.stop()
    asyncio.run(run())
