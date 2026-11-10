"""Behavioral coverage for local admission, config, rule windows and archives."""
from __future__ import annotations

import copy
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from pg_diag.service.archive import Archives
from pg_diag.service.common import ServiceError, digest
from pg_diag.service.config import ConfigStore, load_settings, read_yaml, validate_automation
from pg_diag.service.rules import History, RuleEngine
from pg_diag.service.state import State


def test_catalog_modes_match_collection_requirements():
    from pg_diag.service.catalog import catalog, content
    from pg_diag.planner import collection_requirements
    data = catalog()
    for mode in data['commands']:
        compatible = {item['id'] for item in data['items'] if mode in item['modes']}
        required = collection_requirements(content(), mode=mode, collection_mode='local')
        assert compatible == set(required.host_item_ids + required.database_item_ids)
    chart = next(item for item in data['items'] if item['id'] == 'snapshot_charts_db.database_backends')
    assert chart['modes'] == ['snapshots']
    assert all(item['id'].startswith('server_log.') for item in data['items'] if 'logs' in item['modes'])


def test_strict_config_and_preserved_last_good(service_files):
    state = State(service_files.data_dir)
    store = ConfigStore(service_files, state)
    initial = store.load()
    revision = store.revision
    for invalid in ('a: 1\na: 2', 'a: &a [*a]', '!!python/object:os.system {}'):
        with pytest.raises(ServiceError):
            read_yaml(invalid)
    cfg = copy.deepcopy(initial)
    cfg['profiles']['full_5m']['selection']['tags'] = ['CPU']
    with pytest.raises(ServiceError):
        validate_automation(cfg, service_files)
    service_files.automation_file.write_text('broken: [')
    assert store.load() == initial and store.error and store.revision == revision
    with pytest.raises(ServiceError, match='changed'):
        store.save(yaml.safe_dump(initial), revision, 'writer')
    current = digest(service_files.automation_file.read_text())
    initial['archive']['retention'] = '2d'
    store.save(yaml.safe_dump(initial), current, 'writer')
    assert store.load()['archive']['retention'] == '2d'
    assert store.error is None


def test_remote_and_unknown_parameters_are_rejected(service_files):
    config = yaml.safe_load(service_files.path.read_text())
    config['database']['host'] = '192.0.2.8'
    service_files.path.write_text(yaml.safe_dump(config))
    with pytest.raises(ServiceError, match='local'):
        load_settings(service_files.path)
    cfg = read_yaml(service_files.automation_file.read_text())
    cfg['profiles']['full_5m']['parameters']['content'] = '/tmp/custom'
    with pytest.raises(ServiceError, match='unknown'):
        validate_automation(cfg, service_files)


def test_two_slots_and_atomic_rejections_and_idempotency(tmp_path):
    state = State(tmp_path)
    profile = {'command': 'snapshots'}
    def admit(i):
        try:
            return state.admit('web', profile, 'writer', 'rev', None, key=str(i))[0]
        except ServiceError as exc:
            assert exc.code == 'slot_busy'
            return None
    with ThreadPoolExecutor(max_workers=12) as workers:
        outcomes = list(workers.map(admit, range(12)))
    assert sum(value is not None for value in outcomes) == 1
    winner = next(i for i, value in enumerate(outcomes) if value)
    assert state.admit('web', profile, 'writer', 'rev', None, key=str(winner)) == (outcomes[winner], False)
    daemon, _ = state.admit('daemon', profile, 'rule', 'rev', None)
    assert len(state.jobs(active=True)) == 2
    state.update(outcomes[winner], phase='finished', finished_at=time.time())
    loser = next(i for i, value in enumerate(outcomes) if value is None)
    with pytest.raises(ServiceError, match='busy'):
        state.admit('web', profile, 'writer', 'rev', None, key=str(loser))
    assert state.job(daemon)['phase'] == 'starting'
    with pytest.raises(ServiceError, match='different'):
        state.admit('web', {'command': 'logs'}, 'writer', 'rev', None, key=str(winner))
    with pytest.raises(ServiceError, match='different'):
        state.admit('web', profile, 'writer', 'rev', None, key=str(winner), target={'database': 'another'})


def test_weighted_windows_unknown_and_three_valued_logic():
    history = History()
    for t, v in [(0, 20), (2, 80), (10, 80)]:
        history.add(t, {'cpu': v}, 100)
    assert history.aggregate('cpu', 'mean', 10, 10, 10) == 68
    assert history.aggregate('cpu', 'mean', 11, 10, 10) is None
    assert history.aggregate('cpu', 'last', 0, 25, 10) is None
    known = {'metric': 'cpu', 'aggregate': 'last', 'operator': 'gt', 'value': 50}
    unknown = {**known, 'metric': 'missing'}
    assert history.evaluate({'any': [known, unknown]}, 10, 10, []) is True
    assert history.evaluate({'all': [known, unknown]}, 10, 10, []) is None


@pytest.mark.parametrize(('aggregate', 'old', 'latest'), [('max', 0, 100), ('min', 100, 0)])
def test_window_extrema_include_the_current_measurement(aggregate, old, latest):
    history = History()
    for stamp, value in [(0, old), (5, old), (10, latest)]:
        history.add(stamp, {'metric': value}, 30)
    assert history.aggregate('metric', aggregate, 10, 10, 15) == latest
    # Mean remains time-weighted; a sample at the right boundary has zero duration.
    assert history.aggregate('metric', 'mean', 10, 10, 15) == old
    history.add(15, {'metric': None}, 30)
    assert history.aggregate('metric', aggregate, 10, 15, 15) is None


def test_unreadable_config_encoding_preserves_last_good(service_files):
    state = State(service_files.data_dir)
    store = ConfigStore(service_files, state)
    original = service_files.automation_file.read_bytes()
    initial = store.load()
    revision = store.revision
    service_files.automation_file.write_bytes(original + b'\n# invalid UTF-8: \xff\n')
    assert store.load() == initial
    assert store.error and store.revision == revision
    # A new daemon also recovers the persisted configuration.
    restarted = ConfigStore(service_files, state)
    assert restarted.load() == initial and restarted.error
    service_files.automation_file.write_bytes(original)
    assert store.load() == initial and store.error is None


def test_busy_episode_not_replayed_and_restart_preserves_latch(service_files):
    cfg = read_yaml(service_files.automation_file.read_text())
    rule = cfg['rules'][1]
    rule['enabled'] = True
    rule['recovery']['for'] = '0s'
    cfg['rules'] = [rule]
    state = State(service_files.data_dir)
    engine = RuleEngine(state)
    calls = []
    def busy(*args, **kwargs):
        calls.append(1)
        raise ServiceError('slot_busy', 'busy', 409)
    sample = {'pg.lock_wait_max_seconds': 40, 'pg.lock_waiting_sessions': 1}
    assert engine.step(cfg, sample, busy, now=0, wall=0)[0]['status'] == 'suppressed_busy'
    engine.step(cfg, sample, busy, now=5, wall=5)
    engine = RuleEngine(state)
    engine.step(cfg, sample, busy, now=10, wall=10)
    assert len(calls) == 1
    engine.step(cfg, {'pg.lock_wait_max_seconds': 0, 'pg.lock_waiting_sessions': 0}, busy, now=15, wall=15)
    engine.step(cfg, sample, busy, now=20, wall=20)
    assert len(calls) == 2


def test_sampling_gap_resets_confirmation(service_files):
    cfg = read_yaml(service_files.automation_file.read_text())
    rule = cfg['rules'][1]
    rule.update(enabled=True, **{'for': '10s'})
    cfg['rules'] = [rule]
    engine = RuleEngine(State(service_files.data_dir))
    calls = []
    def submit(*args, **kwargs):
        calls.append(1)
        return {'id': 'job'}
    sample = {'pg.lock_wait_max_seconds': 35, 'pg.lock_waiting_sessions': 1}
    engine.step(cfg, sample, submit, now=0, wall=0)
    engine.step(cfg, sample, submit, now=30, wall=30)
    assert not calls
    engine.step(cfg, sample, submit, now=40, wall=40)
    assert len(calls) == 1


def test_edit_resets_window_and_cooldown_starts_after_collection(service_files):
    cfg = read_yaml(service_files.automation_file.read_text())
    rule = cfg['rules'][1]
    rule.update(enabled=True, cooldown='10s')
    rule['condition'].update(aggregate='mean', window='10s')
    rule['recovery']['for'] = '0s'
    cfg['rules'] = [rule]
    state = State(service_files.data_dir)
    engine = RuleEngine(state)
    calls = []
    def submit(profile, actor, **kwargs):
        job, _ = state.admit('daemon', profile, actor, 'rev', None)
        calls.append(job)
        return {'id': job}
    sample = {'pg.lock_wait_max_seconds': 40, 'pg.lock_waiting_sessions': 1}
    engine.step(cfg, sample, submit, now=0, wall=100)
    engine.step(cfg, sample, submit, now=5, wall=105)
    rule['condition']['value'] = 31
    assert engine.step(cfg, sample, submit, now=10, wall=110)[0]['status'] == 'unknown'
    engine.step(cfg, sample, submit, now=15, wall=115)
    assert not calls
    engine.step(cfg, sample, submit, now=20, wall=120)
    assert len(calls) == 1
    engine.step(cfg, sample, submit, now=25, wall=125)
    state.update(calls[0], phase='finished', result='cancelled', finished_at=130)
    status = engine.step(cfg, {'pg.lock_wait_max_seconds': 0, 'pg.lock_waiting_sessions': 0},
                         submit, now=30, wall=130)[0]
    assert status['cooldown_until'] == 140 and status['status'] == 'cooldown'
    engine.step(cfg, sample, submit, now=35, wall=135)
    assert len(calls) == 1


def test_archive_rotation_publication_recovery_and_open_download(service_files):
    state = State(service_files.data_dir)
    class Policy:
        revision = 'revision'
        def __init__(self):
            self.policy = {'retention': '30d', 'max_total_bytes': 1_000_000_000}
        def load(self):
            return {'archive': self.policy}
    config = Policy()
    archives = Archives(service_files, state, config)
    profile = {'command': 'one-shot', 'parameters': {'output_format': ['html']}}
    def prepare(slot, age):
        job, _ = state.admit(slot, profile, 'writer', 'rev', None)
        work = service_files.data_dir / 'work' / job
        work.mkdir(parents=True)
        (work / 'report.html').write_bytes(b'<html>' + os.urandom(20000).hex().encode() + b'</html>')
        state.update(job, phase='finalizing', result='success', finished_at=time.time() - age)
        archives.package(job)
        state.update(job, phase='finished')
        return job
    old = prepare('web', 100)
    reader = archives.open(old)
    newer = prepare('daemon', 1)
    new_size = archives.path(newer).stat().st_size
    config.policy['max_total_bytes'] = new_size + 10
    archives.rotate()
    assert state.job(old)['archive_removed_reason'] == 'size_limit'
    assert not archives.path(old).exists() and reader.read(2) == b'\x1f\x8b'
    reader.close()
    assert archives.verify(archives.path(newer))['id'] == newer
    with pytest.raises(ServiceError) as exc:
        archives.open(old)
    assert exc.value.status == 410
    config.policy['retention'] = '1ms'
    archives.rotate()
    assert not archives.path(newer).exists()


def test_too_large_archive_keeps_existing_report_and_recovery_finishes_publication(service_files):
    from pg_diag.service.runner import Runtime
    runtime = Runtime(service_files, 'web')
    policy = {'archive': {'retention': '30d', 'max_total_bytes': 1_000_000}}
    runtime.config.load = lambda: policy
    profile = {'command': 'one-shot', 'parameters': {'output_format': ['html']}}
    first, _ = runtime.state.admit('web', profile, 'writer', 'rev', None)
    work = service_files.data_dir / 'work' / first
    work.mkdir(parents=True)
    (work / 'report.html').write_text('<html>valid</html>')
    runtime.state.update(first, phase='finalizing', result='success', finished_at=time.time())
    runtime.archives.package(first)
    # Simulate crash after rename/index, before the supervisor's final phase update.
    runtime.recover()
    assert runtime.state.job(first)['phase'] == 'finished'
    assert runtime.state.job(first)['archive_status'] == 'ready'
    size = runtime.archives.path(first).stat().st_size
    second, _ = runtime.state.admit('web', profile, 'writer', 'rev', None)
    work = service_files.data_dir / 'work' / second
    work.mkdir(parents=True)
    (work / 'report.html').write_text('<html>' + os.urandom(10000).hex() + '</html>')
    policy['archive']['max_total_bytes'] = size + 100
    runtime.state.update(second, phase='finalizing', result='success', finished_at=time.time())
    runtime.archives.package(second)
    assert runtime.state.job(second)['archive_status'] == 'error'
    assert runtime.archives.path(first).is_file() and (work / 'report.html').is_file()
    runtime.archives.path(second).write_bytes(b'corrupt interrupted publication')
    runtime.recover()
    assert runtime.state.job(second)['phase'] == 'finished'
    assert runtime.state.job(second)['archive_status'] == 'error'


def test_manual_archive_deletion_preserves_history_and_handles_partial_failure(service_files, monkeypatch):
    state = State(service_files.data_dir)
    archives = Archives(service_files, state, ConfigStore(service_files, state))
    profile = {'command': 'one-shot', 'parameters': {'output_format': ['html']}}
    def prepare():
        job, _ = state.admit('web', profile, 'writer', 'rev', None)
        work = service_files.data_dir / 'work' / job
        work.mkdir(parents=True)
        (work / 'report.html').write_text('<html>report</html>')
        (work / 'events.jsonl').write_text('{"text":"collection output"}\n')
        state.update(job, phase='finalizing', result='success', finished_at=time.time())
        archives.package(job)
        state.update(job, phase='finished')
        return job
    first, second, keep = prepare(), prepare(), prepare()
    for invalid in (None, [], first, [first, {}], [first, None], [first] * 10001):
        with pytest.raises(ServiceError) as exc:
            archives.delete(invalid, 'writer')
        assert exc.value.status == 400
    with pytest.raises(ServiceError) as exc:
        archives.delete([first, '../unknown'], 'writer')
    assert exc.value.status == 404 and archives.path(first).is_file()
    active, _ = state.admit('web', profile, 'writer', 'rev', None)
    with pytest.raises(ServiceError) as exc:
        archives.delete([first, active], 'writer')
    assert exc.value.status == 409 and archives.path(first).is_file()

    original_unlink = Path.unlink
    def restricted_unlink(path, *args, **kwargs):
        if path == archives.path(second):
            raise PermissionError('Deletion denied by filesystem')
        return original_unlink(path, *args, **kwargs)
    with archives.open(first) as download, monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', restricted_unlink)
        result = archives.delete([first, second, first], 'writer')
        assert result == {'deleted': [first], 'failed': [{'id': second, 'message': 'Deletion denied by filesystem'}]}
        assert download.read(2) == b'\x1f\x8b'
    assert not archives.path(first).exists()
    assert archives.path(second).is_file() and archives.path(keep).is_file()
    assert {entry['id'] for entry in archives.list()} == {second, keep}
    assert state.job(second)['archive_status'] == 'ready'
    assert state.job(first)['archive_removed_reason'] == 'user_deleted'
    assert (service_files.data_dir / 'work' / first / 'events.jsonl').read_text() == '{"text":"collection output"}\n'
    with pytest.raises(ServiceError) as exc:
        archives.open(first)
    assert exc.value.status == 410
    assert archives.delete([first, second], 'writer') == {'deleted': [first, second], 'failed': []}
    assert not archives.path(second).exists() and archives.path(keep).is_file()
    event = state.events()[0]
    assert event['kind'] == 'archives_deleted' and event['data']['actor'] == 'writer'
