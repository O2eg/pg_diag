"""Windowed three-valued rules with persisted episode latches and cooldowns."""
from __future__ import annotations

import operator
import time
from collections import deque

from .common import ServiceError, digest, seconds

COMPARE = {'gt': operator.gt, 'gte': operator.ge, 'lt': operator.lt,
           'lte': operator.le, 'eq': operator.eq, 'ne': operator.ne}


def leaves(expr):
    if 'all' in expr or 'any' in expr:
        for child in next(iter(expr.values())):
            yield from leaves(child)
    else:
        yield expr


class History:
    def __init__(self):
        self.values = {}

    def add(self, now, sample, horizon):
        for metric, value in sample.items():
            queue = self.values.setdefault(metric, deque())
            queue.append((now, value))
            while len(queue) > 2 and queue[1][0] < now - horizon:
                queue.popleft()

    def aggregate(self, metric, aggregate, window, now, max_gap):
        points = list(self.values.get(metric, ()))
        if not points or now - points[-1][0] > max_gap or points[-1][1] is None:
            return None
        if aggregate == 'last':
            return points[-1][1]
        start = now - window
        if points[0][0] > start:
            return None
        segments = []
        for i, (stamp, value) in enumerate(points):
            end = points[i+1][0] if i+1 < len(points) else now
            if end <= start:
                continue
            if value is None or end - stamp > max_gap:
                return None
            duration = min(end, now) - max(start, stamp)
            if duration > 0:
                segments.append((value, duration))
        if not segments or sum(duration for _, duration in segments) < window - 1e-6:
            return None
        if aggregate == 'mean':
            return sum(value * duration for value, duration in segments) / window
        # The current sample has zero elapsed weight, but still contributes to extrema.
        return (min if aggregate == 'min' else max)([value for value, _ in segments] + [points[-1][1]])

    def evaluate(self, expr, now, max_gap, evidence, since=None):
        if 'all' in expr or 'any' in expr:
            name = 'all' if 'all' in expr else 'any'
            values = [self.evaluate(e, now, max_gap, evidence, since) for e in expr[name]]
            if name == 'all':
                return False if False in values else None if None in values else True
            return True if True in values else None if None in values else False
        value = self.aggregate(expr['metric'], expr['aggregate'], seconds(expr['window']) if 'window' in expr else 0,
                               now, max_gap)
        if since is not None and 'window' in expr and now - seconds(expr['window']) < since:
            value = None
        evidence.append({**expr, 'measured': value})
        return None if value is None else COMPARE[expr['operator']](value, expr['value'])


class RuleEngine:
    def __init__(self, state):
        self.state = state
        self.history = History()
        self.rules = {}
        self.last_sample = None
        self.rule_ids = None

    @staticmethod
    def requirements(cfg):
        enabled = [r for r in cfg['rules'] if r['enabled']]
        exprs = [e for r in enabled for e in (r['condition'], r['recovery']['condition'])]
        conditions = [leaf for e in exprs for leaf in leaves(e)]
        metrics = {e['metric'] for e in conditions}
        horizon = max([seconds(e['window']) for e in conditions if 'window' in e] + [0])
        return metrics, horizon + seconds(cfg['sampling']['max_gap'])

    def step(self, cfg, sample, submit, *, now=None, wall=None, revision=None, source_status=None):
        now = time.monotonic() if now is None else now
        wall = time.time() if wall is None else wall
        ids = {r['id'] for r in cfg['rules']}
        if ids != self.rule_ids:
            self.rules = {key: value for key, value in self.rules.items() if key in ids}
            with self.state.transaction() as db:
                for row in db.execute("SELECT key FROM meta WHERE key LIKE 'rule:%'").fetchall():
                    if row['key'][5:] not in ids:
                        db.execute('DELETE FROM meta WHERE key=?', (row['key'],))
            self.rule_ids = ids
        gap = seconds(cfg['sampling']['max_gap'])
        if self.last_sample is not None and now - self.last_sample > gap:
            for record in self.rules.values():
                record.update(pending=None, recovering=None, window_start=now)
        _, horizon = self.requirements(cfg)
        self.history.add(now, sample, horizon)
        self.last_sample = now
        statuses = []
        for rule in cfg['rules']:
            key = 'rule:' + rule['id']
            fingerprint = digest({'condition': rule['condition'], 'recovery': rule['recovery'], 'for': rule['for']})
            if rule['id'] not in self.rules:
                record = self.state.get_meta(key, {'handled': False, 'job_id': None, 'until': 0})
                record.update(pending=None, recovering=None, window_start=now)
                self.rules[rule['id']] = record
            record = self.rules[rule['id']]
            if record.get('fingerprint') != fingerprint:
                record.update(pending=None, recovering=None, fingerprint=fingerprint, window_start=now)
            evidence = []
            condition = self.history.evaluate(rule['condition'], now, gap, evidence, record.get('window_start'))
            recovery = self.history.evaluate(rule['recovery']['condition'], now, gap, [], record.get('window_start'))
            status = 'armed'
            active = False
            if record.get('job_id'):
                try:
                    job = self.state.job(record['job_id'])
                    active = job['phase'] != 'finished'
                    if not active:
                        record['until'] = job['finished_at'] + seconds(rule['cooldown'], allow_zero=True)
                        record['job_id'] = None
                except ServiceError:
                    active = False
                    record['job_id'] = None
            if not rule['enabled']:
                status = 'disabled'
                record.update(pending=None, recovering=None)
            else:
                if record['handled']:
                    if recovery is True:
                        if record['recovering'] is None:
                            record['recovering'] = now
                        if now - record['recovering'] >= seconds(rule['recovery']['for'], allow_zero=True):
                            record.update(handled=False, recovering=None, pending=None)
                    else:
                        record['recovering'] = None
                if active:
                    status = 'fired'
                    record['pending'] = None
                elif record['handled']:
                    status = record.get('handled_status', 'fired')
                    record['pending'] = None
                elif wall < record.get('until', 0):
                    status = 'cooldown'
                    record['pending'] = None
                elif condition is None:
                    status = 'unknown'
                    record['pending'] = None
                elif not condition:
                    record['pending'] = None
                else:
                    if record['pending'] is None:
                        record['pending'] = now
                    status = 'pending'
                    if now - record['pending'] >= seconds(rule['for'], allow_zero=True):
                        trigger = {'rule_id': rule['id'], 'rule': rule, 'revision': revision,
                                   'time': wall, 'evidence': evidence, 'sources': source_status}
                        profile = cfg['profiles'][rule.get('profile', cfg['default_profile'])]
                        record.update(handled=True, pending=None)
                        try:
                            job = submit(profile, rule['id'], trigger=trigger)
                            record['job_id'] = job['id']
                            status = 'fired'
                        except ServiceError as exc:
                            status = 'suppressed_busy' if exc.code == 'slot_busy' else 'suppressed_error'
                            self.state.event(status, {'rule_id': rule['id'], 'error': str(exc), 'evidence': evidence})
                        record['handled_status'] = status
            record['status'] = status
            self.state.set_meta(key, {k: v for k, v in record.items() if k not in ('pending', 'recovering', 'window_start')})
            statuses.append({'id': rule['id'], 'status': status, 'condition': condition,
                             'evidence': evidence, 'cooldown_until': record.get('until'),
                             'job_id': record.get('job_id')})
        return statuses
