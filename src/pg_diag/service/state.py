"""Local durable job records and transactional admission of the two slots."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from .common import ServiceError, digest


class State:
    def __init__(self, root):
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / 'state.sqlite'
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, slot TEXT NOT NULL, phase TEXT NOT NULL,
                    created REAL NOT NULL, finished REAL, data TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS active_slot ON jobs(slot) WHERE phase != 'finished';
                CREATE TABLE IF NOT EXISTS requests (
                    key TEXT PRIMARY KEY, hash TEXT NOT NULL, status INTEGER NOT NULL,
                    data TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, created REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
            ''')
        self.path.chmod(0o600)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=10000')
        return db

    @contextmanager
    def connect(self):
        db = self._connect()
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        db = self._connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def get_meta(self, key, default=None):
        with self.connect() as db:
            row = db.execute('SELECT data FROM meta WHERE key=?', (key,)).fetchone()
            return json.loads(row['data']) if row else default

    def set_meta(self, key, value):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, json.dumps(value, allow_nan=False)))

    def event(self, kind, value):
        with self.connect() as db:
            db.execute('INSERT INTO events(created,kind,data) VALUES (?,?,?)',
                       (time.time(), kind, json.dumps(value, allow_nan=False)))

    def events(self, limit=100):
        with self.connect() as db:
            return [dict(row) | {'data': json.loads(row['data'])} for row in
                    db.execute('SELECT * FROM events ORDER BY id DESC LIMIT ?', (limit,))]

    def job(self, job_id):
        with self.connect() as db:
            row = db.execute('SELECT data FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not row:
                raise ServiceError('not_found', 'Job not found', 404)
            return json.loads(row['data'])

    def jobs(self, limit=300, *, active=False):
        with self.connect() as db:
            query = "SELECT data FROM jobs" + (" WHERE phase != 'finished'" if active else '')
            return [json.loads(row['data']) for row in db.execute(query + ' ORDER BY created DESC LIMIT ?', (limit,))]

    @staticmethod
    def _update(db, job):
        db.execute('UPDATE jobs SET slot=?,phase=?,finished=?,data=? WHERE id=?',
                   (job['slot'], job['phase'], job.get('finished_at'), json.dumps(job, allow_nan=False), job['id']))

    def update(self, job_id, **changes):
        with self.transaction() as db:
            row = db.execute('SELECT data FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not row:
                raise ServiceError('not_found', 'Job not found', 404)
            job = json.loads(row['data'])
            job.update(changes)
            self._update(db, job)
            return job

    def admit(self, slot, profile, actor, revision, owner, *, key=None, trigger=None, retry_of=None, target=None):
        request_hash = digest({'slot': slot, 'profile': profile, 'retry_of': retry_of, 'trigger': trigger, 'target': target})
        error = None
        with self.transaction() as db:
            previous = db.execute('SELECT * FROM requests WHERE key=?', (key,)).fetchone() if key else None
            if previous:
                if previous['hash'] != request_hash:
                    raise ServiceError('idempotency_conflict', 'Key already used for different parameters', 409)
                data = json.loads(previous['data'])
                if previous['status'] != 202:
                    raise ServiceError(data['error'], data['message'], previous['status'],
                                       **{k: v for k, v in data.items() if k not in ('error', 'message')})
                return data['id'], False
            active = db.execute("SELECT id FROM jobs WHERE slot=? AND phase != 'finished'", (slot,)).fetchone()
            if active:
                error = ServiceError('slot_busy', f'The {slot} slot is busy', 409, active_job=active['id'])
                data, status = error.payload(), 409
            else:
                job_id = uuid.uuid4().hex
                job = {'id': job_id, 'slot': slot, 'source': slot, 'phase': 'starting',
                       'created_at': time.time(), 'finished_at': None, 'profile': profile,
                       'actor': actor, 'revision': revision, 'owner': owner, 'guard': None,
                       'result': None, 'reason': None, 'archive_status': 'none', 'archive': None,
                       'trigger': trigger, 'retry_of': retry_of, 'cancel_requested': False,
                       'progress': None, 'target': target}
                db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?)',
                           (job_id, slot, 'starting', job['created_at'], None, json.dumps(job)))
                data, status = {'id': job_id}, 202
            if key:
                db.execute('INSERT INTO requests VALUES (?,?,?,?,?)',
                           (key, request_hash, status, json.dumps(data), time.time()))
        if error:
            self.event('skipped_busy' if slot == 'daemon' else 'rejected_busy',
                       {'slot': slot, 'actor': actor, 'trigger': trigger, **error.payload()})
            raise error
        return data['id'], True

    def cancel(self, job_id, actor):
        with self.transaction() as db:
            row = db.execute('SELECT data FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not row:
                raise ServiceError('not_found', 'Job not found', 404)
            job = json.loads(row['data'])
            if job['phase'] in ('finished', 'finalizing'):
                raise ServiceError('not_collecting', 'Collection has already finished', 409)
            job.update(cancel_requested=True, cancelled_by=actor)
            self._update(db, job)
        return job
