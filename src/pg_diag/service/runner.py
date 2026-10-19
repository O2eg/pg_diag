"""Owner lifecycle, admission and the adapter for the existing pg-diag CLI."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

from pg_diag import __version__
from .archive import Archives
from .common import FileLock, ServiceError, is_alive, process_identity
from .config import ConfigStore, validate_profile
from .state import State


def argv_for(settings, profile, work, target=None):
    args = [settings.executable, profile['command'], '--collection-mode', 'local', '--out', str(work)]
    if profile['command'] != 'logs':
        database = dict(settings.database)
        if target:
            database.update({key: target[key] for key in ('host', 'port', 'database') if target.get(key) is not None})
        for key, value in database.items():
            args.append('--' + key + '=' + str(value))
    else:
        source = ({'directory': target['log_directory'], 'timezone': target.get('log_timezone')}
                  if target and target.get('log_directory') else settings.log_sources[profile['log_source']])
        args.append('--log-dir=' + source['directory'])
        if source.get('timezone'):
            args.extend(['--log-timezone', source['timezone']])
    selection = profile['selection']
    for key, flag in (('item_ids', '--item-id'), ('tags', '--tags'), ('item_types', '--item-type')):
        if key in selection:
            args.extend([flag, ','.join(selection[key])])
    for key, value in profile['parameters'].items():
        flag = '--' + key.replace('_', '-')
        if isinstance(value, bool):
            if value:
                args.append(flag)
        else:
            args.extend([flag, ','.join(value) if isinstance(value, list) else str(value)])
    return args


class Runtime:
    def __init__(self, settings, slot):
        self.settings, self.slot = settings, slot
        self.state = State(settings.data_dir)
        self.config = ConfigStore(settings, self.state)
        self.archives = Archives(settings, self.state, self.config)
        self.identity = process_identity(os.getpid())
        self.instance = None
        self.children = {}
        self.lifecycle = threading.RLock()
        self.stopping = False
        self.last_cleanup = 0
        self.last_recovery = 0

    def start(self):
        try:
            self.instance = FileLock(self.settings.data_dir / f'locks/instance-{self.slot}', blocking=False)
        except BlockingIOError as exc:
            raise ServiceError('already_running', f'{self.slot} is already running for this data_dir', 409) from exc
        try:
            version = subprocess.run([self.settings.executable, '--version'], capture_output=True,
                                     text=True, timeout=10, stdin=subprocess.DEVNULL)
            if version.returncode or version.stdout.strip() != f'pg-diag {__version__}':
                raise ServiceError('incompatible_cli', 'Use pg-diag from the same package version')
            self.recover()
            self.tick()
        except BaseException:
            self.instance.close()
            self.instance = None
            raise

    def submit(self, profile, actor, *, key=None, trigger=None, retry_of=None, target=None):
        if self.stopping:
            raise ServiceError('stopping', 'Owner is stopping', 503)
        self.config.load()
        profile = validate_profile(profile, self.settings)
        revision = trigger.get('revision', self.config.revision) if trigger else self.config.revision
        job_id, created = self.state.admit(self.slot, profile, actor, revision,
                                          self.identity, key=key, trigger=trigger, retry_of=retry_of, target=target)
        if created:
            self._launch(job_id)
        return self.state.job(job_id)

    def _launch(self, job_id, *, archive_only=False):
        with self.lifecycle:
            return self._launch_locked(job_id, archive_only=archive_only)

    def _launch_locked(self, job_id, *, archive_only=False):
        life_read, life_write = os.pipe()
        lock = None
        try:
            if self.stopping:
                raise ServiceError('stopping', 'Owner is stopping', 503)
            lock = FileLock(self.settings.data_dir / f'locks/slot-{self.slot}', blocking=False)
            args = [sys.executable, '-m', 'pg_diag.service.guard', '--config', str(self.settings.path),
                    '--job', job_id, '--life-fd', str(life_read), '--slot-fd', str(lock.fd)]
            if archive_only:
                args.append('--archive-only')
            child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True,
                                     pass_fds=(life_read, lock.fd))
            self.children[job_id] = (child, life_write)
            life_write = -1
        except Exception as exc:
            self.state.update(job_id, phase='finished', result='failed', reason='guard_start_failed',
                              finished_at=time.time(), archive_status='error', archive_error=str(exc))
            raise ServiceError('runner_unavailable', 'Could not start report process', 503) from exc
        finally:
            os.close(life_read)
            if life_write >= 0:
                os.close(life_write)
            if lock:
                lock.close()

    def retry_archive(self, job_id):
        job = self.state.job(job_id)
        if job['phase'] != 'finished' or job['archive_status'] != 'error':
            raise ServiceError('not_retryable', 'Only a failed archive can be repackaged', 409)
        # The same record keeps its original source and immutable collection timestamp.
        with self.state.transaction() as db:
            if db.execute("SELECT 1 FROM jobs WHERE slot=? AND phase!='finished'", (self.slot,)).fetchone():
                raise ServiceError('slot_busy', 'The web slot is busy', 409)
            job.update(slot=self.slot, owner=self.identity, guard=None, phase='finalizing')
            self.state._update(db, job)
        self._launch(job_id, archive_only=True)
        return job

    def recover(self):
        for job in self.state.jobs(active=True):
            if is_alive(job.get('owner')) or is_alive(job.get('guard')):
                continue
            try:
                with FileLock(self.settings.data_dir / f"locks/slot-{job['slot']}", blocking=False):
                    if any(is_alive(p) for p in job.get('descendants', [])):
                        continue  # Never release an uncertain tree merely on stale heartbeat.
                    path = self.archives.path(job['id'])
                    if path.is_file():
                        manifest = self.archives.verify(path)
                        self.state.update(job['id'], phase='finished',
                                          result=job.get('result') or manifest['result'],
                                          finished_at=job.get('finished_at') or manifest['finished_at'],
                                          archive_status='ready', archive={'size': path.stat().st_size,
                                              'published_at': path.stat().st_mtime,
                                              'missing_outputs': manifest.get('missing_outputs', [])})
                    else:
                        self.state.update(job['id'], phase='finalizing',
                                          result=job.get('result') or 'interrupted',
                                          reason=job.get('reason') or 'owner_lost',
                                          finished_at=job.get('finished_at') or time.time())
                        self.archives.package(job['id'])
                        self.state.update(job['id'], phase='finished')
            except BlockingIOError:
                continue
            except (ValueError, OSError, ServiceError) as exc:
                self.state.update(job['id'], phase='finished',
                                  result=job.get('result') or 'interrupted',
                                  reason=job.get('reason') or 'owner_lost',
                                  finished_at=job.get('finished_at') or time.time(),
                                  archive_status='error', archive_error=str(exc))

    def tick(self):
        with self.lifecycle:
            for job_id, (child, fd) in list(self.children.items()):
                if child.poll() is not None:
                    os.close(fd)
                    del self.children[job_id]
                    try:
                        job = self.state.job(job_id)
                    except ServiceError as exc:
                        if exc.code == 'not_found':
                            continue  # Very short retention may already have removed a completed job.
                        raise
                    if job['phase'] != 'finished':
                        self.state.update(job_id, owner=None, guard=None, reason='guard_lost')
                        self.last_recovery = 0
        status = {'identity': self.identity, 'heartbeat': time.time(), 'stopping': self.stopping}
        try:
            cfg = self.config.load()
            status.update(revision=self.config.revision, config_error=self.config.error)
            if time.monotonic() - self.last_recovery >= 30:
                self.recover()
                self.last_recovery = time.monotonic()
            from .common import seconds
            if time.monotonic() - self.last_cleanup >= seconds(cfg['archive']['cleanup_interval']):
                self.archives.rotate()
                self.last_cleanup = time.monotonic()
        except (ServiceError, OSError) as exc:
            status['config_error'] = str(exc)
        self.state.set_meta(f'owner:{self.slot}', status)

    def stop(self):
        with self.lifecycle:
            self.stopping = True
            children = list(self.children.values())
            self.children.clear()
            for child, fd in children:
                os.close(fd)  # EOF makes the guard cancel, also used for abnormal owner death.
        for child, _ in children:
            try:
                child.wait(timeout=330)
            except subprocess.TimeoutExpired:
                # Do not kill the guard and orphan its collector; keep admission blocked.
                self.state.event('cleanup_pending', {'slot': self.slot, 'guard_pid': child.pid})
        self.state.set_meta(f'owner:{self.slot}', {'identity': None, 'heartbeat': time.time(), 'stopping': True})
        if self.instance:
            self.instance.close()
            self.instance = None
