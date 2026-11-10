"""Cheap local threshold measurements, separate from report collection."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import asyncpg


class Metrics:
    def __init__(self, settings):
        self.settings = settings
        self.cpu = None
        self.connection = None
        self.waitstart = False
        self.observed = {}
        self.status = {}
        self.last_sample = None

    def host(self, wanted):
        result = {}
        if 'host.cpu_busy_pct' in wanted:
            counters = [int(v) for v in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
            # guest/guest_nice are already included in user/nice; do not count twice.
            previous, self.cpu = self.cpu, counters
            value = None
            if previous:
                delta = [a - b for a, b in zip(counters, previous)]
                total = sum(delta)
                if total > 0 and all(d >= 0 for d in delta):
                    busy = total - sum(delta[i] for i in (3, 4, 7))
                    value = 100 * busy / total
            result['host.cpu_busy_pct'] = value
        if 'host.memory_available_pct' in wanted:
            memory = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
            result['host.memory_available_pct'] = (100 * memory['MemAvailable'] / memory['MemTotal']
                                                   if memory.get('MemTotal') and 'MemAvailable' in memory else None)
        return result

    async def close(self):
        if self.connection is not None:
            connection, self.connection = self.connection, None
            try:
                await asyncio.wait_for(connection.close(), 2)
            except (Exception, asyncio.CancelledError):
                connection.terminate()

    async def database(self, wanted, timeout):
        if self.connection is None or self.connection.is_closed():
            self.connection = await asyncpg.connect(**self.settings.database, timeout=timeout,
                server_settings={'application_name': 'pg_diag_observer', 'default_transaction_read_only': 'on',
                                 'statement_timeout': str(max(100, int(timeout * 1000)))})
            self.waitstart = await self.connection.fetchval("""SELECT EXISTS(
                SELECT FROM pg_attribute WHERE attrelid='pg_catalog.pg_locks'::regclass
                AND attname='waitstart' AND NOT attisdropped)""")
        # Membership alone is insufficient for NOINHERIT roles; privileges can also
        # be revoked while this persistent connection is open.
        readable = await self.connection.fetchval("""SELECT
            (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)
            OR pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')""")
        if not readable:
            raise PermissionError('Observer requires effective pg_read_all_stats privileges to see all client sessions')
        rows = await self.connection.fetch("""SELECT pid, backend_start, state, wait_event_type, wait_event
            FROM pg_stat_activity WHERE backend_type='client backend' AND pid != pg_backend_pid()""")
        result = {
            'pg.active_sessions': sum(r['state'] == 'active' for r in rows),
            'pg.waiting_sessions': sum(r['state'] == 'active' and r['wait_event'] is not None for r in rows),
            'pg.lock_waiting_sessions': sum(r['wait_event_type'] == 'Lock' for r in rows),
        }
        if 'pg.lock_wait_max_seconds' in wanted:
            age = ('greatest(0, extract(epoch FROM clock_timestamp()-l.waitstart))::float8'
                   if self.waitstart else 'NULL::float8')
            stamp = 'l.waitstart::text' if self.waitstart else 'NULL::text'
            locks = await self.connection.fetch(f"""SELECT a.pid, a.backend_start::text AS backend_start,
                {age} AS age, {stamp} AS waitstart,
                json_build_array(l.locktype,l.database,l.relation,l.page,l.tuple,l.virtualxid,
                    l.transactionid,l.classid,l.objid,l.objsubid,l.mode,l.virtualtransaction)::text AS lock_key
                FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid
                WHERE NOT l.granted AND a.backend_type='client backend' AND a.pid != pg_backend_pid()""")
            ages, current, sources = [], {}, set()
            now = time.monotonic()
            for row in locks:
                key = json.dumps([row['pid'], row['backend_start'], row['lock_key'], row['waitstart']])
                first = self.observed.get(key, now)
                current[key] = first
                ages.append(row['age'] if row['age'] is not None else now - first)
                sources.add('waitstart' if row['age'] is not None else 'observed')
            self.observed = current
            result['pg.lock_wait_max_seconds'] = max(ages, default=0)
            self.status['lock_age_source'] = sorted(sources)
        return {k: v for k, v in result.items() if k in wanted}

    async def sample(self, wanted, timeout, max_gap=15):
        now = time.monotonic()
        if self.last_sample is not None and now - self.last_sample > max_gap:
            self.observed.clear()
            self.cpu = None
        self.last_sample = now
        if 'host.cpu_busy_pct' not in wanted:
            self.cpu = None
        if 'pg.lock_wait_max_seconds' not in wanted:
            self.observed.clear()
        self.status = {'time': time.time(), 'errors': {}}
        result = {key: None for key in wanted}
        try:
            result.update(self.host(wanted))
        except (OSError, ValueError, KeyError) as exc:
            self.status['errors']['host'] = str(exc)
        if any(k.startswith('pg.') for k in wanted):
            try:
                result.update(await asyncio.wait_for(self.database(wanted, timeout), timeout))
            except (Exception, asyncio.CancelledError) as exc:
                await self.close()
                self.observed.clear()
                self.status['errors']['database'] = type(exc).__name__ + ': ' + str(exc)
                if isinstance(exc, asyncio.CancelledError):
                    raise
        elif self.connection is not None:
            await self.close()
            self.observed.clear()
        return result
