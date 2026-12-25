"""Local Argon2id accounts and short-lived in-memory browser sessions."""
from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from pathlib import Path

from .common import ServiceError
from .config import fields, read_yaml


class Auth:
    def __init__(self, users_file):
        from argon2 import PasswordHasher, Type, extract_parameters
        self.hasher = PasswordHasher()
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))
        try:
            cfg = read_yaml(Path(users_file).read_text())
        except OSError as exc:
            raise ServiceError('invalid_users', f'Cannot read users file: {exc}') from exc
        fields(cfg, {'users'}, {'users'}, 'users file')
        self.users = cfg['users']
        if not isinstance(self.users, dict) or not self.users:
            raise ServiceError('invalid_users', 'Configure at least one user')
        for name, user in self.users.items():
            fields(user, {'role', 'password_hash'}, {'role', 'password_hash'}, 'user')
            if not name or len(name) > 100 or user['role'] not in ('reader', 'writer'):
                raise ServiceError('invalid_users', 'Invalid username or role')
            try:
                if extract_parameters(user['password_hash']).type != Type.ID:
                    raise ValueError('Argon2id required')
            except (ValueError, TypeError, AttributeError) as exc:
                raise ServiceError('invalid_users', f'User {name} requires an Argon2id password hash') from exc
        self.sessions = {}
        self.attempts = {}
        self.lock = threading.RLock()

    @staticmethod
    def remaining_lifetime(session):
        return session['created'] + 8 * 3600 - time.monotonic()

    def session(self, token, *, touch=True):
        with self.lock:
            item = self.sessions.get(token)
            now = time.monotonic()
            if item and (self.remaining_lifetime(item) <= 0 or now - item['last'] > (1800 if item['user'] else 300)):
                self.sessions.pop(token, None)
                item = None
            if item and touch:
                item['last'] = now
            return dict(item) if item else None

    def create(self, user=None):
        with self.lock:
            for token in list(self.sessions):
                self.session(token, touch=False)
            if len(self.sessions) >= 2000:
                raise ServiceError('too_many_sessions', 'Too many sessions; try later', 429)
            token = secrets.token_urlsafe(32)
            self.sessions[token] = {'user': user, 'role': self.users[user]['role'] if user else None,
                'csrf': secrets.token_urlsafe(32), 'created': time.monotonic(), 'last': time.monotonic()}
            return token, dict(self.sessions[token])

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def login(self, name, password, peer):
        from argon2.exceptions import VerificationError
        if not isinstance(name, str) or not isinstance(password, str) or len(password) > 4096:
            raise ServiceError('login_failed', 'Invalid username or password', 401)
        now = time.monotonic()
        with self.lock:
            self.attempts = {k: q for k, q in self.attempts.items() if q and now - q[-1] < 60}
            if len(self.attempts) > 10000:
                raise ServiceError('rate_limited', 'Please try again later', 429)
            queue = self.attempts.setdefault(peer, deque())
            while queue and now - queue[0] >= 60:
                queue.popleft()
            if len(queue) >= 10:
                raise ServiceError('rate_limited', 'Too many sign-in attempts; try again in a minute', 429)
            queue.append(now)
        user = self.users.get(name)
        try:
            self.hasher.verify(user['password_hash'] if user else self.dummy_hash, password)
        except VerificationError:
            user = None
        if user is None:
            raise ServiceError('login_failed', 'Invalid username or password', 401)
        return self.create(name)
