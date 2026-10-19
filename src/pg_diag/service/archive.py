"""Atomic archive publication and one shared age/size retention policy."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
import time

from pg_diag import __version__
from .common import FileLock, ServiceError, atomic_write, seconds


class DeadlineReader:
    def __init__(self, stream, deadline):
        self.stream, self.deadline = stream, deadline

    def read(self, size=-1):
        if time.monotonic() > self.deadline:
            raise TimeoutError('Archive packaging deadline exceeded')
        return self.stream.read(size)


class Archives:
    def __init__(self, settings, state, config):
        self.settings, self.state, self.config = settings, state, config
        self.root = settings.data_dir
        self.directory = self.root / 'archives'
        self.directory.mkdir(exist_ok=True, mode=0o700)

    def lock(self):
        return FileLock(self.root / 'locks/maintenance')

    def path(self, job_id):
        # IDs always come from State, never from a browser-supplied filesystem path.
        return self.directory / f'{job_id}.tar.gz'

    def remove(self, job, reason):
        # Persist intent first; an interrupted unlink is completed on the next pass.
        self.state.update(job['id'], archive_status='removed', archive_removed_reason=reason)
        self.path(job['id']).unlink(missing_ok=True)
        shutil.rmtree(self.root / 'work' / job['id'], ignore_errors=True)

    def _rotate(self, policy):
        now = time.time()
        retention = seconds(policy['retention'])
        jobs = self.state.jobs(limit=1_000_000)
        ready = []
        for job in jobs:
            if job['archive_status'] == 'removed':
                self.path(job['id']).unlink(missing_ok=True)
            elif job['archive_status'] == 'ready':
                path = self.path(job['id'])
                if not path.is_file():
                    self.state.update(job['id'], archive_status='error', archive_error='Archive file is missing')
                elif now - job['finished_at'] >= retention:
                    self.remove(job, 'retention')
                else:
                    ready.append((job, path.stat().st_size))
        total = sum(size for _, size in ready)
        for job, size in sorted(ready, key=lambda pair: (pair[0]['finished_at'], pair[0]['id'])):
            if total <= policy['max_total_bytes']:
                break
            self.remove(job, 'size_limit')
            total -= size
        cutoff = now - retention
        with self.state.transaction() as db:
            # Preserve jobs referenced by an active rule latch/cooldown.
            protected = {v.get('job_id') for row in db.execute("SELECT data FROM meta WHERE key LIKE 'rule:%'")
                         if isinstance((v := json.loads(row['data'])), dict)}
            for job in jobs:
                if (job['phase'] == 'finished' and job.get('finished_at', now) < cutoff
                        and job['id'] not in protected):
                    self.path(job['id']).unlink(missing_ok=True)
                    shutil.rmtree(self.root / 'work' / job['id'], ignore_errors=True)
                    db.execute('DELETE FROM jobs WHERE id=?', (job['id'],))
            db.execute('DELETE FROM events WHERE created < ?', (cutoff,))
            db.execute('DELETE FROM requests WHERE created < ?', (cutoff,))
        current = self.config.revision
        for path in (self.root / 'config-history').glob('*.yaml'):
            if path.stem != current and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)

    def rotate(self):
        with self.lock():
            policy = self.config.load()['archive']
            self._rotate(policy)

    def package(self, job_id):
        job = self.state.job(job_id)
        work = self.root / 'work' / job_id
        work.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state.update(job_id, archive_status='building')
        deadline = time.monotonic() + 300
        temporary = self.directory / f'.{job_id}.partial'
        try:
            allowed = ('report.json', 'report.html', 'report.log', 'stdout.log', 'stderr.log')
            paths = [work / name for name in allowed if (work / name).is_file() and not (work / name).is_symlink()]
            if job.get('trigger'):
                atomic_write(work / 'trigger.json', json.dumps(job['trigger'], ensure_ascii=False))
                paths.append(work / 'trigger.json')
            manifest = {key: job.get(key) for key in
                        ('id', 'source', 'actor', 'profile', 'revision', 'created_at', 'finished_at',
                         'result', 'reason', 'retry_of', 'exit_code', 'target')}
            manifest['pg_diag_version'] = __version__
            manifest['files'] = []
            for path in paths:
                h = hashlib.sha256()
                with path.open('rb') as source:
                    for block in iter(lambda: source.read(1024 * 1024), b''):
                        if time.monotonic() > deadline:
                            raise TimeoutError('Archive hashing deadline exceeded')
                        h.update(block)
                manifest['files'].append({'name': path.name, 'size': path.stat().st_size, 'sha256': h.hexdigest()})
            manifest['missing_outputs'] = [f'report.{fmt}' for fmt in job['profile']['parameters']['output_format']
                                           if not (work / f'report.{fmt}').is_file()]
            with temporary.open('wb') as output:
                os.chmod(temporary, 0o600)
                with tarfile.open(fileobj=output, mode='w:gz', compresslevel=6) as archive:
                    data = json.dumps(manifest, ensure_ascii=False).encode()
                    info = tarfile.TarInfo('manifest.json')
                    info.size, info.mode = len(data), 0o600
                    archive.addfile(info, io.BytesIO(data))
                    for path in paths:
                        info = archive.gettarinfo(str(path), arcname=path.name)
                        info.uid, info.gid, info.uname, info.gname = 0, 0, '', ''
                        with path.open('rb') as source:
                            archive.addfile(info, DeadlineReader(source, deadline))
                output.flush()
                os.fsync(output.fileno())
            self.verify(temporary, deadline=deadline)
            with self.lock():
                policy = self.config.load()['archive']
                size = temporary.stat().st_size
                if size > policy['max_total_bytes']:
                    raise ServiceError('too_large', 'Archive exceeds the 1 GB quota')
                if time.time() - job['finished_at'] >= seconds(policy['retention']):
                    self.remove(job, 'retention')
                    return
                os.replace(temporary, self.path(job_id))
                directory_fd = os.open(self.directory, os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                self.state.update(job_id, archive_status='ready', archive={
                    'size': size, 'published_at': time.time(), 'missing_outputs': manifest['missing_outputs']},
                    archive_error=None)
                self._rotate(policy)
            # Keep bounded events until retention, but not duplicate report payloads.
            for path in paths:
                path.unlink(missing_ok=True)
        except Exception as exc:
            self.state.update(job_id, archive_status='error', archive_error=str(exc))
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def verify(path, *, deadline=None):
        deadline = time.monotonic() + 300 if deadline is None else deadline
        try:
            with tarfile.open(path, 'r|gz') as archive:
                member = archive.next()
                if not member or member.name != 'manifest.json' or not member.isfile() or member.size > 1_048_576:
                    raise ValueError('Invalid archive manifest')
                manifest = json.load(archive.extractfile(member))
                expected = {entry['name']: entry for entry in manifest['files']}
                seen = set()
                for member in archive:
                    if member.name == 'manifest.json':
                        continue
                    entry = expected.get(member.name)
                    if not entry or member.name in seen or not member.isfile() or member.size != entry['size']:
                        raise ValueError('Archive contents mismatch')
                    seen.add(member.name)
                    h = hashlib.sha256()
                    with archive.extractfile(member) as source:
                        for block in iter(lambda: source.read(1024 * 1024), b''):
                            if time.monotonic() > deadline:
                                raise TimeoutError('Archive verification deadline exceeded')
                            h.update(block)
                    if h.hexdigest() != entry['sha256']:
                        raise ValueError('Archive checksum mismatch')
                if seen != set(expected):
                    raise ValueError('Archive files missing')
                return manifest
        except (tarfile.TarError, KeyError, EOFError, TypeError) as exc:
            raise ValueError(f'Invalid archive: {exc}') from exc

    def list(self):
        with self.lock():
            policy = self.config.load()['archive']
            return [{k: job.get(k) for k in ('id', 'source', 'actor', 'result', 'reason', 'finished_at', 'archive', 'target')}
                    | {'label': job['profile'].get('label', job['profile']['command']),
                       'expires_at': job['finished_at'] + seconds(policy['retention'])}
                    for job in self.state.jobs(limit=10000) if job['archive_status'] == 'ready']

    def open(self, job_id):
        with self.lock():
            job = self.state.job(job_id)
            if job['archive_status'] != 'ready':
                raise ServiceError('archive_removed', 'Archive is not available', 410)
            try:
                return self.path(job_id).open('rb')
            except FileNotFoundError as exc:
                raise ServiceError('archive_removed', 'Archive is not available', 410) from exc

    def delete(self, job_ids, actor):
        if (not isinstance(job_ids, list) or not 1 <= len(job_ids) <= 10000
                or not all(isinstance(job_id, str) and job_id for job_id in job_ids)):
            raise ServiceError('invalid_request', 'Select one or more archive IDs (maximum 10000)')
        deleted, failed = [], []
        with self.lock():
            jobs = [self.state.job(job_id) for job_id in dict.fromkeys(job_ids)]
            if any(job['phase'] != 'finished' or job['archive_status'] not in ('ready', 'removed')
                   for job in jobs):
                raise ServiceError('archive_busy', 'Only completed archives can be deleted', 409)
            for job in jobs:
                # Retain the job and output; persist intent so rotation can finish after a crash.
                self.state.update(job['id'], archive_status='removed', archive_removed_reason='user_deleted')
                try:
                    self.path(job['id']).unlink(missing_ok=True)
                except OSError as exc:
                    self.state.update(job['id'], archive_status=job['archive_status'],
                                      archive_removed_reason=job.get('archive_removed_reason'))
                    failed.append({'id': job['id'], 'message': str(exc)})
                else:
                    deleted.append(job['id'])
            self.state.event('archives_deleted', {'actor': actor, 'ids': deleted, 'failed': failed})
        return {'deleted': deleted, 'failed': failed}
