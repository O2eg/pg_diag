"""Read-only inventory of PostgreSQL servers visible in the local process namespace."""
from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import os
import socket
import struct
import time
from pathlib import Path

import asyncpg

from .common import ServiceError, digest


def host_info():
    addresses = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                raw = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack('256s', name.encode()[:15]))
                addresses.add(socket.inet_ntoa(raw[20:24]))
            except OSError:
                pass
    try:
        for line in Path('/proc/net/if_inet6').read_text().splitlines():
            addresses.add(str(ipaddress.IPv6Address(int(line.split()[0], 16))))
    except (OSError, ValueError, IndexError):
        pass
    primary = sorted(a for a in addresses if not ipaddress.ip_address(a).is_loopback
                     and not ipaddress.ip_address(a).is_link_local)
    return {'hostname': socket.gethostname(), 'addresses': primary or sorted(addresses)}


def _option(args, short, long):
    for i, arg in enumerate(args):
        if arg in (short, long) and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(long + '='):
            return arg.split('=', 1)[1]
        if arg.startswith(short) and len(arg) > len(short):
            return arg[len(short):]
    return None


def discover(proc=Path('/proc')):
    instances, warnings = [], set()
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.joinpath('comm').read_text().strip() not in ('postgres', 'postmaster'):
                continue
            args = process.joinpath('cmdline').read_bytes().decode(errors='replace').rstrip('\0').split('\0')
            # Backend process titles start with "postgres: ..."; only inspect postmasters.
            if not args or Path(args[0]).name not in ('postgres', 'postmaster'):
                continue
            pid = int(process.name)
            record = {'pid': pid, 'port': None, 'data_directory': None, 'version': None}
            directories = []
            directory = _option(args, '-D', '--pgdata')
            if directory:
                directories.append(Path(directory))
            try:
                directories.append(process.joinpath('cwd').resolve(strict=True))
            except OSError:
                pass
            for directory in directories:
                try:
                    lines = directory.joinpath('postmaster.pid').read_text().splitlines()
                    if int(lines[0]) != pid:
                        continue
                    record.update(data_directory=lines[1], port=int(lines[3]),
                                  socket_directory=lines[4], listen_addresses=lines[5])
                    try:
                        record['version'] = directory.joinpath('PG_VERSION').read_text().strip() + ' (data directory)'
                    except OSError:
                        pass
                    break
                except (OSError, ValueError, IndexError):
                    continue
            if record['port'] is None:
                port = _option(args, '-p', '--port')
                record['port'] = int(port) if port and port.isdigit() else None
                record['discovery_error'] = 'Cannot read postmaster.pid; port or data directory may be unavailable'
            instances.append(record)
        except PermissionError:
            warnings.add('Some PostgreSQL processes are not readable by the service OS user.')
        except (OSError, ValueError):
            continue  # A process may exit during enumeration.
    return instances, sorted(warnings)


def backend_parent(pid):
    try:
        text = Path(f'/proc/{pid}/stat').read_text()
        return int(text[text.rindex(')') + 2:].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def instance_host(item):
    directory = item.get('socket_directory')
    if directory and directory.startswith('/'):
        return directory
    address = item.get('listen_addresses', '').split(',')[0]
    if address == '::':
        return '::1'
    try:
        parsed = ipaddress.ip_address(address)
        return '127.0.0.1' if parsed.is_unspecified else str(parsed)
    except ValueError:
        return '127.0.0.1'


class Inventory:
    def __init__(self, settings):
        self.settings = settings
        self.cached = None
        self.updated = 0
        self.lock = asyncio.Lock()

    async def get(self, *, fresh=False):
        async with self.lock:
            if fresh or self.cached is None or time.monotonic() - self.updated >= 15:
                self.cached = await self.collect()
                self.updated = time.monotonic()
            return self.cached

    async def inspect(self, candidate, db):
        result = {**candidate, 'host': db['host'], 'port': candidate.get('port') or db.get('port', 5432),
                  'name': candidate.get('name') or 'PostgreSQL', 'slots': [], 'slots_error': None,
                  'databases': [], 'databases_error': None, 'log_directory': None, 'logs_error': None}
        connection = None
        async def query():
            nonlocal connection
            connection = await asyncpg.connect(**db, timeout=2, server_settings={
                'application_name': 'pg_diag_inventory', 'default_transaction_read_only': 'on',
                'statement_timeout': '1500'})
            row = await connection.fetchrow("""SELECT current_setting('server_version') AS version,
                current_setting('cluster_name', true) AS cluster_name,
                current_setting('port')::int AS port, pg_is_in_recovery() AS in_recovery,
                pg_backend_pid() AS backend_pid, inet_server_addr()::text AS address,
                current_database() AS database, current_user AS database_user""")
            result.update(version=row['version'], port=row['port'], role='standby' if row['in_recovery'] else 'primary',
                          name=row['cluster_name'] or result['name'], status='connected', address=row['address'],
                          database=row['database'], database_user=row['database_user'])
            result['pid'] = backend_parent(row['backend_pid']) or result.get('pid')
            try:
                result['data_directory'] = await connection.fetchval("SELECT current_setting('data_directory')")
            except asyncpg.InsufficientPrivilegeError:
                pass
            try:
                log_settings = dict(await connection.fetch("""SELECT name, setting FROM pg_settings
                    WHERE name IN ('log_directory', 'log_timezone', 'log_destination', 'logging_collector')"""))
                directory = log_settings.get('log_directory')
                if directory:
                    path = Path(directory)
                    if not path.is_absolute() and result.get('data_directory'):
                        path = Path(result['data_directory']) / path
                    if path.is_absolute():
                        result['log_directory'] = str(path.resolve())
                result.update(log_timezone=log_settings.get('log_timezone'),
                              log_destination=log_settings.get('log_destination'),
                              logging_collector=log_settings.get('logging_collector') == 'on')
                if not result['log_directory']:
                    result['logs_error'] = 'Log directory is not visible to the configured database user'
                elif not Path(result['log_directory']).is_dir() or not os.access(result['log_directory'], os.R_OK | os.X_OK):
                    result['logs_error'] = 'Log directory is not readable by the service OS user'
                elif not result['logging_collector'] or 'csvlog' not in [v.strip() for v in (result['log_destination'] or '').split(',')]:
                    result['logs_error'] = 'This instance is not configured to collect CSV logs'
            except (asyncpg.PostgresError, OSError, ValueError) as exc:
                result['logs_error'] = str(exc)
            try:
                result['databases'] = [dict(database) for database in await connection.fetch("""
                    SELECT d.oid, d.datname AS name, d.datistemplate AS is_template,
                        d.datallowconn AS allow_connections,
                        has_database_privilege(d.oid, 'CONNECT') AS can_connect,
                        count(a.pid) FILTER (WHERE a.backend_type = 'client backend') AS total,
                        count(a.pid) FILTER (WHERE a.backend_type = 'client backend' AND a.state = 'active') AS active,
                        count(a.pid) FILTER (WHERE a.backend_type = 'client backend' AND a.state = 'idle') AS idle,
                        count(a.pid) FILTER (WHERE a.backend_type = 'client backend' AND a.state IN
                            ('idle in transaction', 'idle in transaction (aborted)')) AS idle_in_transaction,
                        count(a.pid) FILTER (WHERE a.backend_type = 'client backend' AND
                            a.state = 'idle in transaction (aborted)') AS idle_in_transaction_aborted,
                        count(a.pid) FILTER (WHERE a.backend_type = 'client backend' AND
                            (a.state IS NULL OR a.state NOT IN ('active', 'idle', 'idle in transaction',
                                                              'idle in transaction (aborted)'))) AS other,
                        count(a.pid) FILTER (WHERE a.backend_type IS NULL) AS hidden
                    FROM pg_database AS d
                    LEFT JOIN pg_stat_activity AS a ON a.datid = d.oid AND a.pid <> pg_backend_pid()
                    GROUP BY d.oid, d.datname, d.datistemplate, d.datallowconn
                    ORDER BY d.datistemplate, d.datname
                """)]
            except asyncpg.PostgresError as exc:
                result['databases_error'] = str(exc)
            try:
                result['slots'] = [dict(slot) for slot in await connection.fetch("""SELECT slot_name,
                    slot_type, database, active, plugin, restart_lsn::text, confirmed_flush_lsn::text
                    FROM pg_replication_slots ORDER BY slot_name""")]
            except asyncpg.PostgresError as exc:
                result['slots_error'] = str(exc)
        try:
            await asyncio.wait_for(query(), 3)
        except (OSError, asyncio.TimeoutError, asyncpg.PostgresError) as exc:
            result.update(status='unavailable', error=str(exc) or type(exc).__name__,
                          slots_error='Connection unavailable', databases_error='Connection unavailable')
        finally:
            if connection:
                connection.terminate()
        result['identity'] = digest({key: result.get(key) for key in ('host', 'port', 'pid', 'data_directory')})
        return result

    async def resolve_target(self, selection, *, logs=False, previous=None):
        if (not isinstance(selection, dict) or set(selection) != {'instance_id', 'database', 'identity'} or
                any(not isinstance(value, str) or not value or '\0' in value or len(value) > 256
                    for value in selection.values())):
            raise ServiceError('invalid_target', 'Choose an instance and database from Instances')
        data = await self.get(fresh=True)
        instance = next((item for item in data['instances'] if item['id'] == selection['instance_id']), None)
        if not instance or instance.get('status') != 'connected':
            raise ServiceError('target_unavailable', 'The selected instance is unavailable. Refresh Instances.', 409)
        if instance['identity'] != selection['identity']:
            raise ServiceError('target_changed', 'The selected instance changed. Select it again in Instances.', 409)
        database = next((db for db in instance['databases'] if db['name'] == selection['database']), None)
        if not database or not database['allow_connections'] or not database['can_connect']:
            raise ServiceError('database_unavailable', 'The selected database is missing or does not allow connections.', 409)
        target = {key: instance.get(key) for key in ('identity', 'name', 'host', 'port', 'data_directory',
                  'log_directory', 'log_timezone', 'logs_error', 'database_user')}
        target.update(instance_id=instance['id'], database=database['name'])
        if logs and (not target['log_directory'] or target['logs_error']):
            raise ServiceError('logs_unavailable', target['logs_error'] or 'The instance log directory is unavailable', 409)
        if previous and any(target.get(key) != previous.get(key) for key in
                            ('host', 'port', 'database', 'data_directory', 'log_directory')):
            raise ServiceError('target_changed', 'The original target settings changed. Create a new report from Instances.', 409)
        # Verify CONNECT/HBA/authentication on the selected database, not just the inventory database.
        connection = None
        try:
            connection = await asyncpg.connect(**{**self.settings.database, 'host': target['host'],
                'port': target['port'], 'database': target['database']}, timeout=2,
                server_settings={'application_name': 'pg_diag_target_check', 'default_transaction_read_only': 'on'})
        except (OSError, asyncio.TimeoutError, asyncpg.PostgresError) as exc:
            raise ServiceError('database_unavailable', f'Cannot connect to the selected database: {exc}', 409) from exc
        finally:
            if connection:
                connection.terminate()
        return target

    async def collect(self):
        discovered, warnings = await asyncio.to_thread(discover)
        db = self.settings.database
        current = await self.inspect({'configured': True}, db)
        current['id'] = 'configured'
        others = []
        for item in discovered:
            same = (current.get('pid') and item['pid'] == current['pid'] or
                    current.get('data_directory') and item['data_directory'] == current['data_directory'] or
                    item['port'] == db.get('port', 5432) and instance_host(item) == db['host'])
            if same:
                for key, value in item.items():
                    if not current.get(key):
                        current[key] = value
            else:
                others.append(item)
        semaphore = asyncio.Semaphore(4)

        async def inspect_local(item):
            if not item['port']:
                return {**item, 'id': f"pid-{item['pid']}", 'name': 'PostgreSQL', 'configured': False,
                        'status': 'unavailable', 'error': item['discovery_error'], 'slots': [],
                        'slots_error': 'Port unavailable', 'databases': [], 'databases_error': 'Port unavailable'}
            # Credentials are reused via the local passfile; never collect passwords from processes.
            target = {**db, 'host': instance_host(item), 'port': item['port'], 'database': 'postgres'}
            async with semaphore:
                result = await self.inspect({**item, 'configured': False}, target)
                result['id'] = f"pid-{item['pid']}"
                return result
        if len(others) > 64:
            warnings.append('Inventory is limited to 64 additional PostgreSQL instances per refresh.')
        results = await asyncio.gather(*(inspect_local(item) for item in others[:64]))
        return {'host': await asyncio.to_thread(host_info), 'time': time.time(),
                'instances': [current, *sorted(results, key=lambda item: (item.get('port') or 0, item['id']))],
                'warnings': warnings}
