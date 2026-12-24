"""Conservative recognition of lightweight system probes in duration logs.

Recognize a small SQL grammar, not a substring: a costly query can call version()
or current_database() too. Unknown shapes stay in the ordinary duration items.
"""
from __future__ import annotations

from functools import lru_cache
import re

from .duration import Duration, parse_duration
from .model import LogRecord, QUERY_TEXT_CAP


NO_ARGUMENT_FUNCTIONS = frozenset({
    "version", "pg_is_in_recovery", "pg_is_wal_replay_paused",
    "pg_get_wal_replay_pause_state", "pg_last_wal_receive_lsn",
    "pg_last_wal_replay_lsn", "pg_last_xact_replay_timestamp",
    "pg_current_wal_lsn", "pg_current_wal_insert_lsn", "pg_current_wal_flush_lsn",
    "pg_postmaster_start_time", "pg_conf_load_time", "pg_backend_pid",
    "current_database", "current_schema", "inet_server_addr", "inet_server_port",
    "inet_client_addr", "inet_client_port",
})
SESSION_VALUES = frozenset({
    "current_user", "session_user", "current_role", "current_catalog", "current_schema",
})
SHOW_SETTINGS = frozenset({
    "server_version", "server_version_num", "transaction_read_only",
    "default_transaction_read_only", "transaction_isolation",
    "default_transaction_isolation", "is_superuser", "server_encoding",
    "client_encoding", "search_path", "standard_conforming_strings", "timezone",
    "data_checksums", "in_hot_standby",
})
_CAST_TYPES = frozenset({
    "text", "varchar", "name", "bool", "boolean", "int", "integer", "int4", "int8",
    "bigint", "oid", "pg_lsn",
})
_RESERVED_ALIASES = frozenset({
    "from", "where", "into", "union", "intersect", "except", "group", "order",
    "limit", "offset", "fetch", "for", "having", "window", "as",
})
_TOKEN = re.compile(
    r"(?P<space>\s+|--[^\n]*(?:\n|$))|(?P<block>/\*)"
    r"|(?P<string>'(?:[^']|'')*')|(?P<quoted>\"(?:[^\"]|\"\")*\")"
    r"|(?P<name>[A-Za-z_][A-Za-z_0-9$]*)|(?P<parameter>\$[1-9][0-9]*)"
    r"|(?P<number>[0-9]+)|(?P<symbol>::|[(),.;])"
)
_BLOCK_EDGE = re.compile(r"/\*|\*/")


def _tokens(query: str) -> list[tuple[str, str]] | None:
    tokens = []
    pos = 0
    while pos < len(query):
        match = _TOKEN.match(query, pos)
        if match is None:
            return None
        kind, value = match.lastgroup, match.group()
        pos = match.end()
        if kind == "block":
            depth = 1
            while depth:
                edge = _BLOCK_EDGE.search(query, pos)
                if edge is None:
                    return None
                depth += 1 if edge.group() == "/*" else -1
                pos = edge.end()
        elif kind != "space":
            if kind == "name":
                value = value.lower()
            elif kind == "quoted":
                value = value[1:-1].replace('""', '"')
            tokens.append((kind, value))
    return tokens


def _expression(tokens: list[tuple[str, str]], pos: int, depth: int = 0) -> int:
    """Consume one allowed expression, returning its end or -1 on mismatch."""
    if pos >= len(tokens) or depth > 16:
        return -1
    token = tokens[pos]
    if token == ("name", "not"):
        pos = _expression(tokens, pos + 1, depth + 1)
    elif token == ("symbol", "("):
        pos = _expression(tokens, pos + 1, depth + 1)
        if pos < 0 or tokens[pos:pos + 1] != [("symbol", ")")]:
            return -1
        pos += 1
    elif token == ("number", "1"):
        pos += 1  # Connection-pool liveness probe: SELECT 1.
    else:
        if token[0] not in ("name", "quoted"):
            return -1
        name = token[1]
        pos += 1
        qualified = tokens[pos:pos + 1] == [("symbol", ".")]
        if qualified:
            if name != "pg_catalog" or pos + 1 >= len(tokens):
                return -1
            kind, name = tokens[pos + 1]
            if kind not in ("name", "quoted"):
                return -1
            pos += 2
        if tokens[pos:pos + 1] != [("symbol", "(")]:
            if qualified or token[0] != "name" or name not in SESSION_VALUES:
                return -1
        else:
            pos += 1
            if name == "current_setting":
                if pos >= len(tokens) or tokens[pos][0] not in ("string", "parameter"):
                    return -1
                pos += 1
                if tokens[pos:pos + 1] == [("symbol", ",")]:
                    pos += 1
                    if tokens[pos:pos + 1] not in ([("name", "true")], [("name", "false")]):
                        return -1
                    pos += 1
            elif name == "current_schemas":
                if tokens[pos:pos + 1] not in ([("name", "true")], [("name", "false")]):
                    return -1
                pos += 1
            elif name not in NO_ARGUMENT_FUNCTIONS:
                return -1
            if tokens[pos:pos + 1] != [("symbol", ")")]:
                return -1
            pos += 1
    if pos < 0:
        return -1
    while tokens[pos:pos + 1] == [("symbol", "::")]:
        pos += 1
        if (pos < len(tokens) and tokens[pos][0] in ("name", "quoted")
                and tokens[pos][1] == "pg_catalog"
                and tokens[pos + 1:pos + 2] == [("symbol", ".")]):
            pos += 2
        if (pos >= len(tokens) or tokens[pos][0] not in ("name", "quoted")
                or tokens[pos][1] not in _CAST_TYPES):
            return -1
        pos += 1
    return pos


@lru_cache(maxsize=4096)
def is_fast_system_query(query: str | None) -> bool:
    if not query or len(query) > QUERY_TEXT_CAP:
        return False
    tokens = _tokens(query)
    if not tokens:
        return False
    if tokens[-1] == ("symbol", ";"):
        tokens.pop()
    if tokens[:1] == [("name", "show")]:
        return (
            len(tokens) == 2 and tokens[1][0] in ("name", "quoted")
            and tokens[1][1] in SHOW_SETTINGS
        ) or tokens == [("name", word) for word in ("show", "transaction", "isolation", "level")]
    if tokens[:1] != [("name", "select")]:
        return False
    pos = 1
    while pos < len(tokens):
        pos = _expression(tokens, pos)
        if pos < 0:
            return False
        explicit_alias = tokens[pos:pos + 1] == [("name", "as")]
        if explicit_alias:
            pos += 1
        if pos < len(tokens) and (
            tokens[pos][0] == "quoted"
            or tokens[pos][0] == "name" and tokens[pos][1] not in _RESERVED_ALIASES
        ):
            pos += 1
        elif explicit_alias:
            return False
        if pos == len(tokens):
            return True
        if tokens[pos] != ("symbol", ","):
            return False
        pos += 1
    return False


def parse_system_duration(record: LogRecord) -> Duration | None:
    # A truncated prefix can look like a probe while its omitted suffix scans a
    # table or invokes other functions. Unknown text must not be classified by ID.
    if record.partial or record.query_truncated or record.encoding_degraded:
        return None
    duration = parse_duration(record)
    return duration if duration and is_fast_system_query(duration.query) else None
