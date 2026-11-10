"""One strict YAML contract for the form editor, CLI owners and daemon."""
from __future__ import annotations

import copy
import ipaddress
import math
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import yaml

from pg_diag import runtime_config
from .catalog import validate_selection
from .common import FileLock, ServiceError, atomic_write, digest, seconds

SCHEMA = 'pg_diag_service/v1'
ARCHIVE_LIMIT = 1_000_000_000
METRICS = {
    'host.cpu_busy_pct': '%', 'host.memory_available_pct': '%',
    'pg.active_sessions': 'count', 'pg.waiting_sessions': 'count',
    'pg.lock_waiting_sessions': 'count', 'pg.lock_wait_max_seconds': 'seconds',
}
MAX_CONFIG_BYTES = 1_048_576


class UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    result = {}
    for k, v in node.value:
        key = loader.construct_object(k, deep=deep)
        if not isinstance(key, str) or key in result:
            raise ServiceError('invalid_config', 'YAML keys must be unique strings')
        result[key] = loader.construct_object(v, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def read_yaml(text: str):
    if not isinstance(text, str) or len(text.encode()) > MAX_CONFIG_BYTES:
        raise ServiceError('invalid_config', 'Configuration exceeds 1 MiB')
    try:
        # Aliases make limits and editor semantics ambiguous; do not construct them.
        if any(isinstance(t, yaml.tokens.AliasToken) for t in yaml.scan(text)):
            raise ServiceError('invalid_config', 'YAML aliases are not supported')
        result = yaml.load(text, Loader=UniqueLoader)
        if not isinstance(result, dict):
            raise ServiceError('invalid_config', 'Configuration must be a mapping')
        return result
    except (yaml.YAMLError, RecursionError) as exc:
        raise ServiceError('invalid_config', f'Invalid YAML: {exc}') from exc


def fields(value, allowed, required=(), name='configuration'):
    if not isinstance(value, dict):
        raise ServiceError('invalid_config', f'{name} must be a mapping')
    unknown, missing = set(value) - set(allowed), set(required) - set(value)
    if unknown or missing:
        raise ServiceError('invalid_config', f'{name}: unknown {sorted(unknown)}, missing {sorted(missing)}')


def number(value, low, high, name, *, integer=False):
    if (isinstance(value, bool) or not isinstance(value, (float, int))
            or not math.isfinite(value) or not low <= value <= high
            or (integer and not isinstance(value, int))):
        raise ServiceError('invalid_config', f'{name} must be between {low} and {high}')
    return value


@dataclass(frozen=True)
class Settings:
    path: Path
    data_dir: Path
    automation_file: Path
    executable: str
    web: dict
    database: dict
    log_sources: dict


def load_settings(path) -> Settings:
    path = Path(path).resolve()
    try:
        cfg = read_yaml(path.read_text())
    except (OSError, UnicodeError) as exc:
        raise ServiceError('invalid_config', f'Cannot read {path}: {exc}') from exc
    fields(cfg, {'schema_version', 'data_dir', 'automation_file', 'pg_diag', 'web',
                 'database', 'log_sources'}, {'schema_version', 'data_dir', 'automation_file', 'pg_diag'})
    if cfg['schema_version'] != SCHEMA:
        raise ServiceError('invalid_config', 'Unsupported schema_version')

    def resolve(value):
        if not isinstance(value, str) or not value:
            raise ServiceError('invalid_config', 'Expected a nonempty path')
        p = Path(value).expanduser()
        return (path.parent / p).resolve()

    fields(cfg['pg_diag'], {'executable'}, {'executable'}, 'pg_diag')
    executable = cfg['pg_diag']['executable']
    if not isinstance(executable, str) or not executable:
        raise ServiceError('invalid_config', 'Executable must be a path or command name')
    executable = str(resolve(executable)) if '/' in executable else (
        shutil.which(executable) or str(Path(sys.executable).with_name(executable)))
    if not executable or not Path(executable).is_file():
        raise ServiceError('invalid_config', 'pg-diag executable not found')
    fields(cfg.get('web', {}), {'listen', 'port', 'users_file'}, name='web')
    web = dict(cfg.get('web', {}))
    fields(web, {'listen', 'port', 'users_file'}, name='web')
    web.setdefault('listen', '127.0.0.1')
    web.setdefault('port', 8080)
    number(web['port'], 1, 65535, 'web.port', integer=True)
    if not isinstance(web['listen'], str):
        raise ServiceError('invalid_config', 'web.listen must be a string')
    web['users_file'] = str(resolve(web.get('users_file', 'users.yaml')))
    fields(cfg.get('database', {}), {'host', 'port', 'database', 'user', 'passfile'}, name='database')
    db = dict(cfg.get('database', {}))
    fields(db, {'host', 'port', 'database', 'user', 'passfile'}, name='database')
    db.setdefault('host', '127.0.0.1')
    host = db['host']
    try:
        local = isinstance(host, str) and (host.startswith('/') or ipaddress.ip_address(host).is_loopback)
    except ValueError:
        local = host == 'localhost'
    if not local:
        raise ServiceError('invalid_config', 'Only a local Unix socket or loopback database is supported')
    for key in ('database', 'user'):
        if key in db and (not isinstance(db[key], str) or not db[key] or '\0' in db[key]):
            raise ServiceError('invalid_config', f'database.{key} must be a nonempty string')
    if 'port' in db:
        number(db['port'], 1, 65535, 'database.port', integer=True)
    if 'passfile' in db:
        db['passfile'] = str(resolve(db['passfile']))
    sources = cfg.get('log_sources', {})
    if not isinstance(sources, dict):
        raise ServiceError('invalid_config', 'log_sources must be a mapping')
    sources = copy.deepcopy(sources)
    for source in sources.values():
        fields(source, {'directory', 'timezone'}, {'directory'}, 'log source')
        source['directory'] = str(resolve(source['directory']))
        if 'timezone' in source:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(source['timezone'])
            except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
                raise ServiceError('invalid_config', 'Invalid log timezone') from exc
    return Settings(path, resolve(cfg['data_dir']), resolve(cfg['automation_file']),
                    executable, web, db, sources)


def validate_profile(profile, settings):
    fields(profile, {'label', 'command', 'timeout', 'selection', 'parameters', 'log_source'},
           {'command', 'timeout', 'selection', 'parameters'}, 'profile')
    command = profile['command']
    if command not in ('one-shot', 'snapshots', 'logs'):
        raise ServiceError('invalid_config', 'Unknown report command')
    if 'label' in profile and (not isinstance(profile['label'], str) or len(profile['label']) > 160):
        raise ServiceError('invalid_config', 'Profile label must be at most 160 characters')
    timeout = seconds(profile['timeout'], maximum=172800)
    validate_selection(profile['selection'], command)
    params = profile['parameters']
    allowed = {'output_format', 'strip_meta', 'log_depth_time_min'}
    if command != 'logs':
        allowed.add('disable_ddl')
    if command == 'snapshots':
        allowed.update({'duration_seconds', 'interval_seconds'})
    fields(params, allowed, {'output_format'}, 'parameters')
    formats = params['output_format']
    if (not isinstance(formats, list) or not formats or
            any(f not in ('html', 'json') for f in formats) or len(set(formats)) != len(formats)):
        raise ServiceError('invalid_config', 'output_format must contain html and/or json')
    for key in ('strip_meta', 'disable_ddl'):
        if key in params and not isinstance(params[key], bool):
            raise ServiceError('invalid_config', f'{key} must be a boolean')
    if 'log_depth_time_min' in params:
        number(params['log_depth_time_min'], 1 if command == 'logs' else 0, 10080,
               'log_depth_time_min', integer=True)
    if command == 'snapshots':
        duration = number(params.get('duration_seconds', 300), 30, 86400, 'duration_seconds')
        interval = number(params.get('interval_seconds', 5), 5, 600, 'interval_seconds')
        error = runtime_config.validate_snapshots_window(duration, interval)
        if error or timeout <= duration:
            raise ServiceError('invalid_config', error or 'Execution timeout must exceed the snapshot window')
    if command == 'logs':
        if not isinstance(profile.get('log_source'), str) or profile['log_source'] not in {'instance', *settings.log_sources}:
            raise ServiceError('invalid_config', 'logs requires a configured log_source')
    elif 'log_source' in profile:
        raise ServiceError('invalid_config', 'log_source is only supported in logs mode')
    result = copy.deepcopy(profile)
    result['parameters'].setdefault('log_depth_time_min', 10)
    if command == 'snapshots':
        result['parameters'].setdefault('duration_seconds', 300)
        result['parameters'].setdefault('interval_seconds', 5)
    return result


def validate_expression(expr, depth=0):
    if not isinstance(expr, dict) or depth > 6:
        raise ServiceError('invalid_config', 'Invalid or too deeply nested condition')
    if 'all' in expr or 'any' in expr:
        if len(expr) != 1:
            raise ServiceError('invalid_config', 'A group must contain only all or any')
        children = next(iter(expr.values()))
        if not isinstance(children, list) or not 1 <= len(children) <= 20:
            raise ServiceError('invalid_config', 'A group requires 1–20 conditions')
        for child in children:
            validate_expression(child, depth + 1)
        return
    fields(expr, {'metric', 'aggregate', 'window', 'operator', 'value'},
           {'metric', 'aggregate', 'operator', 'value'}, 'condition')
    if (not isinstance(expr['metric'], str) or expr['metric'] not in METRICS
            or expr['operator'] not in ('gt', 'gte', 'lt', 'lte', 'eq', 'ne')):
        raise ServiceError('invalid_config', 'Unknown metric or comparison')
    aggregate = expr['aggregate']
    if aggregate not in ('last', 'mean', 'min', 'max'):
        raise ServiceError('invalid_config', 'Unknown aggregation')
    if aggregate == 'last' and 'window' in expr:
        raise ServiceError('invalid_config', 'last does not take a window')
    if aggregate != 'last':
        seconds(expr.get('window'), maximum=86400)
    number(expr['value'], 0, 1e12, 'condition value')


def validate_automation(cfg, settings):
    fields(cfg, {'schema_version', 'default_profile', 'sampling', 'archive', 'profiles', 'rules'},
           {'schema_version', 'default_profile', 'sampling', 'archive', 'profiles', 'rules'})
    if cfg['schema_version'] != SCHEMA:
        raise ServiceError('invalid_config', 'Unsupported schema_version')
    fields(cfg['sampling'], {'interval', 'timeout', 'max_gap'}, {'interval', 'timeout', 'max_gap'}, 'sampling')
    interval = seconds(cfg['sampling']['interval'], maximum=600)
    timeout = seconds(cfg['sampling']['timeout'], maximum=60)
    gap = seconds(cfg['sampling']['max_gap'], maximum=3600)
    if interval < 1 or timeout > interval or gap < interval:
        raise ServiceError('invalid_config', 'sampling needs interval >= 1s, timeout <= interval <= max_gap')
    fields(cfg['archive'], {'retention', 'max_total_bytes', 'cleanup_interval'},
           {'retention', 'max_total_bytes', 'cleanup_interval'}, 'archive')
    seconds(cfg['archive']['retention'])
    seconds(cfg['archive']['cleanup_interval'], maximum=86400)
    if cfg['archive']['max_total_bytes'] != ARCHIVE_LIMIT:
        raise ServiceError('invalid_config', 'Archive quota is fixed at 1000000000 bytes')
    profiles = cfg['profiles']
    if not isinstance(profiles, dict) or not 1 <= len(profiles) <= 100:
        raise ServiceError('invalid_config', 'Provide 1–100 profiles')
    for name, profile in profiles.items():
        if not isinstance(name, str) or not name or len(name) > 80:
            raise ServiceError('invalid_config', 'Invalid profile ID')
        validate_profile(profile, settings)
    if not isinstance(cfg['default_profile'], str) or cfg['default_profile'] not in profiles:
        raise ServiceError('invalid_config', 'default_profile does not exist')
    if not isinstance(cfg['rules'], list) or len(cfg['rules']) > 100:
        raise ServiceError('invalid_config', 'rules must be a list of at most 100 rules')
    ids = set()
    for rule in cfg['rules']:
        fields(rule, {'id', 'enabled', 'condition', 'for', 'recovery', 'cooldown', 'profile'},
               {'id', 'enabled', 'condition', 'for', 'recovery', 'cooldown'}, 'rule')
        if not isinstance(rule['id'], str) or not rule['id'] or len(rule['id']) > 80 or rule['id'] in ids:
            raise ServiceError('invalid_config', 'Rule IDs must be unique, nonempty and <= 80 characters')
        ids.add(rule['id'])
        if not isinstance(rule['enabled'], bool):
            raise ServiceError('invalid_config', 'enabled must be a boolean')
        validate_expression(rule['condition'])
        fields(rule['recovery'], {'condition', 'for'}, {'condition', 'for'}, 'recovery')
        validate_expression(rule['recovery']['condition'])
        seconds(rule['for'], allow_zero=True)
        seconds(rule['recovery']['for'], allow_zero=True)
        seconds(rule['cooldown'], allow_zero=True)
        profile_id = rule.get('profile', cfg['default_profile'])
        if not isinstance(profile_id, str) or profile_id not in profiles:
            raise ServiceError('invalid_config', 'Rule references an unknown profile')
    return cfg


class ConfigStore:
    def __init__(self, settings, state):
        self.settings, self.state = settings, state
        self.error = None
        self.revision = None
        self.validated_revision = None
        self.lock = threading.RLock()

    def disk_text(self):
        try:
            return self.settings.automation_file.read_text()
        except (OSError, UnicodeError) as exc:
            raise ServiceError('invalid_config', f'Cannot read automation.yaml: {exc}') from exc

    def load(self):
        with self.lock, FileLock(self.settings.data_dir / 'locks/config'):
            try:
                text = self.disk_text()
                rev = digest(text)
                previous = self.state.get_meta('config')
                if previous and previous['revision'] == rev and self.validated_revision == rev:
                    self.error, self.revision = None, rev
                    return copy.deepcopy(previous['config'])
                cfg = validate_automation(read_yaml(text), self.settings)
                self.validated_revision = rev
                if not previous or previous['revision'] != rev:
                    self.state.set_meta('config', {'revision': rev, 'config': cfg, 'text': text})
                    atomic_write(self.settings.data_dir / 'config-history' / f'{rev}.yaml', text)
                self.error = None
                self.revision = rev
                return copy.deepcopy(cfg)
            except ServiceError as exc:
                self.error = str(exc)
                previous = self.state.get_meta('config')
                if previous:
                    self.revision = previous['revision']
                    return copy.deepcopy(previous['config'])
                raise

    def save(self, text, expected, actor):
        cfg = validate_automation(read_yaml(text), self.settings)
        with FileLock(self.settings.data_dir / 'locks/maintenance'), self.lock, FileLock(self.settings.data_dir / 'locks/config'):
            try:
                current = self.settings.automation_file.read_text()
            except FileNotFoundError:
                current = ''
            if expected != digest(current):
                raise ServiceError('revision_conflict', 'Configuration changed; reload before saving', 409)
            atomic_write(self.settings.automation_file, text)
            rev = digest(text)
            self.state.set_meta('config', {'revision': rev, 'config': cfg, 'text': text})
            atomic_write(self.settings.data_dir / 'config-history' / f'{rev}.yaml', text)
            self.state.event('config_saved', {'actor': actor, 'revision': rev})
            self.revision, self.validated_revision, self.error = rev, rev, None
            return rev
