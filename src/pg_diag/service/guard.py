"""Temporary per-job supervisor. EOF on the owner pipe cancels the collector.

This is an internal subprocess, not a service or an additional public entry point.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import selectors
import signal
import subprocess
import time
from pathlib import Path

from pg_diag.artifact_schema import validate_artifact
from pg_diag.errors import ValidationError
from .archive import Archives
from .common import is_alive, process_identity, seconds
from .config import ConfigStore, load_settings
from .runner import argv_for
from .state import State

LOG_LIMIT = 16 * 1024 * 1024
EVENT_LIMIT = 36 * 1024 * 1024


def descendants(pid):
    pending, seen, result = [pid], set(), []
    while pending:
        parent = pending.pop()
        if parent in seen:
            continue
        seen.add(parent)
        for path in Path(f'/proc/{parent}/task').glob('*/children'):
            try:
                children = [int(p) for p in path.read_text().split()]
            except OSError:
                continue
            for child in children:
                if child not in seen:
                    pending.append(child)
                    identity = process_identity(child)
                    if identity:
                        result.append(identity)
    return result


def signal_tree(identities, sig):
    for identity in identities:
        if is_alive(identity):
            try:
                os.kill(identity[0], sig)
            except ProcessLookupError:
                pass


def known_secrets(settings):
    secrets = [os.environ.get('PGPASSWORD', '')]
    path = settings.database.get('passfile')
    if path:
        try:
            for line in Path(path).read_text().splitlines():
                if line and not line.startswith('#'):
                    parts = re.split(r'(?<!\\):', line, maxsplit=4)
                    if len(parts) == 5:
                        secrets.append(re.sub(r'\\(.)', r'\1', parts[-1]))
        except OSError:
            pass
    return sorted({s for s in secrets if s}, key=len, reverse=True)


class Output:
    def __init__(self, work, secrets):
        self.secrets = secrets
        self.buffers = {'stdout': b'', 'stderr': b''}
        self.oversized = set()
        self.truncated = set()
        self.files = {name: (work / f'{name}.log').open('wb') for name in self.buffers}
        self.events = (work / 'events.jsonl').open('wb')
        self.progress = None
        self.last_message_at = None

    def emit(self, name, text):
        for secret in self.secrets:
            text = text.replace(secret, '[redacted]')
        match = re.search(r'progress=(\d+(?:\.\d+)?)%', text)
        if match:
            self.progress = min(100, max(0, float(match[1])))
        self.last_message_at = time.time()
        target = self.files[name]
        if target.tell() >= LOG_LIMIT:
            if name in self.truncated:
                return
            self.truncated.add(name)
            text = '\n[Output truncated; collection continues.]\n'
        data = text.encode('utf-8', errors='replace')
        target.write(data)
        target.flush()
        if self.events.tell() < EVENT_LIMIT:
            event = {'stream': name, 'time': self.last_message_at, 'text': text}
            self.events.write((json.dumps(event, ensure_ascii=False) + '\n').encode())
            self.events.flush()

    def feed(self, name, data, *, eof=False):
        buffer = self.buffers[name] + data
        while b'\n' in buffer:
            line, buffer = buffer.split(b'\n', 1)
            if name in self.oversized:
                self.oversized.remove(name)
            else:
                self.emit(name, line.decode(errors='replace') + '\n')
        if len(buffer) > 262144:
            if name not in self.oversized:
                self.emit(name, '[Oversized output line omitted.]\n')
            self.oversized.add(name)
            buffer = b''
        if eof and buffer and name not in self.oversized:
            self.emit(name, buffer.decode(errors='replace'))
            buffer = b''
        self.buffers[name] = buffer

    def close(self):
        for name, file in self.files.items():
            self.feed(name, b'', eof=True)
            file.close()
        self.events.close()


def classify(work, profile, returncode):
    formats = profile['parameters']['output_format']
    try:
        for fmt in formats:
            path = work / f'report.{fmt}'
            if not path.is_file() or not path.stat().st_size:
                return 'failed'
            if fmt == 'json':
                validate_artifact(json.loads(path.read_text()))
            else:
                with path.open() as source:
                    if '<html' not in source.read(4096).lower():
                        return 'failed'
        return 'success' if returncode == 0 else 'item_errors' if returncode == 1 else 'failed'
    except (ValueError, OSError, TypeError, ValidationError):
        return 'failed'


def execute(settings, state, job, life_fd):
    work = settings.data_dir / 'work' / job['id']
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    output = Output(work, known_secrets(settings))
    cancelled = [False]
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: cancelled.__setitem__(0, True))
    selector = selectors.DefaultSelector()
    os.set_blocking(life_fd, False)
    selector.register(life_fd, selectors.EVENT_READ, 'owner')
    child = None
    result, reason, exitcode = 'failed', None, None
    last_status, stop_at, cleanup_at = 0, None, None
    signalled = set()
    deadline = time.monotonic() + seconds(job['profile']['timeout'])
    try:
        # Check the owner channel before spawning, including an owner that died during startup.
        if selector.select(0):
            return 'interrupted', 'owner_lost', None
        if state.job(job['id'])['cancel_requested']:
            return 'cancelled', 'user_cancelled', None
        target = job.get('target')
        if not target:
            # Standalone daemon and older API callers use the configured target.
            import asyncio
            from .host import Inventory
            inspected = asyncio.run(Inventory(settings).inspect({'configured': True}, settings.database))
            target = {key: inspected.get(key) for key in ('name', 'host', 'port', 'database', 'database_user',
                      'data_directory', 'log_directory', 'log_timezone', 'identity')}
            target['instance_id'] = 'configured'
            if inspected['status'] != 'connected':
                target['identity'] = None
                target['database'] = settings.database.get('database')
            source = settings.log_sources.get(job['profile'].get('log_source'))
            if source:
                target.update(log_directory=source['directory'], log_timezone=source.get('timezone'))
            state.update(job['id'], target=target)
            if job['profile'].get('log_source') == 'instance' and inspected.get('logs_error'):
                raise RuntimeError(inspected['logs_error'])
        child = subprocess.Popen(argv_for(settings, job['profile'], work, target), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                 close_fds=True, env={**os.environ, 'PYTHONUNBUFFERED': '1'})
        state.update(job['id'], phase='collecting', collector=process_identity(child.pid),
                     descendants=descendants(os.getpid()), started_at=time.time())
        for name in ('stdout', 'stderr'):
            stream = getattr(child, name)
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        owner_dead = False
        while True:
            for key, _ in selector.select(.15):
                if key.data == 'owner':
                    if os.read(life_fd, 4096) == b'':
                        owner_dead = True
                        selector.unregister(life_fd)
                else:
                    data = os.read(key.fileobj.fileno(), 65536)
                    output.feed(key.data, data, eof=not data)
                    if not data:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
            now = time.monotonic()
            if now - last_status >= .2:
                current = state.job(job['id'])
                tree = descendants(os.getpid())
                state.update(job['id'], descendants=tree, progress=output.progress,
                             last_message_at=output.last_message_at, guard_heartbeat=time.time())
                last_status = now
                if stop_at is None:
                    if owner_dead or cancelled[0]:
                        result, reason, stop_at = 'interrupted', 'owner_lost', now
                    elif current['cancel_requested']:
                        result, reason, stop_at = 'cancelled', 'user_cancelled', now
                    elif now >= deadline:
                        result, reason, stop_at = 'failed', 'timeout', now
                    if stop_at is not None:
                        state.update(job['id'], phase='cancelling', reason=reason)
                        output.emit('stderr', f'Cancelling collection: {reason}\n')
                if stop_at is not None:
                    sig = (signal.SIGINT if now - stop_at < 5 else
                           signal.SIGTERM if now - stop_at < 10 else signal.SIGKILL)
                    fresh = [p for p in tree if (tuple(p), sig) not in signalled]
                    signal_tree(fresh, sig)
                    signalled.update((tuple(p), sig) for p in fresh)
            exitcode = child.poll()
            if exitcode is not None:
                tree = descendants(os.getpid())
                if tree:
                    cleanup_at = cleanup_at or now
                    signal_tree(tree, signal.SIGTERM if now - cleanup_at < 5 else signal.SIGKILL)
                else:
                    # Drain any remaining pipe bytes without depending on the browser.
                    if not any(k.data != 'owner' for k in selector.get_map().values()):
                        break
                # Adopted orphan descendants must be reaped, but let Popen reap the root.
                try:
                    while os.waitpid(-1, os.WNOHANG)[0]:
                        pass
                except ChildProcessError:
                    pass
        if stop_at is None:
            result = classify(work, job['profile'], exitcode)
            reason = None if result != 'failed' else 'collector_failed'
        return result, reason, exitcode
    finally:
        # On an unexpected supervisor error do not leave a live collector behind.
        if child is not None:
            while tree := descendants(os.getpid()):
                signal_tree(tree, signal.SIGKILL)
                time.sleep(.05)
            child.wait()
        selector.close()
        output.close()
        state.update(job['id'], progress=output.progress, last_message_at=output.last_message_at)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--job', required=True)
    parser.add_argument('--life-fd', type=int, required=True)
    parser.add_argument('--slot-fd', type=int, required=True)
    parser.add_argument('--archive-only', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    settings = load_settings(args.config)
    state = State(settings.data_dir)
    job = state.job(args.job)
    state.update(job['id'], guard=process_identity(os.getpid()))
    config = ConfigStore(settings, state)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), 'Cannot enable child subreaper')
        if not args.archive_only:
            result, reason, exitcode = execute(settings, state, job, args.life_fd)
            state.update(job['id'], phase='finalizing', result=result, reason=reason,
                         exit_code=exitcode, finished_at=time.time(), descendants=[])
        Archives(settings, state, config).package(job['id'])
        state.update(job['id'], phase='finished', guard=None)
    except Exception as exc:
        state.update(job['id'], phase='finished', result='failed', reason='guard_failed',
                     finished_at=job.get('finished_at') or time.time(),
                     archive_status='error', archive_error=str(exc), guard=None)
    finally:
        os.close(args.life_fd)
        os.close(args.slot_fd)


if __name__ == '__main__':
    main()
