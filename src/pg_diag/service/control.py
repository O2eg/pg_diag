"""Durable commands addressed to one daemon identity, independent of the web process."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid

from .common import FileLock, ServiceError, digest, is_alive, process_identity
from .config import read_yaml, validate_automation


class DaemonControl:
    def __init__(self, runtime):
        self.runtime = runtime
        self.state = runtime.state
        self.settings = runtime.settings
        self.children = []

    def status(self):
        self.children = [child for child in self.children if child.poll() is None]
        owner = self.state.get_meta('owner:daemon', {})
        launch = self.state.get_meta('daemon_launch', {})
        command = self.state.get_meta('daemon_command', {})
        result = self.state.get_meta('daemon_command_result', {})
        applied = self.state.get_meta('daemon_applied', {})
        running = is_alive(owner.get('identity'))
        identity = owner.get('identity') if running else launch.get('identity')
        starting = not running and is_alive(identity)
        phase = 'running' if running else 'starting' if starting else 'stopped'
        pending = (command.get('target') == identity and command.get('id')
                   and (result.get('id') != command['id'] or result.get('state') == 'stopping'))
        if (running or starting) and (running and owner.get('stopping') or pending and command['action'] == 'stop'):
            phase = 'stopping'
        error = None
        if launch and not running and not starting and not launch.get('observed'):
            error = 'Daemon exited before startup completed; see daemon.log in data_dir.'
        if running and launch.get('identity') == identity and not launch.get('observed'):
            self.state.set_meta('daemon_launch', {**launch, 'observed': True})
        try:
            revision = digest(self.runtime.config.disk_text())
        except ServiceError as exc:
            revision, error = None, str(exc)
        current_applied = applied if not running or applied.get('identity') == identity else {}
        status = self.state.get_meta('daemon_status', {})
        if running and status.get('identity') != identity:
            status = {}
        return {'running': bool(running), 'phase': phase, 'owner': owner, 'status': status,
                'disk_revision': revision, 'applied': current_applied,
                'pending': command if pending and (running or starting) else None,
                'command_result': result, 'error': error,
                'config_error': self.runtime.config.error,
                'in_sync': bool(running and current_applied.get('revision') == revision)}

    def request(self, action, actor, revision=None):
        if action not in ('start', 'stop', 'apply'):
            raise ServiceError('invalid_request', 'Unknown daemon action')
        with FileLock(self.settings.data_dir / 'locks/daemon-control'):
            status = self.status()
            if action in ('start', 'apply'):
                text = self.runtime.config.disk_text()
                if revision != digest(text):
                    raise ServiceError('revision_conflict', 'Rules changed; refresh before applying', 409)
                validate_automation(read_yaml(text), self.settings)
            if action == 'start':
                if status['phase'] == 'stopping':
                    raise ServiceError('daemon_stopping', 'Wait for the daemon to stop', 409)
                if status['phase'] in ('running', 'starting'):
                    return status
                log = self.settings.data_dir / 'daemon.log'
                fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as output:
                    child = subprocess.Popen([sys.executable, '-m', 'pg_diag.service.daemon',
                        '--config', str(self.settings.path)], stdin=subprocess.DEVNULL,
                        stdout=output, stderr=output, start_new_session=True)
                self.children.append(child)
                self.state.set_meta('daemon_launch', {'identity': process_identity(child.pid),
                    'requested_at': time.time(), 'actor': actor, 'observed': False})
            else:
                if status['phase'] == 'stopped':
                    if action == 'stop':
                        return status
                    raise ServiceError('daemon_stopped', 'Start the daemon before applying rules', 409)
                if status['phase'] == 'stopping' and action == 'apply':
                    raise ServiceError('daemon_stopping', 'Wait for the daemon to stop', 409)
                if status['pending'] and status['pending']['action'] == action:
                    if action == 'stop' or status['pending'].get('revision') == revision:
                        return status
                    raise ServiceError('daemon_busy', 'A rule application is already pending', 409)
                identity = status['owner'].get('identity') if status['running'] else self.state.get_meta('daemon_launch')['identity']
                self.state.set_meta('daemon_command', {'id': uuid.uuid4().hex, 'target': identity,
                    'action': action, 'revision': revision, 'actor': actor, 'requested_at': time.time()})
            self.state.event('daemon_' + action + '_requested', {'actor': actor, 'revision': revision})
            return self.status()
