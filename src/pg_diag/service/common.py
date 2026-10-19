"""Small filesystem primitives shared by the two local processes."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path


class ServiceError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, **details):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details

    def payload(self):
        return {"error": self.code, "message": str(self), **self.details}


class FileLock:
    def __init__(self, path: Path, *, blocking: bool = True):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BaseException:
            os.close(self.fd)
            self.fd = -1
            raise

    def close(self):
        # close, not LOCK_UN: a guard may have inherited this open file description.
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def atomic_write(path: Path, data: str | bytes):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data.encode() if isinstance(data, str) else data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def digest(value) -> str:
    if not isinstance(value, (str, bytes)):
        value = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def seconds(value, *, maximum=31_536_000, allow_zero=False) -> float:
    match = re.fullmatch(r'(\d+(?:\.\d+)?)(ms|s|m|h|d)', str(value))
    if not match:
        raise ServiceError('invalid_config', f'Invalid duration: {value!r}; use ms, s, m, h or d')
    amount = float(match[1]) * {'ms': .001, 's': 1, 'm': 60, 'h': 3600, 'd': 86400}[match[2]]
    if not (0 <= amount <= maximum) or (not allow_zero and amount == 0):
        raise ServiceError('invalid_config', f'Duration out of range: {value}')
    return amount


def process_identity(pid: int):
    try:
        text = Path(f'/proc/{pid}/stat').read_text()
        fields = text[text.rindex(')') + 2:].split()
        if fields[0] == 'Z':
            return None
        return [pid, fields[19], Path('/proc/sys/kernel/random/boot_id').read_text().strip()]
    except (OSError, ValueError, IndexError):
        return None


def is_alive(identity) -> bool:
    return bool(identity and process_identity(identity[0]) == identity)
