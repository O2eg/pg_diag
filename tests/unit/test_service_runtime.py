"""Exercise actual supervisors, independent sessions and owner-pipe lifetime."""
from __future__ import annotations

import json
import asyncio
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from pg_diag import __version__
from pg_diag.service.common import ServiceError, digest, is_alive
from pg_diag.service.control import DaemonControl
from pg_diag.service.config import load_settings
from pg_diag.service.runner import Runtime
from pg_diag.service.state import State


def wait_for(fn, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(.05)
    raise AssertionError('Timed out waiting for service state')


@pytest.fixture
def fake_service(service_files):
    base = service_files.path.parent
    cli = base / 'fake-diag'
    cli.write_text(f'''#!{sys.executable}
import os, sys, time, signal, subprocess
from pathlib import Path
if '--version' in sys.argv:
    print('pg-diag {__version__}')
    sys.exit(0)
base = Path(__file__).parent
work = Path(sys.argv[sys.argv.index('--out') + 1])
work.mkdir(parents=True, exist_ok=True)
if (base / 'hold').exists():
    code = 'import signal,time; signal.signal(signal.SIGINT, signal.SIG_IGN); signal.signal(signal.SIGTERM, signal.SIG_IGN); print("DESCENDANT_READY", flush=True); time.sleep(120)'
    child = subprocess.Popen([sys.executable, '-c', code], start_new_session=True)
    (work / 'nested.pid').write_text(str(child.pid))
print('progress=37% fixture output', flush=True)
print('fixture stderr', file=sys.stderr, flush=True)
while (base / 'hold').exists(): time.sleep(.1)
time.sleep(.05)
(work / 'report.html').write_text('<html><body>fixture report</body></html>')
print('progress=100% fixture complete', flush=True)
''')
    cli.chmod(0o700)
    cfg = yaml.safe_load(service_files.path.read_text())
    cfg['pg_diag']['executable'] = str(cli)
    service_files.path.write_text(yaml.safe_dump(cfg))
    return load_settings(service_files.path)


PROFILE = {'command': 'one-shot', 'timeout': '30s', 'selection': {'all': True},
           'parameters': {'output_format': ['html'], 'disable_ddl': True}}


def test_fast_job_persists_final_progress(fake_service):
    runtime = Runtime(fake_service, 'web')
    runtime.start()
    try:
        job = runtime.submit(PROFILE, 'writer')
        finished = wait_for(lambda: (current if (current := runtime.state.job(job['id']))['phase'] == 'finished' else None))
        assert finished['result'] == 'success'
        assert finished['progress'] == 100
        events = [json.loads(line) for line in (fake_service.data_dir / 'work' / job['id'] / 'events.jsonl').read_text().splitlines()]
        assert finished['last_message_at'] == events[-1]['time']
    finally:
        runtime.stop()


def test_daemon_control_detaches_and_applies_exact_revision_without_restart(fake_service):
    runtime = Runtime(fake_service, 'web')
    control = DaemonControl(runtime)
    cfg = runtime.config.load()
    cfg['sampling'] = {'interval': '600s', 'timeout': '1s', 'max_gap': '600s'}
    revision = runtime.config.save(yaml.safe_dump(cfg), runtime.config.revision, 'writer')
    children = []
    try:
        control.request('start', 'writer', revision)
        children = list(control.children)
        status = wait_for(lambda: (s if (s := control.status())['in_sync'] else None))
        identity = status['owner']['identity']
        assert control.request('start', 'writer', revision)['owner']['identity'] == identity
        # A new web owner can control the same standalone daemon.
        runtime.stop()
        control = DaemonControl(Runtime(fake_service, 'web'))
        assert control.status()['running']
        cfg['rules'][0]['id'] = 'edited_rule'
        changed = runtime.config.save(yaml.safe_dump(cfg), revision, 'writer')
        assert not control.status()['in_sync']
        with pytest.raises(ServiceError, match='changed'):
            control.request('apply', 'writer', revision)
        control.request('apply', 'writer', changed)
        status = wait_for(lambda: (s if (s := control.status())['command_result'].get('state') == 'applied' else None), timeout=5)
        assert status['in_sync'] and status['applied']['revision'] == changed
        assert status['owner']['identity'] == identity
        assert 'edited_rule' in {rule['id'] for rule in status['status']['rules']}
        fake_service.automation_file.write_text('broken: [')
        with pytest.raises(ServiceError, match='Invalid YAML'):
            control.request('apply', 'writer', digest('broken: ['))
        assert control.status()['applied']['revision'] == changed
    finally:
        control.request('stop', 'writer')
        wait_for(lambda: control.status()['phase'] == 'stopped')
        for child in children:
            child.wait(timeout=5)
    assert control.status()['command_result']['state'] == 'stopped'
    assert not is_alive(identity)
    text = yaml.safe_dump(cfg)
    fake_service.automation_file.write_text(text)
    try:
        control.request('start', 'writer', digest(text))
        restarted = wait_for(lambda: (s if (s := control.status())['in_sync'] else None))
        assert restarted['owner']['identity'] != identity
        assert restarted['phase'] == 'running' and not restarted['pending']
    finally:
        control.request('stop', 'writer')
        wait_for(lambda: control.status()['phase'] == 'stopped')


def test_daemon_stop_cancels_its_active_collection(fake_service):
    hold = fake_service.path.parent / 'hold'
    hold.touch()
    runtime = Runtime(fake_service, 'web')
    control = DaemonControl(runtime)
    cfg = runtime.config.load()
    cfg['sampling'] = {'interval': '1s', 'timeout': '1s', 'max_gap': '3s'}
    cfg['profiles']['quick'] = PROFILE
    rule = cfg['rules'][0]
    rule.update(enabled=True, profile='quick', **{'for': '0s'})
    rule['condition'] = {'metric': 'host.memory_available_pct', 'aggregate': 'last', 'operator': 'gt', 'value': 0}
    cfg['rules'] = [rule]
    revision = runtime.config.save(yaml.safe_dump(cfg), runtime.config.revision, 'writer')
    try:
        control.request('start', 'writer', revision)
        job = wait_for(lambda: next((job for job in runtime.state.jobs() if job['phase'] == 'collecting'), None))
        wait_for(lambda: len(runtime.state.job(job['id']).get('descendants', [])) >= 2)
        identities = runtime.state.job(job['id'])['descendants']
        assert control.request('stop', 'writer')['phase'] == 'stopping'
        wait_for(lambda: control.status()['phase'] == 'stopped')
        completed = runtime.state.job(job['id'])
        assert completed['phase'] == 'finished' and completed['result'] in ('cancelled', 'interrupted')
        assert completed['archive_status'] == 'ready'
        assert not any(is_alive(identity) for identity in identities)
    finally:
        control.request('stop', 'writer')
        wait_for(lambda: control.status()['phase'] == 'stopped')
        hold.unlink(missing_ok=True)


def test_slots_live_output_cancel_and_reuse(fake_service):
    hold = fake_service.path.parent / 'hold'
    hold.touch()
    web, daemon = Runtime(fake_service, 'web'), Runtime(fake_service, 'daemon')
    web.start()
    daemon.start()
    try:
        with pytest.raises(ServiceError, match='already running'):
            Runtime(fake_service, 'web').start()
        manual = web.submit(PROFILE, 'writer', key='start')
        automatic = daemon.submit(PROFILE, 'rule')
        for job in (manual, automatic):
            work = fake_service.data_dir / 'work' / job['id']
            wait_for(lambda: work.joinpath('events.jsonl').is_file() and 'DESCENDANT_READY' in work.joinpath('events.jsonl').read_text())
            assert web.state.job(job['id'])['phase'] == 'collecting'
        assert web.submit(PROFILE, 'writer', key='start')['id'] == manual['id']
        with pytest.raises(ServiceError, match='busy'):
            web.submit(PROFILE, 'writer', key='second')
        wait_for(lambda: len(web.state.job(manual['id']).get('descendants', [])) >= 2)
        identities = web.state.job(manual['id'])['descendants']
        web.state.cancel(manual['id'], 'another_writer')
        wait_for(lambda: web.state.job(manual['id'])['phase'] == 'finished')
        finished = web.state.job(manual['id'])
        assert finished['result'] == 'cancelled' and finished['archive_status'] == 'ready'
        assert not any(is_alive(p) for p in identities)
        assert daemon.state.job(automatic['id'])['phase'] == 'collecting'
        daemon.state.cancel(automatic['id'], 'writer')
        wait_for(lambda: daemon.state.job(automatic['id'])['phase'] == 'finished')
        hold.unlink()
        retry = web.submit(PROFILE, 'writer', retry_of=manual['id'])
        wait_for(lambda: web.state.job(retry['id'])['phase'] == 'finished')
        assert web.state.job(retry['id'])['result'] == 'success'
        assert web.archives.verify(web.archives.path(retry['id']))['id'] == retry['id']
    finally:
        hold.unlink(missing_ok=True)
        web.stop()
        daemon.stop()


def test_owner_reaps_job_after_another_rotator_deleted_its_history(fake_service):
    runtime = Runtime(fake_service, 'web')
    runtime.start()
    try:
        job = runtime.submit(PROFILE, 'writer')
        wait_for(lambda: runtime.state.job(job['id'])['phase'] == 'finished')
        wait_for(lambda: runtime.children[job['id']][0].poll() is not None)
        cfg = runtime.config.load()
        cfg['archive']['retention'] = '1ms'
        runtime.config.save(yaml.safe_dump(cfg), runtime.config.revision, 'writer')
        runtime.archives.rotate()
        with pytest.raises(ServiceError, match='not found'):
            runtime.state.job(job['id'])
        runtime.tick()
        assert not runtime.children
    finally:
        runtime.stop()


@pytest.mark.parametrize('kill_signal', [signal.SIGTERM, signal.SIGKILL])
def test_owner_death_cleans_detached_descendants(fake_service, kill_signal):
    (fake_service.path.parent / 'hold').touch()
    owner_code = '''
import json, signal, sys, time
from pathlib import Path
from pg_diag.service.config import load_settings
from pg_diag.service.runner import Runtime
r = Runtime(load_settings(sys.argv[1]), 'web')
r.start()
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
try:
    j = r.submit(json.loads(sys.argv[2]), 'writer')
    Path(sys.argv[3]).write_text(j['id'])
    while True: r.tick(); time.sleep(.1)
finally: r.stop()
'''
    marker = fake_service.path.parent / 'job-id'
    owner = subprocess.Popen([sys.executable, '-c', owner_code, str(fake_service.path), json.dumps(PROFILE), str(marker)])
    state = State(fake_service.data_dir)
    try:
        wait_for(marker.is_file)
        job_id = marker.read_text()
        work = fake_service.data_dir / 'work' / job_id
        wait_for(lambda: work.joinpath('events.jsonl').is_file() and 'DESCENDANT_READY' in work.joinpath('events.jsonl').read_text())
        wait_for(lambda: len(state.job(job_id).get('descendants', [])) >= 2)
        identities = state.job(job_id)['descendants']
        os.kill(owner.pid, kill_signal)
        owner.wait(timeout=20)
        wait_for(lambda: state.job(job_id)['phase'] == 'finished')
        finished = state.job(job_id)
        assert finished['result'] == 'interrupted', finished
        assert finished['archive_status'] == 'ready', finished
        assert not any(is_alive(p) for p in identities)
        replacement = Runtime(fake_service, 'web')
        replacement.start()
        replacement.stop()
    finally:
        if owner.poll() is None:
            owner.terminate()
            owner.wait(timeout=20)


@pytest.fixture
def web_service(fake_service):
    argon2 = pytest.importorskip('argon2')
    users = {'users': {name: {'role': name, 'password_hash': argon2.PasswordHasher().hash('test-password')}
                       for name in ('reader', 'writer')}}
    Path(fake_service.web['users_file']).write_text(yaml.safe_dump(users))
    return fake_service


def test_direct_snapshot_checks_bounds_and_active_session(web_service, monkeypatch):
    pytest.importorskip('aiohttp')
    from types import SimpleNamespace
    from aiohttp import CookieJar
    from aiohttp.test_utils import TestClient, TestServer
    from pg_diag.service import auth, web

    # Advance only the session clock, leaving the HTTP client's timers alone.
    clock = time.monotonic()
    monkeypatch.setattr(auth, 'time', SimpleNamespace(monotonic=lambda: clock))
    calls = []

    async def sample(runtime, profile, target, transport, heartbeat):
        nonlocal clock
        calls.append(profile['command'])
        for _ in range(4):
            clock += 900
            await heartbeat()
        return b'{"items":{}}'

    monkeypatch.setattr(web, 'collect_direct', sample)

    async def check():
        app = web.create_app(web_service)
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
            session = await (await client.get('/api/session')).json()
            login = await client.post('/login', json={'username': 'writer', 'password': 'test-password'},
                                      headers={'X-CSRF-Token': session['csrf']})
            headers = {'X-CSRF-Token': (await login.json())['csrf']}

            async def request(duration):
                return await client.post('/api/snapshots', headers=headers, json={
                    'item_id': 'snapshot_charts_os.os_cpu_utilization',
                    'duration_seconds': duration, 'interval_seconds': 120,
                })

            assert (await request(10**400)).status == 400
            response = await request(3600)
            assert response.status == 200 and await response.json() == {'items': {}}
            # One hour into an eight-hour session, a further 7.5 h cannot fit.
            response = await request(27000)
            assert response.status == 400 and (await response.json())['error'] == 'session_too_short'
            assert calls == ['snapshots']

    asyncio.run(check())


def test_direct_json_has_no_job_work_or_archive(web_service, tmp_path, monkeypatch):
    pytest.importorskip('aiohttp')
    from aiohttp import CookieJar
    from aiohttp.test_utils import TestClient, TestServer
    from pg_diag.service.web import create_app

    monkeypatch.chdir(tmp_path)
    csvlog = tmp_path / 'postgres.csv'
    csvlog.write_text(
        '2026-12-24 13:00:00.000 UTC,alice,appdb,42,c,s,7,SELECT,start,3/44,778,'
        'LOG,00000,duration: 12.5 ms  statement: SELECT 1,,,,,,,,loc,app,client backend,,7\n'
        '2026-12-24 13:00:01.000 UTC,alice,appdb,42,c,s,8,SELECT,start,3/44,778,'
        'ERROR,42601,syntax error,,,,,,,,loc,app,client backend,,7\n'
    )
    web_service.log_sources['csv'] = {'directory': str(tmp_path), 'timezone': 'UTC'}

    async def check():
        app = create_app(web_service)
        endpoint = '/api/one-shot'
        data = {'item_id': 'os.kernel_version'}
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
            assert (await client.post(endpoint, json=data)).status == 401
            for role in ('reader', 'writer'):
                session = await (await client.get('/api/session')).json()
                response = await client.post('/login', json={'username': role, 'password': 'test-password'},
                                             headers={'X-CSRF-Token': session['csrf']})
                headers = {'X-CSRF-Token': (await response.json())['csrf']}
                if role == 'reader':
                    assert (await client.post(endpoint, json=data, headers=headers)).status == 403
                    await client.post('/logout', json={}, headers=headers)
            assert (await client.post(endpoint, json=data)).status == 403
            assert (await (await client.get('/api/catalog')).json())['direct_modes'] == ['one-shot', 'snapshots', 'logs']
            for bad in [{}, {'item_id': ['a']}, {'item_id': 'no.item'}, {**data, 'argv': []},
                        {**data, 'target': {'database': 'other'}}]:
                assert (await client.post(endpoint, json=bad, headers=headers)).status == 400
            root = web_service.data_dir

            def outputs():
                return {p for name in ('archives', 'work') for p in (root / name).rglob('*')}

            before = outputs()
            response = await client.post(endpoint, json=data, headers=headers)
            assert response.status == 200 and response.content_type == 'application/json'
            report = await response.json()
            assert list(report['items']) == [data['item_id']]
            assert report['items'][data['item_id']]['collection_status'] == 'ok'
            logs = dict(selection=dict(item_ids=['server_log.duration_queries', 'server_log.top_errors']),
                        log_source='csv', log_depth_time_min=5)
            for bad in [dict(logs, log_source='/tmp'), dict(logs, log_depth_time_min=0),
                        dict(logs, log_directory='/tmp'), dict(logs, target={})]:
                assert (await client.post('/api/logs', json=bad, headers=headers)).status == 400
            response = await client.post('/api/logs', json=logs, headers=headers)
            assert response.status == 200, await response.text()
            report = await response.json()
            assert set(report['items']) == set(logs['selection']['item_ids'])
            assert report['runtime']['log_depth_time_min'] == 5
            for item in report['items'].values():
                assert item['collection_status'] == 'ok', item.get('diagnostics')
            sample = dict(item_id='snapshot_charts_os.os_cpu_utilization', duration_seconds=30, interval_seconds=5)
            for bad in [dict(sample, duration_seconds=1), dict(sample, interval_seconds=0), dict(sample, timeout='2s')]:
                assert (await client.post('/api/snapshots', json=bad, headers=headers)).status == 400
            response = await client.post(endpoint, json={**data, 'timeout': '1ms'}, headers=headers)
            assert response.status == 504
            response = await client.post('/api/snapshots', json=sample, headers=headers)
            assert response.status == 200, await response.text()
            assert await response.content.readexactly(1) == b'\n'
            assert (await client.post(endpoint, json=data, headers=headers)).status == 409
            assert (await client.post('/api/jobs', json={'profile': PROFILE},
                                      headers={**headers, 'Idempotency-Key': 'during-direct'})).status == 409
            report = await response.json()
            assert report['items'][sample['item_id']]['collection_status'] == 'ok'
            assert len(report['snapshots']) >= 6
            assert not State(root).jobs() and outputs() == before
            assert not list(tmp_path.rglob('report.*'))
            # A real active job must also prevent direct collection in the reverse order.
            hold = web_service.path.parent / 'hold'
            hold.touch()
            started = await client.post('/api/jobs', json={'profile': PROFILE},
                                        headers={**headers, 'Idempotency-Key': 'before-direct'})
            assert started.status == 202
            assert (await client.post(endpoint, json=data, headers=headers)).status == 409
            hold.unlink()

    asyncio.run(check())


def test_http_roles_csrf_output_download_and_revision(web_service):
    pytest.importorskip('aiohttp')
    from aiohttp import CookieJar
    from aiohttp.test_utils import TestClient, TestServer
    from pg_diag.service.web import create_app

    async def check():
        app = create_app(web_service)
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
            assert (await client.get('/api/archives')).status == 401
            session = await (await client.get('/api/session')).json()
            assert (await client.post('/login', json={'username': 'writer', 'password': 'test-password'})).status == 403
            headers = {'X-CSRF-Token': session['csrf']}
            response = await client.post('/login', json={'username': 'writer', 'password': 'test-password'}, headers=headers)
            writer = await response.json()
            assert response.status == 200 and writer['csrf'] != session['csrf']
            headers = {'X-CSRF-Token': writer['csrf'], 'Idempotency-Key': 'test-request'}
            assert (await client.put('/api/config', json={}, headers={**headers, 'Origin': 'http://evil.invalid'})).status == 403
            assert (await client.post('/api/jobs', json=[], headers=headers)).status == 400
            config = await (await client.get('/api/config')).json()
            response = await client.post('/api/jobs', json={'profile': PROFILE}, headers=headers)
            assert response.status == 202, await response.text()
            job = await response.json()
            replay = await (await client.post('/api/jobs', json={'profile': PROFILE}, headers=headers)).json()
            assert replay['id'] == job['id']
            response = await client.get(f"/api/jobs/{job['id']}/events")
            events = await asyncio.wait_for(response.text(), 20)
            assert 'fixture output' in events and 'event: done' in events
            assert 'progress' in events
            offset = next(int(line[4:]) for line in events.splitlines() if line.startswith('id: '))
            resumed = await client.get(f"/api/jobs/{job['id']}/events", headers={'Last-Event-ID': str(offset)})
            assert 'event: done' in await resumed.text()
            response = await client.get(f"/api/archives/{job['id']}/download")
            assert response.status == 200 and (await response.read()).startswith(b'\x1f\x8b')
            config['effective']['archive']['retention'] = '20d'
            body = {'config': config['effective'], 'revision': config['revision']}
            assert (await client.put('/api/config', json=body, headers=headers)).status == 200
            assert (await client.put('/api/config', json=body, headers=headers)).status == 409
            assert (await client.post('/logout', json={}, headers=headers)).status == 200
            session = await (await client.get('/api/session')).json()
            response = await client.post('/login', json={'username': 'reader', 'password': 'test-password'},
                                         headers={'X-CSRF-Token': session['csrf']})
            reader = await response.json()
            assert (await client.get('/api/host')).status == 200
            for action in ('start', 'stop', 'apply'):
                assert (await client.post('/api/daemon/' + action, json={}, headers={'X-CSRF-Token': reader['csrf']})).status == 403
            for path in ('/api/jobs', '/api/catalog', '/api/config', '/api/daemon/status', f"/api/jobs/{job['id']}/events"):
                assert (await client.get(path)).status == 403, path
            assert (await client.post('/api/jobs', json={'profile': PROFILE}, headers={'X-CSRF-Token': reader['csrf']})).status == 403
            assert (await client.get('/api/archives')).status == 200
            assert (await client.get(f"/api/archives/{job['id']}/download")).status == 200
            deletion = {'ids': [job['id']], 'confirmation': 'DELETE'}
            assert (await client.post('/api/archives/delete', json=deletion,
                                      headers={'X-CSRF-Token': reader['csrf']})).status == 403
            await client.post('/logout', json={}, headers={'X-CSRF-Token': reader['csrf']})
            assert (await client.get(f"/api/archives/{job['id']}/download")).status == 401
            assert (await client.post('/api/archives/delete', json=deletion)).status == 401
            session = await (await client.get('/api/session')).json()
            response = await client.post('/login', json={'username': 'writer', 'password': 'test-password'},
                                         headers={'X-CSRF-Token': session['csrf']})
            headers = {'X-CSRF-Token': (await response.json())['csrf']}
            assert (await client.post('/api/archives/delete', json=deletion)).status == 403
            assert (await client.post('/api/archives/delete', json=deletion,
                                      headers={**headers, 'Origin': 'http://evil.invalid'})).status == 403
            for confirmation in ('delete', ' DELETE', 'DELETE ', '', None):
                assert (await client.post('/api/archives/delete', json={**deletion, 'confirmation': confirmation},
                                          headers=headers)).status == 400
            assert (await client.post('/api/archives/delete', json={'ids': [job['id']]}, headers=headers)).status == 400
            archive = web_service.data_dir / 'archives' / f"{job['id']}.tar.gz"
            assert archive.is_file()
            response = await client.post('/api/archives/delete', json=deletion, headers=headers)
            assert response.status == 200
            assert await response.json() == {'deleted': [job['id']], 'failed': []}
            assert not archive.exists()
            assert (await (await client.get('/api/archives')).json())['archives'] == []
            assert (await client.get(f"/api/archives/{job['id']}/download")).status == 410
            kept = await (await client.get(f"/api/jobs/{job['id']}")).json()
            assert kept['archive_status'] == 'removed' and kept['result'] == 'success'
            response = await client.get(f"/api/jobs/{job['id']}/events")
            assert 'fixture output' in await response.text()
    asyncio.run(check())


@pytest.mark.skipif(os.environ.get('PG_DIAG_BROWSER_TESTS') != '1', reason='set PG_DIAG_BROWSER_TESTS=1')
def test_web_browser_workflow_and_shared_styles(web_service):
    import socket
    import urllib.request
    sync_api = pytest.importorskip('playwright.sync_api')
    pytest.importorskip('aiohttp')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    cfg = yaml.safe_load(web_service.path.read_text())
    cfg['web'].update(listen='127.0.0.1', port=port)
    web_service.path.write_text(yaml.safe_dump(cfg))
    automation = yaml.safe_load(web_service.automation_file.read_text())
    automation['sampling'] = {'interval': '600s', 'timeout': '1s', 'max_gap': '600s'}
    automation['profiles']['browser_auto'] = {**PROFILE, 'label': 'Browser automatic report'}
    web_service.automation_file.write_text(yaml.safe_dump(automation))
    # The UI workflow uses a fake collector and deterministic inventory. Separate
    # integration tests exercise real discovery, preflight and CLI target selection.
    inventory_file = web_service.path.parent / 'browser-inventory.json'
    database = {'name': 'app <primary>', 'is_template': False, 'allow_connections': True, 'can_connect': True,
                'total': 5, 'active': 1, 'idle': 2, 'idle_in_transaction': 2,
                'idle_in_transaction_aborted': 1, 'other': 0, 'hidden': 0}
    instances = [{'id': f'instance-{i}', 'identity': f'identity-{i}', 'name': f'cluster-{i:02}', 'port': 5432 + i,
                  'host': '/tmp', 'version': '18.4', 'configured': i == 0, 'status': 'connected',
                  'database': 'empty', 'database_user': 'pgdiag', 'log_directory': '/tmp', 'log_timezone': 'UTC',
                  'logs_error': None, 'databases': [{**database, 'hidden': 3 if i == 1 else 0},
                    {**database, 'name': 'empty', 'total': 0, 'active': 0, 'idle': 0,
                     'idle_in_transaction': 0, 'idle_in_transaction_aborted': 0}], 'slots': []} for i in range(26)]
    inventory_file.write_text(json.dumps({'host': {'hostname': 'test', 'addresses': ['127.0.0.1']},
                                        'time': time.time(), 'instances': instances, 'warnings': []}))
    server_code = '''
import json, sys
from pathlib import Path
from types import SimpleNamespace
from pg_diag.service import host, web
inventory = Path(sys.argv.pop(1))
async def get(self, *, fresh=False): return json.loads(inventory.read_text())
async def connect(**kwargs): return SimpleNamespace(terminate=lambda: None)
host.Inventory.get = get
host.asyncpg.connect = connect
web.main()
'''
    server = subprocess.Popen([sys.executable, '-c', server_code, str(inventory_file), '--config', str(web_service.path)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    base = f'http://127.0.0.1:{port}'
    def ready():
        try:
            with urllib.request.urlopen(base, timeout=1) as response:
                return response.status == 200
        except OSError:
            return False
    try:
        wait_for(ready)
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={'width': 1440, 'height': 1100})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base)
            logins = []
            page.on('request', lambda request: logins.append(request.url) if request.url.endswith('/login') and request.method == 'POST' else None)
            def login(name):
                page.locator('input[name=username]').fill(name)
                page.locator('input[name=password]').fill('test-password')
                before = len(logins)
                page.locator('#login-form').evaluate('form => { form.requestSubmit(); form.requestSubmit(); }')
                sync_api.expect(page.locator('#account')).to_contain_text(name)
                assert len(logins) == before + 1
            login('writer')
            page.locator('nav [data-view=new]').click()
            page.go_back()
            sync_api.expect(page.locator('[data-page=reports]')).to_be_visible()
            page.go_forward()
            sync_api.expect(page.locator('[data-page=new]')).to_be_visible()
            sync_api.expect(page.locator('#run-report')).to_be_enabled()
            writes = []
            page.on('request', lambda request: writes.append(request.url) if request.method in ('POST', 'PUT') else None)
            for field in ('duration', 'interval', 'log-depth', 'profile-label'):
                control = page.locator('#' + field)
                original = control.input_value()
                control.fill('')
                assert not page.locator('#report-form').evaluate('form => form.checkValidity()')
                before = len(writes)
                page.locator('#run-report').click()
                page.locator('#save-profile').click()
                assert len(writes) == before, f'Empty {field} submitted a write'
                control.fill(original)
            page.locator('#profile-label').fill('   ')
            assert not page.locator('#report-form').evaluate('form => form.checkValidity()')
            page.locator('#profile-label').fill('Prototype-name profile')
            page.locator('#interval').fill('5.5')
            assert page.locator('#report-form').evaluate('form => form.checkValidity()')
            page.locator('#save-profile-id').fill('__proto__')
            page.locator('#save-profile').click()
            sync_api.expect(page.locator('#message')).to_have_text('Profile saved.')
            saved = page.request.get(base + '/api/config').json()['effective']['profiles']
            assert saved['__proto__']['label'] == 'Prototype-name profile'
            assert saved['__proto__']['parameters']['interval_seconds'] == 5.5
            page.reload()
            sync_api.expect(page.locator('#profile-preset option[value="__proto__"]')).to_have_count(1)
            page.locator('#profile-preset').select_option('__proto__')
            sync_api.expect(page.locator('#profile-label')).to_have_value('Prototype-name profile')
            page.screenshot(path='/tmp/pg-diag-web-new-report.png', full_page=True)
            page.locator('#duration').fill('0')
            page.locator('#interval').fill('0')
            page.locator('#command').select_option('one-shot')
            sync_api.expect(page.locator('#duration')).to_be_disabled()
            sync_api.expect(page.locator('#interval')).to_be_disabled()
            assert page.locator('#report-form').evaluate('form => form.checkValidity()')
            page.locator('#selection-mode').select_option('item_ids')
            page.locator('#item-search').fill('snapshot_charts_db.database_backends')
            sync_api.expect(page.locator('#item-choices')).to_have_text('No matching items for this mode.')
            sync_api.expect(page.locator('#run-report')).to_be_disabled()
            page.locator('#selection-mode').select_option('all')
            page.locator('#formats').select_option('html')
            archive_directory = web_service.data_dir / 'archives'
            deny_archive_write = os.geteuid() != 0
            if deny_archive_write:
                archive_directory.chmod(0o500)
            try:
                page.locator('#report-form').evaluate("form => { form.requestSubmit(); form.requestSubmit(); }")
                sync_api.expect(page.locator('#job-output')).to_contain_text('fixture output', timeout=20000)
                sync_api.expect(page.locator('#job-status')).to_contain_text('success', timeout=20000)
                if deny_archive_write:
                    sync_api.expect(page.locator('#job-status')).to_contain_text('archive error', timeout=20000)
            finally:
                archive_directory.chmod(0o700)
            if deny_archive_write:
                job_id = page.url.rsplit('/', 1)[-1]
                completed_at = State(web_service.data_dir).job(job_id)['finished_at']
                page.locator('#job-actions').get_by_role('button', name='Retry archive', exact=True).click()
                sync_api.expect(page.locator('#job-status')).to_contain_text('archive ready', timeout=20000)
                assert State(web_service.data_dir).job(job_id)['finished_at'] == completed_at
            job_url = page.url
            assert re.search(r'#jobs/[a-f0-9]{32}$', job_url)
            page.reload()
            sync_api.expect(page.locator('#job-output')).to_contain_text('fixture output', timeout=20000)
            sync_api.expect(page.locator('#job-status')).to_contain_text('success')
            assert page.url == job_url
            assert page.locator('#job-detail').bounding_box()['y'] < page.locator('#jobs-table').bounding_box()['y']
            page.evaluate("location.hash = 'jobs/' + '0'.repeat(32)")
            sync_api.expect(page.locator('#message')).to_have_text('Job not found')
            sync_api.expect(page.locator('#job-detail')).to_be_hidden()
            sync_api.expect(page.locator('#jobs-table tbody tr')).to_have_count(1)
            page.go_back()
            sync_api.expect(page.locator('#job-status')).to_contain_text('success')
            page.locator('nav [data-view=reports]').click()
            sync_api.expect(page.locator('#reports-table tbody tr')).to_have_count(1)
            date = page.locator('#reports-table tbody tr td').nth(1).inner_text().split(',')[0]
            page.get_by_role('textbox', name='Filter reports-table').fill(date)
            sync_api.expect(page.locator('#reports-table tbody tr')).to_have_count(1)
            page.get_by_role('textbox', name='Filter reports-table').fill('')
            with page.expect_download() as info:
                page.locator('#reports-table').get_by_role('link', name='Download').click()
            assert info.value.suggested_filename.endswith('.tar.gz')
            shared = page.request.get(base + '/assets/report.css').text()
            from importlib.resources import files
            assert shared == files('pg_diag.render').joinpath('styles/report.css').read_text()
            sync_api.expect(page.locator('#host-summary')).to_contain_text(' · ')
            page.locator('nav [data-view=instances]').click()
            sync_api.expect(page.locator('#instances-table')).to_contain_text('Diagnostic target', timeout=20000)
            table = page.locator('#instances-table')
            sync_api.expect(table.locator('.service-instance-row')).to_have_count(25)
            sync_api.expect(table.locator('.service-database-row')).to_have_count(50)
            busy = table.locator('[data-instance="instance-0"][data-database="app <primary>"]')
            sync_api.expect(busy.locator('[data-counter=idle_in_transaction] strong')).to_have_text('2')
            assert '1 aborted' in busy.locator('[data-counter=idle_in_transaction]').get_attribute('title')
            sync_api.expect(table.locator('[data-instance="instance-1"]').first).to_contain_text('3 session(s) hidden')
            sync_api.expect(table.locator('[data-instance="instance-1"] [data-counter=total] strong').first).to_have_text('≥5')
            table.get_by_role('button', name='Next', exact=True).click()
            sync_api.expect(table.locator('.service-instance-row')).to_have_count(1)
            sync_api.expect(table.locator('.service-database-row')).to_have_count(2)
            sync_api.expect(table.locator('tbody tr').first).to_contain_text('cluster-25')
            table.get_by_role('textbox', name='Filter instances-table').fill('app <primary>')
            sync_api.expect(table.locator('.service-instance-row')).to_have_count(25)
            sync_api.expect(table.locator('.service-database-row')).to_have_count(25)
            table.get_by_role('button', name='Port', exact=True).click()
            table.get_by_role('button', name='Port', exact=True).click()
            sync_api.expect(table.locator('tbody tr').first).to_contain_text('cluster-25')
            assert table.locator('tbody tr').nth(1).get_attribute('data-instance') == 'instance-25'
            with page.expect_response(lambda response: response.url.endswith('/api/instances')):
                pass
            sync_api.expect(table.locator('tbody tr').first).to_contain_text('cluster-25')
            table.get_by_role('textbox', name='Filter instances-table').fill('cluster-00')
            sync_api.expect(table.locator('.service-database-row')).to_have_count(2)
            table.get_by_role('textbox', name='Filter instances-table').fill('missing-database')
            sync_api.expect(table.locator('.service-empty')).to_have_text('No matching rows.')
            table.get_by_role('textbox', name='Filter instances-table').fill('')
            table.get_by_role('button', name='Port', exact=True).click()
            busy.get_by_role('button', name='Make Report', exact=True).click()
            sync_api.expect(page.locator('#target-instance')).to_have_value('instance-0')
            sync_api.expect(page.locator('#target-database')).to_have_value('app <primary>')
            assert 'database=app+%3Cprimary%3E' in page.url
            page.reload()
            sync_api.expect(page.locator('#target-database')).to_have_value('app <primary>')
            page.locator('#profile-preset').select_option('locks_now')
            sync_api.expect(page.locator('#target-database')).to_have_value('app <primary>')
            page.locator('#target-instance').select_option('instance-1')
            sync_api.expect(page.locator('#target-database')).to_have_value('empty')
            sync_api.expect(page.locator('#target-summary')).to_contain_text('5433')
            page.locator('#target-database').select_option('')
            sync_api.expect(page.locator('#run-report')).to_be_disabled()
            page.goto(base + '/#new?instance=missing&database=missing')
            sync_api.expect(page.locator('#target-error')).to_contain_text('Select an available')
            sync_api.expect(page.locator('#run-report')).to_be_disabled()
            page.locator('#target-instance').select_option('instance-0')
            sync_api.expect(page.locator('#target-database')).to_have_value('empty')
            page.locator('nav [data-view=automation]').click()
            page.locator('#new-rule').click()
            page.locator('#rule-id').fill('saved_before_start')
            page.locator('#rule-form button[type=submit]').click()
            sync_api.expect(page.locator('#rule-editor')).to_be_hidden()
            sync_api.expect(page.locator('#start-daemon')).to_be_enabled()
            with page.expect_response(lambda response: response.url.endswith('/api/daemon/start')) as started:
                page.locator('#start-daemon').click()
            assert started.value.ok
            assert started.value.request.post_data_json['revision'] == page.request.get(base + '/api/config').json()['revision']
            sync_api.expect(page.locator('#daemon-badge')).to_have_text('Daemon running', timeout=20000)
            sync_api.expect(page.locator('#daemon-revision')).to_contain_text('Saved rules are applied.', timeout=10000)
            page.locator('#new-rule').click()
            page.locator('#rule-id').fill('browser_rule')
            page.screenshot(path='/tmp/pg-diag-web-rule-builder.png', full_page=True)
            page.locator('#rule-form button[type=submit]').click()
            sync_api.expect(page.locator('#rules-table')).to_contain_text('browser_rule')
            sync_api.expect(page.locator('#apply-rules')).to_be_enabled()
            revision = page.request.get(base + '/api/config').json()['revision'][:10]
            page.locator('#apply-rules').click()
            sync_api.expect(page.locator('#daemon-revision')).to_contain_text(
                f'Saved rules are applied. Saved {revision} · applied {revision}', timeout=10000)
            page.locator('#stop-daemon').click()
            sync_api.expect(page.locator('#daemon-badge')).to_have_text('Daemon not running', timeout=10000)
            page.locator('nav [data-view=settings]').click()
            sync_api.expect(page.locator('#yaml-editor')).to_have_value(re.compile('browser_rule'))
            page.locator('#yaml-editor').fill('schema_version: [broken')
            page.locator('#validate-yaml').click()
            sync_api.expect(page.locator('#message')).to_contain_text('Invalid YAML')
            sync_api.expect(page.locator('#message')).to_be_in_viewport()
            page.locator('#reload-config').click()
            sync_api.expect(page.locator('#message')).to_be_hidden()
            page.locator('#validate-yaml').click()
            sync_api.expect(page.locator('#config-status')).to_contain_text('Valid configuration')
            edited = yaml.safe_load(page.locator('#yaml-editor').input_value())
            edited['profiles']['full_5m']['parameters']['output_format'] = ['json', 'html']
            edited['profiles']['cpu_sql_5m']['selection']['tags'] = ['cpu', 'sql', 'waits']
            page.locator('#yaml-editor').fill(yaml.safe_dump(edited))
            page.locator('#save-yaml').click()
            sync_api.expect(page.locator('#message')).to_have_text('Configuration saved.')
            page.locator('nav [data-view=new]').click()
            page.locator('#profile-preset').select_option('full_5m')
            sync_api.expect(page.locator('#formats')).to_have_value('html,json')
            page.locator('#profile-preset').select_option('cpu_sql_5m')
            sync_api.expect(page.locator('#tag-picker label').filter(has_text=re.compile(r'^ CPU$')).locator('input')).to_be_checked()
            page.locator('nav [data-view=settings]').click()
            page.locator('#retention').fill('14d')
            page.locator('#retention-form button[type=submit]').click()
            sync_api.expect(page.locator('#message')).to_have_text('Settings saved.')
            external = yaml.safe_load(web_service.automation_file.read_text())
            external['archive']['retention'] = '13d'
            web_service.automation_file.write_text(yaml.safe_dump(external))
            sync_api.expect(page.locator('#config-error')).to_contain_text('changed externally', timeout=5000)
            page.locator('#reload-config').click()
            sync_api.expect(page.locator('#retention')).to_have_value('13d')
            page.locator('nav [data-view=reports]').click()
            page.screenshot(path='/tmp/pg-diag-web-dark.png', full_page=True)
            page.locator('#theme').click()
            page.screenshot(path='/tmp/pg-diag-web-light.png', full_page=True)
            page.set_viewport_size({'width': 390, 'height': 844})
            assert page.locator('main').evaluate('e => getComputedStyle(e).paddingLeft') == '14px'
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.screenshot(path='/tmp/pg-diag-web-mobile.png', full_page=True)
            page.locator('#logout').click()
            login('reader')
            sync_api.expect(page.locator('nav [data-view=new]')).to_be_hidden()
            sync_api.expect(page.locator('#reports-table tbody tr')).to_have_count(1)
            sync_api.expect(page.locator('#delete-archives')).to_be_hidden()
            sync_api.expect(page.locator('#reports-table input[type=checkbox]:visible')).to_have_count(0)
            page.locator('nav [data-view=instances]').click()
            sync_api.expect(page.locator('#instances-table')).to_contain_text('Diagnostic target', timeout=20000)
            sync_api.expect(table.locator('.service-database-row')).to_have_count(50)
            sync_api.expect(table.get_by_role('button', name='Make Report', exact=True)).to_have_count(0)
            sync_api.expect(page.locator('#host-summary')).to_be_visible()
            page.locator('#logout').click()
            login('writer')
            page.set_viewport_size({'width': 1440, 'height': 1100})
            page.locator('nav [data-view=new]').click()
            page.locator('#command').select_option('one-shot')
            page.locator('#selection-mode').select_option('all')
            page.locator('#formats').select_option('html')
            page.locator('#profile-label').fill('Delete test second report')
            page.locator('#run-report').click()
            sync_api.expect(page.locator('#job-title')).to_contain_text('Delete test second report')
            sync_api.expect(page.locator('#job-status')).to_contain_text('archive ready', timeout=20000)
            page.locator('nav [data-view=reports]').click()
            sync_api.expect(page.locator('#reports-table tbody tr')).to_have_count(2)
            before = {item['id'] for item in page.request.get(base + '/api/archives').json()['archives']}
            page.locator('#reports-table tbody input[type=checkbox]').first.check()
            sync_api.expect(page.locator('#delete-archives')).to_have_text('Delete (1)')
            assert page.get_by_role('checkbox', name='Select all archives on this page').evaluate('e => e.indeterminate')
            page.locator('#reports-table').get_by_role('button', name='Profile', exact=True).click()
            sync_api.expect(page.locator('#reports-table tbody input:checked')).to_have_count(1)
            page.get_by_role('textbox', name='Filter reports-table').fill('no matching archive')
            sync_api.expect(page.locator('#delete-archives')).to_have_text('Delete (1)')
            page.get_by_role('textbox', name='Filter reports-table').fill('')
            with page.expect_response(lambda response: response.url.endswith('/api/archives')):
                pass  # Wait for the periodic refresh; selection must survive it.
            sync_api.expect(page.locator('#reports-table tbody input:checked')).to_have_count(1)
            page.get_by_role('checkbox', name='Select all archives on this page').check()
            sync_api.expect(page.locator('#delete-archives')).to_have_text('Delete (2)')
            page.locator('#delete-archives').click()
            sync_api.expect(page.get_by_role('dialog', name='Delete archives')).to_be_visible()
            sync_api.expect(page.locator('#delete-archives-list li')).to_have_count(2)
            sync_api.expect(page.locator('#confirm-delete-archives')).to_be_disabled()
            page.get_by_label("Type 'DELETE'", exact=True).fill('delete')
            sync_api.expect(page.locator('#confirm-delete-archives')).to_be_disabled()
            page.locator('#cancel-delete-archives').click()
            assert all((archive_directory / f'{job_id}.tar.gz').is_file() for job_id in before)
            page.locator('#delete-archives').click()
            sync_api.expect(page.locator('#delete-confirmation')).to_have_value('')
            page.keyboard.press('Escape')
            sync_api.expect(page.get_by_role('dialog', name='Delete archives')).to_be_hidden()
            page.locator('#delete-archives').click()
            page.get_by_label("Type 'DELETE'", exact=True).fill('DELETE')
            page.locator('#confirm-delete-archives').click()
            sync_api.expect(page.get_by_role('dialog', name='Delete archives')).to_be_hidden()
            sync_api.expect(page.locator('#message')).to_have_text('Deleted 2 archive(s).')
            sync_api.expect(page.locator('#reports-table tbody tr')).to_have_count(0)
            sync_api.expect(page.locator('#delete-archives')).to_be_hidden()
            assert all(not (archive_directory / f'{job_id}.tar.gz').exists() for job_id in before)
            assert all(State(web_service.data_dir).job(job_id)['archive_status'] == 'removed' for job_id in before)
            # A slow cancellation reply must not replace a different job opened meanwhile.
            hold = web_service.path.parent / 'hold'
            hold.touch()
            delayed = []
            def delay_cancel(route):
                delayed.append((route, route.fetch()))
            try:
                page.locator('nav [data-view=new]').click()
                page.locator('#profile-label').fill('Delayed cancellation')
                with page.expect_response(lambda response: response.url.endswith('/api/jobs') and response.request.method == 'POST') as created:
                    page.locator('#run-report').click()
                assert created.value.status == 202
                cancelled_id = created.value.json()['id']
                sync_api.expect(page.locator('#job-title')).to_contain_text(cancelled_id[:8])
                sync_api.expect(page.locator('#job-output')).to_contain_text('fixture output', timeout=20000)
                page.route('**/api/jobs/*/cancel', delay_cancel)
                page.locator('#job-actions').get_by_role('button', name='Cancel', exact=True).click()
                page.locator('nav [data-view=jobs]').click()
                page.get_by_role('textbox', name='Filter jobs-table').fill(job_url.rsplit('/', 1)[-1])
                page.locator('#jobs-table tbody').get_by_role('button', name='Open', exact=True).click()
                sync_api.expect(page.locator('#job-status')).to_contain_text('success')
                title = page.locator('#job-title').inner_text()
                with page.expect_response(lambda response: response.url.endswith('/cancel')):
                    delayed[0][0].fulfill(response=delayed[0][1])
                # A subsequent UI action ensures the cancellation handler has run.
                page.locator('#theme').click()
                sync_api.expect(page.locator('#job-title')).to_have_text(title)
                sync_api.expect(page.locator('#job-status')).to_contain_text('success')
                wait_for(lambda: State(web_service.data_dir).job(cancelled_id)['phase'] == 'finished')
            finally:
                hold.unlink(missing_ok=True)
                page.unroute('**/api/jobs/*/cancel', delay_cancel)
            # Exercise an enabled threshold through the form, daemon, Reports and download.
            page.locator('nav [data-view=automation]').click()
            page.locator('#new-rule').click()
            page.locator('#rule-id').fill('browser_automatic')
            page.locator('#rule-enabled').check()
            page.locator('#rule-profile').select_option('browser_auto')
            condition = page.locator('#rule-condition')
            condition.get_by_label('Metric', exact=True).select_option('host.memory_available_pct')
            condition.get_by_label('Threshold', exact=True).fill('0')
            recovery = page.locator('#rule-recovery')
            recovery.get_by_label('Metric', exact=True).select_option('host.memory_available_pct')
            recovery.get_by_label('Comparison', exact=True).select_option('lt')
            page.locator('#rule-form button[type=submit]').click()
            sync_api.expect(page.locator('#rule-editor')).to_be_hidden()
            page.locator('#start-daemon').click()
            state = State(web_service.data_dir)
            automatic = wait_for(lambda: next((j for j in state.jobs() if
                j['source'] == 'daemon' and j['phase'] == 'finished'), None))
            assert automatic['result'] == 'success' and automatic['archive_status'] == 'ready'
            assert automatic['trigger']['rule_id'] == 'browser_automatic'
            assert automatic['trigger']['evidence'][0]['measured'] > 0
            sync_api.expect(page.locator('#rules-table')).to_contain_text('fired', timeout=10000)
            page.locator('#stop-daemon').click()
            sync_api.expect(page.locator('#daemon-badge')).to_have_text('Daemon not running', timeout=10000)
            page.locator('nav [data-view=reports]').click()
            row = page.locator('#reports-table tbody tr').filter(has_text='Browser automatic report')
            with page.expect_download() as info:
                row.get_by_role('link', name='Download', exact=True).click()
            from pg_diag.service.archive import Archives
            manifest = Archives.verify(Path(info.value.path()))
            assert manifest['id'] == automatic['id'] and manifest['source'] == 'daemon'
            assert {'report.html', 'trigger.json'} <= {f['name'] for f in manifest['files']}
            assert not errors, errors
            browser.close()
    finally:
        control = DaemonControl(Runtime(web_service, 'web'))
        control.request('stop', 'test-cleanup')
        wait_for(lambda: control.status()['phase'] == 'stopped')
        server.terminate()
        _, stderr = server.communicate(timeout=30)
        assert server.returncode == 0, stderr.decode()
