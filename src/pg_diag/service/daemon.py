"""Standalone threshold daemon: pg-diag-daemon --config service.yaml."""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import time

from .common import ServiceError, seconds
from .config import load_settings
from .metrics import Metrics
from .rules import RuleEngine
from .runner import Runtime


async def serve(settings):
    runtime = Runtime(settings, 'daemon')
    runtime.start()
    stop, wake = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    metrics, engine = Metrics(settings), RuleEngine(runtime.state)
    async def watch_commands():
        seen = None
        while not stop.is_set():
            command = runtime.state.get_meta('daemon_command', {})
            if command.get('target') == runtime.identity and command.get('id') != seen:
                seen = command['id']
                if command['action'] == 'stop':
                    runtime.state.set_meta('daemon_command_result', {'id': seen, 'state': 'stopping', 'time': time.time()})
                    stop.set()
                wake.set()
            await asyncio.sleep(.25)
    watcher = asyncio.create_task(watch_commands())
    stop_wait = asyncio.create_task(stop.wait())
    try:
        while not stop.is_set():
            wake.clear()
            started = time.monotonic()
            interval = 5
            try:
                await asyncio.to_thread(runtime.tick)
                cfg = runtime.config.load()
                revision = runtime.config.revision
                interval = seconds(cfg['sampling']['interval'])
                wanted, _ = engine.requirements(cfg)
                sample = asyncio.create_task(metrics.sample(wanted, seconds(cfg['sampling']['timeout']),
                                                           seconds(cfg['sampling']['max_gap'])))
                await asyncio.wait((sample, stop_wait), return_when=asyncio.FIRST_COMPLETED)
                if stop.is_set():
                    sample.cancel()
                    await asyncio.gather(sample, return_exceptions=True)
                    break
                values = await sample
                # Do not evaluate an old snapshot if the file changed during measurement.
                runtime.config.load()
                if runtime.config.revision != revision:
                    continue
                statuses = engine.step(cfg, values, runtime.submit, revision=revision,
                                       source_status=metrics.status)
                runtime.state.set_meta('daemon_status', {'time': time.time(), 'metrics': values,
                    'rules': statuses, 'sources': metrics.status, 'revision': revision,
                    'identity': runtime.identity})
                previous = runtime.state.get_meta('daemon_applied', {})
                if previous.get('revision') != revision or previous.get('identity') != runtime.identity:
                    runtime.state.set_meta('daemon_applied', {'identity': runtime.identity,
                        'revision': revision, 'time': time.time()})
                command = runtime.state.get_meta('daemon_command', {})
                result = runtime.state.get_meta('daemon_command_result', {})
                if (command.get('target') == runtime.identity and command.get('action') == 'apply'
                        and command['id'] != result.get('id')):
                    error = runtime.config.error or (None if revision == command['revision'] else 'Rules changed before application; apply the current revision')
                    runtime.state.set_meta('daemon_command_result', {'id': command['id'],
                        'state': 'error' if error else 'applied', 'error': error,
                        'revision': revision, 'time': time.time()})
            except (ServiceError, OSError) as exc:
                runtime.state.set_meta('daemon_status', {'time': time.time(), 'error': str(exc), 'identity': runtime.identity})
            try:
                wake_wait = asyncio.create_task(wake.wait())
                await asyncio.wait((wake_wait, stop_wait), timeout=max(.05, interval - (time.monotonic() - started)),
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                wake_wait.cancel()
                await asyncio.gather(wake_wait, return_exceptions=True)
    finally:
        watcher.cancel()
        stop_wait.cancel()
        await asyncio.gather(watcher, stop_wait, return_exceptions=True)
        await metrics.close()
        await asyncio.to_thread(runtime.stop)
        command = runtime.state.get_meta('daemon_command', {})
        if command.get('target') == runtime.identity and command.get('action') == 'stop':
            runtime.state.set_meta('daemon_command_result', {'id': command['id'], 'state': 'stopped', 'time': time.time()})


def main():
    parser = argparse.ArgumentParser(prog='pg-diag-daemon')
    parser.add_argument('--config', required=True, help='Local service.yaml path')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        asyncio.run(serve(load_settings(args.config)))
    except (ServiceError, OSError) as exc:
        parser.exit(1, f'ERROR: {exc}\n')


if __name__ == '__main__':
    main()
