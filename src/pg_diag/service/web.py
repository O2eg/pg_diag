"""HTTP application. Optional dependencies are loaded only by the web entry point."""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import time
from html import escape
from importlib.resources import files

import yaml

from .. import __version__
from .catalog import catalog
from .common import ServiceError, digest, seconds
from .config import METRICS, load_settings, read_yaml, validate_automation, validate_profile
from .control import DaemonControl
from .direct import collect_direct, direct_profile
from .host import Inventory, host_info
from .runner import Runtime


def public_job(job):
    return {k: v for k, v in job.items() if k not in ('owner', 'guard', 'collector', 'descendants')}


def create_app(settings):
    from aiohttp import web
    from .auth import Auth

    runtime = Runtime(settings, 'web')
    control = DaemonControl(runtime)
    inventory = Inventory(settings)
    auth = Auth(settings.web['users_file'])
    cookie = 'pg_diag_session'
    # Direct reads use the same manual slot as submit, retry and repack.
    manual = asyncio.Lock()

    async def admit(operation, *args, **kwargs):
        if manual.locked():
            raise ServiceError('slot_busy', 'The web slot is busy', 409)
        async with manual:
            return await operation(*args, **kwargs)

    @web.middleware
    async def access(request, handler):
        try:
            session = auth.session(request.cookies.get(cookie))
            request['session'] = session
            public = request.path in ('/', '/api/session', '/login') or request.path.startswith('/assets/')
            if not public and (not session or not session['user']):
                raise ServiceError('unauthorized', 'Sign in to continue', 401)
            if request.method not in ('GET', 'HEAD'):
                if not session or not hmac.compare_digest(request.headers.get('X-CSRF-Token', ''), session['csrf']):
                    raise ServiceError('csrf', 'Invalid session token; reload the page', 403)
                origin = request.headers.get('Origin')
                if origin and origin != f'{request.scheme}://{request.host}':
                    raise ServiceError('csrf', 'Cross-origin write request rejected', 403)
                if request.content_type != 'application/json':
                    raise ServiceError('invalid_request', 'Send application/json', 400)
            reader_route = request.path in ('/api/session', '/api/archives', '/api/host', '/api/instances', '/logout') or (
                request.path.startswith('/api/archives/') and request.path.endswith('/download'))
            if not public and not reader_route and session['role'] != 'writer':
                raise ServiceError('forbidden', 'Writer access required', 403)
            response = await handler(request)
        except ServiceError as exc:
            response = web.json_response(exc.payload(), status=exc.status)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as exc:
            response = web.json_response({'error': 'invalid_request', 'message': str(exc)}, status=400)
        if not response.prepared:
            response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                'X-Frame-Options': 'DENY', 'Referrer-Policy': 'same-origin',
                'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; frame-ancestors 'none'"})
        return response

    app = web.Application(middlewares=[access], client_max_size=1_100_000)
    maintenance = web.AppKey('maintenance', asyncio.Task)

    async def body(request):
        value = await request.json()
        if not isinstance(value, dict):
            raise ServiceError('invalid_request', 'Request body must be a JSON object')
        return value

    async def session_info(request):
        item = request['session']
        response = web.json_response({})
        if not item:
            token, item = auth.create()
            response.set_cookie(cookie, token, httponly=True, samesite='Strict', path='/')
        response.text = json.dumps({'authenticated': bool(item['user']), 'user': item['user'],
                                   'role': item['role'], 'csrf': item['csrf']})
        return response

    async def login(request):
        data = await body(request)
        token, item = await asyncio.to_thread(auth.login, data.get('username'), data.get('password'), request.remote)
        auth.logout(request.cookies.get(cookie))
        response = web.json_response({'authenticated': True, 'user': item['user'], 'role': item['role'], 'csrf': item['csrf']})
        response.set_cookie(cookie, token, httponly=True, samesite='Strict', path='/')
        return response

    async def logout(request):
        auth.logout(request.cookies.get(cookie))
        response = web.json_response({'ok': True})
        response.del_cookie(cookie, path='/')
        return response

    async def index(request):
        html = files('pg_diag.service').joinpath('assets/index.html').read_text()
        return web.Response(text=html.replace('{{PG_DIAG_VERSION}}', escape(__version__)), content_type='text/html')

    async def asset(request):
        name = request.match_info['name']
        allowed = {'app.js': 'application/javascript', 'service.css': 'text/css', 'report.css': 'text/css'}
        if name not in allowed:
            raise ServiceError('not_found', 'Asset not found', 404)
        package, path = ('pg_diag.render', 'styles/report.css') if name == 'report.css' else ('pg_diag.service', 'assets/' + name)
        return web.Response(text=files(package).joinpath(path).read_text(), content_type=allowed[name])

    async def get_catalog(request):
        return web.json_response({**catalog(), 'metrics': METRICS, 'log_sources': list(settings.log_sources),
                                  'direct_modes': catalog()['commands']})

    async def direct(request):
        data = await body(request)
        mode = request.match_info['mode']
        profile = direct_profile(mode, data, settings)
        if mode == 'snapshots' and profile['parameters']['duration_seconds'] >= auth.remaining_lifetime(request['session']):
            raise ServiceError('session_too_short', 'Snapshot window exceeds the remaining session. '
                               'Sign in again, shorten the window or submit an archived job.')
        target = await inventory.resolve_target(data['target'], logs=mode == 'logs') if 'target' in data else None
        stream = web.StreamResponse(headers={'Content-Type': 'application/json; charset=utf-8',
                                             'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})

        async def heartbeat():
            # JSON permits leading whitespace. Keep an idle HTTP proxy alive during sampling.
            # An active collection counts as activity, but never extends the absolute session lifetime.
            if not auth.session(request.cookies.get(cookie)):
                raise ServiceError('unauthorized', 'Session expired', 401)
            if not stream.prepared:
                await stream.prepare(request)
            await stream.write(b'\n')

        try:
            payload = await admit(collect_direct, runtime, profile, target, request.transport, heartbeat)
            if not auth.session(request.cookies.get(cookie), touch=False):
                raise ServiceError('unauthorized', 'Session expired', 401)
        except ServiceError as exc:
            if not stream.prepared:
                raise
            payload = json.dumps(exc.payload()).encode()
        if not stream.prepared:
            return web.Response(body=payload, content_type='application/json', charset='utf-8')
        await stream.write(payload)
        return stream

    async def jobs(request):
        return web.json_response({'jobs': [public_job(j) for j in runtime.state.jobs()],
                                  'events': runtime.state.events(50)})

    async def job(request):
        return web.json_response(public_job(runtime.state.job(request.match_info['id'])))

    async def submit(request):
        data = await body(request)
        if set(data) - {'profile', 'profile_id', 'target'} or ('profile' in data) == ('profile_id' in data):
            raise ServiceError('invalid_request', 'Provide profile or profile_id, and an optional target')
        cfg = runtime.config.load()
        profile = data.get('profile')
        if 'profile_id' in data:
            profile = cfg['profiles'].get(data['profile_id'])
        if profile is None:
            raise ServiceError('invalid_request', 'Profile not found')
        profile = validate_profile(profile, settings)
        key = request.headers.get('Idempotency-Key')
        if not key or len(key) > 200:
            raise ServiceError('invalid_request', 'Provide an Idempotency-Key of at most 200 characters')
        actor = request['session']['user']
        target = await inventory.resolve_target(data['target'], logs=profile['command'] == 'logs') if 'target' in data else None
        job = await admit(asyncio.to_thread, runtime.submit, profile, actor, key=f'{actor}:{key}', target=target)
        return web.json_response(public_job(job), status=202)

    async def cancel(request):
        job = runtime.state.cancel(request.match_info['id'], request['session']['user'])
        return web.json_response(public_job(job), status=202)

    async def retry(request):
        old = runtime.state.job(request.match_info['id'])
        key = request.headers.get('Idempotency-Key')
        if not key or len(key) > 200:
            raise ServiceError('invalid_request', 'Provide Idempotency-Key')
        actor = request['session']['user']
        previous = old.get('target')
        target = await inventory.resolve_target({key: previous.get(key) for key in ('instance_id', 'database', 'identity')},
                 logs=old['profile']['command'] == 'logs', previous=previous) if previous and previous.get('identity') else None
        job = await admit(asyncio.to_thread, runtime.submit, old['profile'], actor,
                          key=f'{actor}:{key}', retry_of=old['id'], target=target)
        return web.json_response(public_job(job), status=202)

    async def repack(request):
        job = await admit(asyncio.to_thread, runtime.retry_archive, request.match_info['id'])
        return web.json_response(public_job(job), status=202)

    async def events(request):
        job_id = request.match_info['id']
        runtime.state.job(job_id)
        cursor = int(request.headers.get('Last-Event-ID', request.query.get('cursor', '0')))
        if cursor < 0 or cursor > 100_000_000:
            raise ServiceError('invalid_request', 'Invalid output cursor')
        stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store',
                                            'X-Content-Type-Options': 'nosniff'})
        await stream.prepare(request)
        token = request.cookies.get(cookie)
        path = settings.data_dir / 'work' / job_id / 'events.jsonl'
        last_status = None
        try:
            while auth.session(token, touch=False):
                if path.is_file():
                    with path.open('rb') as source:
                        source.seek(cursor)
                        for _ in range(50):
                            line = source.readline(1_048_576)
                            if not line.endswith(b'\n'):
                                break
                            cursor = source.tell()
                            message = f'id: {cursor}\nevent: output\ndata: '.encode() + line + b'\n'
                            await asyncio.wait_for(stream.write(message), 15)
                current = public_job(runtime.state.job(job_id))
                status = json.dumps(current)
                if status != last_status:
                    await asyncio.wait_for(stream.write(f'event: status\ndata: {status}\n\n'.encode()), 15)
                    last_status = status
                if current['phase'] == 'finished' and (not path.exists() or cursor >= path.stat().st_size):
                    await stream.write(b'event: done\ndata: {}\n\n')
                    break
                await asyncio.sleep(.3)
        except (ConnectionError, asyncio.TimeoutError, ServiceError, FileNotFoundError):
            pass
        return stream

    async def archives(request):
        return web.json_response({'archives': await asyncio.to_thread(runtime.archives.list)})

    async def delete_archives(request):
        data = await body(request)
        if set(data) != {'ids', 'confirmation'} or data['confirmation'] != 'DELETE':
            raise ServiceError('invalid_request', "Type 'DELETE' to confirm archive deletion")
        result = await asyncio.to_thread(runtime.archives.delete, data['ids'], request['session']['user'])
        return web.json_response(result)

    async def download(request):
        job_id = request.match_info['id']
        source = await asyncio.to_thread(runtime.archives.open, job_id)
        try:
            response = web.StreamResponse(headers={'Content-Type': 'application/gzip', 'Cache-Control': 'no-store',
                'Content-Disposition': f'attachment; filename="pg-diag-{job_id}.tar.gz"',
                'Content-Length': str(os.fstat(source.fileno()).st_size), 'X-Content-Type-Options': 'nosniff'})
            await response.prepare(request)
            if request.method != 'HEAD':
                while block := await asyncio.to_thread(source.read, 262144):
                    await asyncio.wait_for(response.write(block), 30)
            return response
        finally:
            source.close()

    async def get_config(request):
        try:
            effective = runtime.config.load()
        except ServiceError:
            effective = None
        try:
            text = runtime.config.disk_text()
        except ServiceError:
            text = ''
        return web.json_response({'text': text, 'revision': digest(text), 'effective': effective,
            'applied_revision': runtime.config.revision, 'error': runtime.config.error})

    async def save_config(request):
        data = await body(request)
        text = data.get('text') if 'text' in data else yaml.safe_dump(data.get('config'), sort_keys=False)
        cfg = validate_automation(read_yaml(text), settings)
        cutoff = time.time() - seconds(cfg['archive']['retention'])
        affected = [j for j in runtime.state.jobs(limit=10000)
                    if j['archive_status'] == 'ready' and j['finished_at'] <= cutoff]
        preview = {'count': len(affected), 'bytes': sum(j['archive']['size'] for j in affected)}
        if request.path.endswith('/validate'):
            return web.json_response({'valid': True, 'config': cfg, 'rotation': preview})
        revision = await asyncio.to_thread(runtime.config.save, text, data.get('revision'), request['session']['user'])
        runtime.last_cleanup = 0
        return web.json_response({'revision': revision, 'rotation': preview})

    async def daemon_status(request):
        return web.json_response(await asyncio.to_thread(control.status))

    async def daemon_action(request):
        data = await body(request)
        if set(data) - {'revision'}:
            raise ServiceError('invalid_request', 'Only revision is accepted')
        try:
            status = await asyncio.to_thread(control.request, request.match_info['action'],
                                            request['session']['user'], data.get('revision'))
        except OSError as exc:
            raise ServiceError('daemon_unavailable', f'Cannot control the daemon: {exc}', 503) from exc
        return web.json_response(status, status=202)

    async def get_host(request):
        return web.json_response(await asyncio.to_thread(host_info))

    async def get_instances(request):
        return web.json_response(await inventory.get())

    async def startup(app):
        await asyncio.to_thread(runtime.start)

        async def maintain():
            while True:
                await asyncio.to_thread(runtime.tick)
                await asyncio.to_thread(control.status)
                await asyncio.sleep(1)
        app[maintenance] = asyncio.create_task(maintain())

    async def cleanup(app):
        app[maintenance].cancel()
        try:
            await app[maintenance]
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(runtime.stop)

    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
    app.add_routes([
        web.get('/', index), web.get('/assets/{name}', asset), web.get('/api/session', session_info),
        web.post('/login', login), web.post('/logout', logout), web.get('/api/catalog', get_catalog),
        web.post('/api/{mode:one-shot|snapshots|logs}', direct),
        web.get('/api/jobs', jobs), web.post('/api/jobs', submit), web.get('/api/jobs/{id}', job),
        web.post('/api/jobs/{id}/cancel', cancel), web.post('/api/jobs/{id}/retry', retry),
        web.post('/api/jobs/{id}/archive/retry', repack), web.get('/api/jobs/{id}/events', events),
        web.get('/api/archives', archives), web.get('/api/archives/{id}/download', download),
        web.post('/api/archives/delete', delete_archives),
        web.get('/api/config', get_config), web.put('/api/config', save_config),
        web.post('/api/config/validate', save_config), web.get('/api/daemon/status', daemon_status),
        web.post('/api/daemon/{action:start|stop|apply}', daemon_action),
        web.get('/api/host', get_host), web.get('/api/instances', get_instances),
    ])
    return app


def main():
    parser = argparse.ArgumentParser(prog='pg-diag-web')
    parser.add_argument('--config', required=True, help='Local service.yaml path')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        from aiohttp import web
        settings = load_settings(args.config)
        web.run_app(create_app(settings), host=settings.web['listen'], port=settings.web['port'],
                    access_log=None, shutdown_timeout=5)
    except ImportError:
        parser.exit(1, 'Install the web extra: pip install "pg-diag[web]"\n')
    except (ServiceError, OSError) as exc:
        parser.exit(1, f'ERROR: {exc}\n')


if __name__ == '__main__':
    main()
