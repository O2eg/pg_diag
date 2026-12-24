"""Authenticated local reports returned over a pipe, with no report directory or job."""
from __future__ import annotations

import asyncio
import json
import signal
import sys

from .common import ServiceError, seconds
from .config import number, validate_profile

MAX_JSON = 192 * 1024 * 1024


def direct_profile(mode, data, settings):
    """Reuse the normal selection, window, log source and parameter validation."""
    params = dict(data)
    params.pop('target', None)
    if ('selection' in params) == ('item_id' in params) or 'output_format' in params:
        raise ServiceError('invalid_request', 'Provide either item_id or selection. Direct reports are always JSON.')
    selection = params.pop('selection') if 'selection' in params else {'item_ids': [params.pop('item_id')]}
    timeout = 20
    if mode == 'snapshots':
        timeout = number(params.get('duration_seconds', 300), 30, 86400, 'duration_seconds') + 60
    elif mode == 'logs':
        timeout = 310
    profile = dict(command=mode, selection=selection, timeout=params.pop('timeout', f'{timeout}s'), parameters=params)
    if mode == 'logs':
        if 'target' in data and 'log_source' in params:
            raise ServiceError('invalid_request', 'Choose either target or a configured log_source')
        source = params.pop('log_source', None)
        if 'target' not in data and (not source or source == 'instance'):
            raise ServiceError('invalid_request', 'Choose a configured log_source or instance target')
        profile['log_source'] = 'instance' if 'target' in data else source
    else:
        params.setdefault('disable_ddl', True)
        params.setdefault('log_depth_time_min', 0)
    params['output_format'] = ['json']
    return validate_profile(profile, settings)


def arguments(settings, profile, target):
    selection = profile['selection']
    args = dict(profile['parameters'])
    del args['output_format']
    args.update(item_id=selection.get('item_ids'), tags=selection.get('tags'), item_type=selection.get('item_types'))
    if profile['command'] == 'logs':
        if target:
            args.update(log_directory=target['log_directory'], log_timezone=target.get('log_timezone'))
        else:
            source = settings.log_sources[profile['log_source']]
            args.update(log_directory=source['directory'], log_timezone=source.get('timezone'))
        args['depth_minutes'] = args.pop('log_depth_time_min')
    else:
        database = dict(settings.database)
        if target:
            database.update({k: target[k] for k in ('host', 'port', 'database')})
        args.update(dsn=None, connection_kwargs=database)
    return args


async def collect_direct(runtime, profile, target, transport, heartbeat):
    if runtime.stopping:
        raise ServiceError('stopping', 'Owner is stopping', 503)
    if any(job['slot'] == runtime.slot for job in runtime.state.jobs(active=True)):
        raise ServiceError('slot_busy', 'The web slot is busy', 409)
    payload = json.dumps([profile['command'], arguments(runtime.settings, profile, target)]).encode()
    # The worker isolates synchronous probes. Only the server builds its argument list.
    child = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-m', 'pg_diag.service.direct',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    task = asyncio.create_task(child.communicate(payload))
    now = asyncio.get_running_loop().time
    deadline = now() + seconds(profile['timeout'])
    next_beat = now() + 15
    try:
        while not task.done():
            remaining = deadline - now()
            if remaining <= 0:
                raise ServiceError('timeout', 'Direct collection timed out', 504)
            if runtime.stopping or not transport or transport.is_closing():
                raise ServiceError('disconnected', 'Client disconnected', 499)
            if now() >= next_beat:
                await heartbeat()
                next_beat = now() + 15
            await asyncio.wait([task], timeout=min(remaining, 0.5))
        data, _ = task.result()
    finally:
        if child.returncode is None:
            from .guard import descendants, signal_tree

            tree = descendants(child.pid)
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
            signal_tree(tree, signal.SIGKILL)
        await asyncio.gather(task, return_exceptions=True)
        await child.wait()
    if child.returncode == 3:
        raise ServiceError('too_large', 'JSON exceeds 192 MiB. Narrow the selection.', 413)
    if child.returncode or not data:
        raise ServiceError('collection_failed', 'Direct collection failed', 502)
    return data


async def measure():
    from ..logs import collect_logs
    from ..one_shot import collect_one_shot
    from ..snapshots import collect_snapshots
    from .catalog import content

    mode, args = json.load(sys.stdin)
    collect = {'one-shot': collect_one_shot, 'snapshots': collect_snapshots, 'logs': collect_logs}[mode]
    report = await collect(content(), out_dir=None, collection_mode='local', **args)
    data = json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    if len(data) > MAX_JSON:
        return 3
    sys.stdout.buffer.write(data)
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(measure()))
