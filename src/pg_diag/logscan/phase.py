"""Server-log collection phase (plan §4, §7).

Runs after report items (and after snapshots), before DDL extraction; must
never fail the report. Writes the structured ``runtime['log_collection']``
marker: ``{"status", "reason", "coverage"}``.
"""

from __future__ import annotations

import asyncio
import posixpath
import re
import time
from dataclasses import asdict, replace
from datetime import timedelta
from typing import Any

from ..security import redact_error

from .auto_explain import parse_auto_explain
from .clock import LogClock, zone_suffix
from .csvparse import parse_record, parse_timestamp
from .directory import (
    DirectoryUnavailable,
    HarvesterLogDirectoryProbe,
    LocalLogDirectoryProbe,
    resolve_clock,
    resolve_directory_window,
    verify_discovery,
)
from .harvester import BashHarvesterSource, HarvesterUnavailableError
from .model import (
    AUTO_EXPLAIN_RAW_RECORD_CAP,
    DEPTH_MAX_MINUTES,
    LINE_CAP,
    LOGS_FINISH_RESERVE_SECONDS,
    MAX_CANDIDATE_FILES,
    PHASE_WALLCLOCK_SECONDS,
    QUERY_TEXT_CAP,
    RAW_RECORD_CAP,
    REASON_CANDIDATE_LIMIT,
    REASON_PARSE_ERRORS,
    SERIES_GAP_SECONDS,
    LogCoverage,
    LogFileInfo,
    LogRecord,
    LogWindow,
    RawSeries,
    ScanRequest,
    ScanResult,
    ScanStats,
    ServerLogContext,
)
from .item_recall import clauses_for_items
from .rle import fingerprint, merge_client_series
from .sanitize import sanitize_text
from .query_links import query_reference
from .sources import LocalLogSource, LogScanSource
from .work import run_log_work

_INSUFFICIENT_PRIVILEGE = "42501"
_SUPPORTED_LOCALE_PREFIXES = ("C", "POSIX", "en_", "en.", "English")
_LOCK_WAIT_EVENT_RE = re.compile(
    r"^process \d+ (?:still waiting for|acquired|detected deadlock while waiting for) "
    r"\w+ on .+ after \d+(?:\.\d+)? ms"
)

_PG_TO_PYTHON_ENCODING = {
    "UTF8": "utf-8",
    "LATIN1": "latin-1",
    "LATIN2": "iso8859-2",
    "LATIN9": "iso8859-15",
    "WIN1250": "cp1250",
    "WIN1251": "cp1251",
    "WIN1252": "cp1252",
    "KOI8R": "koi8-r",
    "EUC_JP": "euc_jp",
    "SQL_ASCII": "utf-8",
}

_FEASIBILITY_SQL = """
select
  current_setting('logging_collector') as logging_collector,
  current_setting('log_destination') as log_destination,
  current_setting('log_directory') as log_directory,
  current_setting('data_directory') as data_directory,
  current_setting('lc_messages') as lc_messages,
  current_setting('log_rotation_age') as log_rotation_age,
  current_setting('log_rotation_size') as log_rotation_size,
  current_setting('log_truncate_on_rotation') as log_truncate_on_rotation,
  current_setting('log_filename') as log_filename,
  current_setting('log_timezone') as log_timezone,
  current_setting('block_size')::int as block_size,
  extract(epoch from (
    (current_timestamp at time zone current_setting('log_timezone'))
      - (current_timestamp at time zone 'UTC')
  ))::int as log_utc_offset_seconds,
  current_setting('server_version_num')::int as server_version_num,
  pg_catalog.pg_current_logfile('csvlog') as current_csvlog,
  to_char(
    (pg_catalog.clock_timestamp() at time zone current_setting('log_timezone'))
      - pg_catalog.make_interval(mins => $1),
    'YYYY-MM-DD HH24:MI:SS') as window_from,
  to_char(
    pg_catalog.clock_timestamp() at time zone current_setting('log_timezone'),
    'YYYY-MM-DD HH24:MI:SS') as window_to
"""

# The mtime cutoff must be computed by the server: pg_ls_logdir() returns
# timestamptz while the window string is rendered in log_timezone — comparing
# them on the collector once dropped a rotated file (tz skew bug, 2026-08-31).
# The listing returns ALL csv files (bounded) with a server-computed
# ``in_window`` flag: scan candidates are the in-window subset, while the full
# listing feeds the log_inventory capability (log_files_overview).
_LOGDIR_SQL = """
select name, size, modification,
       (
         modification >= pg_catalog.clock_timestamp()
           - pg_catalog.make_interval(mins => $1)
         or name = $2
       ) as in_window
from pg_catalog.pg_ls_logdir()
where name like '%.csv'
order by modification desc
limit $3
"""

_LOGDIR_TOTALS_SQL = """
select count(*)::int as file_count, coalesce(sum(size), 0)::int8 as total_bytes
from pg_catalog.pg_ls_logdir()
where name like '%.csv'
"""

_ENCODING_SQL = """
select datname, pg_catalog.pg_encoding_to_char(encoding) as encoding
from pg_catalog.pg_database
"""


async def collect_report_server_log(
    run: Any,
    *,
    depth_minutes: int | None,
    log_directory: str | None = None,
    log_timezone: str | None = None,
) -> LogWindow | None:
    """Collect and parse the csvlog window; record runtime['log_collection'].

    With ``log_directory`` (logs mode) the files are discovered directly in
    that directory and the window is anchored at the newest complete record;
    ``log_timezone`` (IANA name) resolves the log clock when the csvlog zone
    suffix is a bare abbreviation. Otherwise the database answers with
    pg_ls_logdir() and its clock.
    """
    if depth_minutes is None or depth_minutes == 0:
        await _finish_async(
            run,
            None,
            {
                "status": "skipped",
                "reason": "log collection disabled (--log-depth-time-min not set)",
                "coverage": None,
            },
        )
        return None
    enabled_items = _enabled_server_log_items(run)
    if not enabled_items:
        await _finish_async(
            run,
            None,
            {
                "status": "skipped",
                "reason": "no server_log items selected for this run",
                "coverage": None,
            },
        )
        return None
    depth = int(depth_minutes)
    if not 1 <= depth <= DEPTH_MAX_MINUTES:
        raise ValueError(f"log depth must be between 1 and {DEPTH_MAX_MINUTES} minutes")
    started = time.monotonic()
    report_deadline = getattr(run, "report_deadline_monotonic", None)
    phase_seconds = PHASE_WALLCLOCK_SECONDS if report_deadline is None else max(
        0.0, report_deadline - started - LOGS_FINISH_RESERVE_SECONDS
    )
    run.server_log_deadline_monotonic = started + phase_seconds
    try:
        inventory, window = await asyncio.wait_for(
            (
                _collect_from_directory(
                    run,
                    depth_minutes=depth,
                    log_directory=log_directory,
                    log_timezone=log_timezone,
                )
                if log_directory is not None
                else _collect(run, depth_minutes=depth)
            ),
            timeout=phase_seconds,
        )
    except _PhaseUnavailable as exc:
        await _finish_async(
            run,
            None,
            {
                "status": exc.status,
                "reason": str(exc),
                "coverage": None,
                **_source_marker(exc.inventory),
            },
            inventory=exc.inventory,
        )
        return None
    except (TimeoutError, asyncio.TimeoutError):
        await _finish_async(
            run,
            None,
            {
                "status": "error",
                "reason": f"log collection exceeded {phase_seconds:.0f}s wall clock",
                "coverage": None,
            },
        )
        return None
    except Exception as exc:  # noqa: BLE001 - the phase must never fail the report
        await _finish_async(
            run,
            None,
            {
                "status": "error",
                "reason": f"{type(exc).__name__}: {redact_error(exc)}",
                "coverage": None,
            },
        )
        return None
    coverage = asdict(window.coverage)
    coverage["truncation_reasons"] = list(coverage["truncation_reasons"])
    await _finish_async(
        run,
        window,
        {
            "status": "collected",
            "reason": None,
            "coverage": coverage,
            **_source_marker(inventory),
        },
        inventory=inventory,
    )
    return window


def _source_marker(inventory: dict[str, Any] | None) -> dict[str, Any]:
    """Expose where the log files came from (database discovery or a directory)."""
    source = (inventory or {}).get("source")
    return {"source": source} if isinstance(source, dict) else {}


async def _finish_async(
    run: Any,
    window: LogWindow | None,
    marker: dict[str, Any],
    *,
    inventory: dict[str, Any] | None = None,
) -> None:
    if getattr(run, "report_deadline_monotonic", None) is None:
        _finish(run, window, marker, inventory=inventory)
        return
    # Return only state owned by this phase, never live SSH/database objects.
    catalog, metadata, context = await run_log_work(
        _finish_state, run, window, marker, inventory=inventory,
    )
    run.artifact["runtime"]["log_collection"] = marker
    if catalog is not None:
        run.artifact["query_texts"] = catalog
    if metadata is not None:
        run.artifact["query_text_metadata"] = metadata
    run.server_log = replace(context, window=window)
    run.server_log_window = window


def _finish_state(run: Any, window: LogWindow | None, marker: dict[str, Any], **kwargs: Any) -> tuple:
    _finish(run, window, marker, **kwargs)
    return (run.artifact.get("query_texts"), run.artifact.get("query_text_metadata"),
            replace(run.server_log, window=None))


def _finish(
    run: Any,
    window: LogWindow | None,
    marker: dict[str, Any],
    *,
    inventory: dict[str, Any] | None = None,
) -> None:
    run.artifact["runtime"]["log_collection"] = marker
    catalog: dict[str, str] = {}
    metadata: dict[str, Any] = {}
    if window is not None:
        for record in window.records:
            reference = query_reference(record.query, record.query_id)
            if reference and record.query:
                if reference in catalog:
                    if catalog[reference] != record.query.strip():
                        metadata.setdefault(reference, {})[
                            "representative_sample"
                        ] = True
                    continue
                catalog[reference] = record.query.strip()
                if record.query_truncated:
                    metadata[reference] = {
                        "truncated": True, "max_chars": QUERY_TEXT_CAP,
                    }
    runtime = run.artifact.get("runtime") or {}
    interval_seconds = runtime.get("interval_seconds")
    run.server_log = ServerLogContext(
        query_texts=catalog,
        query_text_metadata=metadata,
        window=window,
        marker=marker,
        inventory=inventory,
        mode=str(runtime.get("mode")) if runtime.get("mode") is not None else None,
        interval_seconds=(
            float(interval_seconds) if isinstance(interval_seconds, (int, float)) else None
        ),
    )
    run.server_log_window = window


def _build_inventory(
    facts: Any,
    rows: Any,
    totals: Any,
    window_to: str,
) -> dict[str, Any]:
    """pg_ls_logdir listing plus logging GUCs for the log_inventory items."""
    current_basename = posixpath.basename(str(facts["current_csvlog"] or ""))
    files = []
    for row in rows:
        modification = row["modification"]
        naive = modification.replace(tzinfo=None) if modification.tzinfo else modification
        files.append(
            {
                "name": str(row["name"]),
                "size_bytes": int(row["size"]),
                "modification": naive.strftime("%Y-%m-%d %H:%M:%S"),
                "in_window": bool(row["in_window"]),
                "is_current": str(row["name"]) == current_basename,
            }
        )
    return {
        "files": files,
        "file_count_total": int(totals["file_count"]) if totals is not None else len(files),
        "total_bytes": int(totals["total_bytes"]) if totals is not None else 0,
        "window_from": str(facts["window_from"]),
        "collected_to": window_to,
        "settings": {
            "logging_collector": str(facts["logging_collector"]),
            "log_destination": str(facts["log_destination"]),
            "log_directory": str(facts["log_directory"]),
            "log_filename": str(facts["log_filename"]),
            "log_timezone": str(facts.get("log_timezone") or "UTC"),
            "log_utc_offset_seconds": int(facts.get("log_utc_offset_seconds") or 0),
            "block_size": int(facts.get("block_size") or 8192),
            "log_rotation_age": str(facts["log_rotation_age"]),
            "log_rotation_size": str(facts["log_rotation_size"]),
            "log_truncate_on_rotation": str(facts["log_truncate_on_rotation"]),
        },
    }


def _enabled_server_log_items(run: Any) -> tuple[str, ...]:
    plan = getattr(run, "plan", None)
    items = getattr(plan, "items", None)
    if items is None:
        return ()
    return tuple(
        planned.item_id
        for planned in items
        if planned.item_id.startswith("server_log.") and planned.status != "skipped"
    )


class _PhaseUnavailable(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: str = "unavailable",
        inventory: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.inventory = inventory


async def _collect(run: Any, *, depth_minutes: int) -> tuple[dict[str, Any], LogWindow]:
    runtime = run.artifact["runtime"]
    if run.conn is None or not runtime.get("database_connected"):
        raise _PhaseUnavailable("log collection needs a database connection for GUC discovery")
    collection_mode = str(runtime.get("collection_mode") or "")
    try:
        facts = await run.conn.fetchrow(_FEASIBILITY_SQL, depth_minutes)
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == _INSUFFICIENT_PRIVILEGE:
            raise _PhaseUnavailable(
                "insufficient privilege reading log GUCs; grant pg_monitor to the "
                "diagnostics role"
            ) from exc
        raise
    current_basename = posixpath.basename(str(facts["current_csvlog"] or ""))
    rows = await run.conn.fetch(
        _LOGDIR_SQL, depth_minutes, current_basename, MAX_CANDIDATE_FILES + 1
    )
    totals = await run.conn.fetchrow(_LOGDIR_TOTALS_SQL)
    window_from = str(facts["window_from"])
    window_to = str(facts["window_to"])
    inventory = _build_inventory(facts, rows[:MAX_CANDIDATE_FILES], totals, window_to)

    if str(facts["logging_collector"]).lower() not in ("on", "true", "1"):
        raise _PhaseUnavailable(
            "logging_collector is off; csvlog files are not produced",
            inventory=inventory,
        )
    destinations = {part.strip() for part in str(facts["log_destination"]).split(",")}
    if "csvlog" not in destinations:
        raise _PhaseUnavailable(
            f"csvlog is not in log_destination ({facts['log_destination']!r})",
            inventory=inventory,
        )
    if not facts["current_csvlog"]:
        raise _PhaseUnavailable("pg_current_logfile('csvlog') is empty", inventory=inventory)

    log_directory = str(facts["log_directory"])
    if not log_directory.startswith("/"):
        log_directory = posixpath.join(str(facts["data_directory"]), log_directory)
    locale_supported = str(facts["lc_messages"]).startswith(_SUPPORTED_LOCALE_PREFIXES)
    server_version_num = int(facts["server_version_num"])

    candidate_rows = [row for row in rows if row["in_window"]]
    # The listing is newest-first. Seeing an out-of-window row proves that all
    # omitted older rows are outside the requested window too; only 65
    # consecutive in-window rows mean the 64-file scan candidate cap was hit.
    candidate_overflow = len(rows) > MAX_CANDIDATE_FILES and all(row["in_window"] for row in rows)
    candidates: list[LogFileInfo] = []
    for row in candidate_rows[:MAX_CANDIDATE_FILES]:
        modification = row["modification"]
        naive = modification.replace(tzinfo=None) if modification.tzinfo else modification
        candidates.append(
            LogFileInfo(name=str(row["name"]), size=int(row["size"]), modification=naive)
        )
    if not candidates:
        raise _PhaseUnavailable("no csvlog files within the requested window", inventory=inventory)
    inventory["source"] = {"kind": "database", "log_directory": log_directory}

    result = await _scan_candidates(
        run,
        collection_mode=collection_mode,
        log_directory=log_directory,
        candidates=tuple(candidates),  # newest first from the SQL ordering
        window_from=window_from,
        window_to=window_to,
        inventory=inventory,
    )
    if candidate_overflow:
        result.stats.truncation_reasons.add(REASON_CANDIDATE_LIMIT)
    encodings = await _database_encodings(run.conn)
    from ..executors.python import run_blocking

    return inventory, await run_blocking(
        _build_window,
        result,
        depth_minutes=depth_minutes,
        server_version_num=server_version_num,
        window_from=window_from,
        window_to=window_to,
        locale_supported=locale_supported,
        encodings=encodings,
        clock=_server_clock(facts),
    )


def _server_clock(facts: Any) -> LogClock:
    """Per-record offsets from the server's log_timezone (DST-aware when IANA)."""
    name = str(facts.get("log_timezone") or "UTC")
    fixed = facts.get("log_utc_offset_seconds")
    try:
        from zoneinfo import ZoneInfo

        return LogClock(label=name, zone=ZoneInfo(name))
    except Exception:  # noqa: BLE001 - abbreviations and unknown names fall back
        return LogClock(label=name, fixed_offset=int(fixed) if fixed is not None else None)


async def _collect_from_directory(
    run: Any,
    *,
    depth_minutes: int,
    log_directory: str,
    log_timezone: str | None = None,
) -> tuple[dict[str, Any], LogWindow]:
    """Logs mode: discover files in ``log_directory`` without a database."""
    collection_mode = str(run.artifact["runtime"].get("collection_mode") or "")
    if collection_mode == "local":
        probe = LocalLogDirectoryProbe()
    elif collection_mode == "remote":
        ssh = getattr(run, "ssh", None)
        if ssh is None:
            raise _PhaseUnavailable("remote log collection needs the SSH transport")
        probe = HarvesterLogDirectoryProbe(
            ssh, deadline_monotonic=getattr(run, "server_log_deadline_monotonic", None)
        )
    else:
        raise _PhaseUnavailable(
            "server log collection requires local or remote (SSH) collection mode"
        )
    try:
        probed = await probe.probe(log_directory)
        state = await verify_discovery(
            probe,
            probed,
            log_directory=log_directory,
            depth_minutes=depth_minutes,
            clock_for=lambda anchor_ts: resolve_clock(anchor_ts, log_timezone),
        )
        discovered = resolve_directory_window(
            probed,
            log_directory=log_directory,
            depth_minutes=depth_minutes,
            state=state,
            log_timezone=log_timezone,
        )
    except FileNotFoundError as exc:
        raise _PhaseUnavailable(f"log directory does not exist: {log_directory}") from exc
    except NotADirectoryError as exc:
        raise _PhaseUnavailable(f"log directory is not a directory: {log_directory}") from exc
    except PermissionError as exc:
        raise _PhaseUnavailable(
            f"log directory is not readable by the collector account: {log_directory}"
        ) from exc
    except (HarvesterUnavailableError, DirectoryUnavailable) as exc:
        raise _PhaseUnavailable(
            str(exc), inventory=getattr(exc, "inventory", None)
        ) from exc
    inventory = discovered.inventory
    result = await _scan_candidates(
        run,
        collection_mode=collection_mode,
        log_directory=log_directory,
        candidates=discovered.candidates,
        window_from=discovered.scan_from,  # both bounds widened across DST;
        window_to=discovered.scan_to,  # the absolute filter below is exact
        inventory=inventory,
    )
    # Discovery gaps (unreadable or undetermined files, a capped listing, an
    # unverified anchor) forfeit completeness exactly like scan truncation.
    result.stats.truncation_reasons.update(discovered.truncation_reasons)
    result.stats.files_unreadable += discovered.files_unreadable
    from ..executors.python import run_blocking

    return inventory, await run_blocking(
        _build_window,
        result,
        depth_minutes=depth_minutes,
        server_version_num=discovered.csv_format.server_version_num,
        window_from=discovered.window_from,
        window_to=discovered.window_to,
        locale_supported=discovered.locale_supported,
        encodings={},  # no database: UTF-8, degraded records are flagged per row
        file_versions=discovered.file_versions,
        clock=discovered.clock,
        anchor_ts=discovered.anchor_ts,
    )


async def _scan_candidates(
    run: Any,
    *,
    collection_mode: str,
    log_directory: str,
    candidates: tuple[LogFileInfo, ...],
    window_from: str,
    window_to: str,
    inventory: dict[str, Any],
) -> ScanResult:
    """Read the candidate files through the transport of the collection mode."""
    enabled_items = _enabled_server_log_items(run)
    clauses = clauses_for_items(enabled_items)
    if not clauses:
        # Only inventory-capability items are enabled: no content scan needed.
        return ScanResult(series=[], stats=ScanStats(files_seen=len(candidates)))
    source = _select_source(collection_mode, log_directory, getattr(run, "ssh", None))
    now = time.monotonic()
    phase_deadline = getattr(run, "server_log_deadline_monotonic", now + PHASE_WALLCLOCK_SECONDS)
    parse_reserve = min(5.0, max(0.0, phase_deadline - now) * 0.1)
    request = ScanRequest(
        log_directory=log_directory,
        files=candidates,
        window_from_ts=window_from,
        window_to_ts=window_to,
        recall_clauses=clauses,
        raw_record_cap=(
            AUTO_EXPLAIN_RAW_RECORD_CAP
            if "server_log.auto_explain_plans" in enabled_items
            else RAW_RECORD_CAP
        ),
        # Share the phase deadline: discovery must not reset the scan clock.
        deadline_monotonic=phase_deadline - parse_reserve,
    )
    try:
        result = await source.scan(request)
    except HarvesterUnavailableError as exc:
        raise _PhaseUnavailable(str(exc), inventory=inventory) from exc
    if result.stats.files_read == 0:
        raise _PhaseUnavailable(
            "no candidate csvlog file could be read; check filesystem permissions "
            "for the collector account (see docs/access-best-practices.md)",
            inventory=inventory,
        )
    return result


def _select_source(collection_mode: str, log_directory: str, ssh: Any) -> LogScanSource:
    if collection_mode == "local":
        return LocalLogSource(log_directory)
    if collection_mode == "remote":
        if ssh is None:
            raise _PhaseUnavailable("remote log collection needs the SSH transport")
        return BashHarvesterSource(ssh)
    raise _PhaseUnavailable("server log collection requires local or remote (SSH) collection mode")


async def _database_encodings(conn: Any) -> dict[str, str]:
    try:
        rows = await conn.fetch(_ENCODING_SQL)
    except Exception:  # noqa: BLE001 - encoding map is best-effort
        return {}
    return {
        str(row["datname"]): _PG_TO_PYTHON_ENCODING.get(str(row["encoding"]), "utf-8")
        for row in rows
    }


def _build_window(
    result: ScanResult,
    *,
    depth_minutes: int,
    server_version_num: int,
    window_from: str,
    window_to: str,
    locale_supported: bool,
    encodings: dict[str, str],
    file_versions: dict[str, int] | None = None,
    clock: LogClock | None = None,
    anchor_ts: str | None = None,
) -> LogWindow:
    stats = result.stats
    window_from_dt = parse_timestamp(window_from)
    window_to_dt = parse_timestamp(window_to)
    # With a known clock and an anchor record (logs mode) the window is an
    # absolute interval: wall-clock arithmetic breaks across a DST transition.
    anchor_abs = None
    if clock is not None and clock.known and anchor_ts and window_to_dt is not None:
        anchor_abs = clock.to_absolute(window_to_dt, zone_suffix(anchor_ts))
    from_abs = anchor_abs - timedelta(minutes=depth_minutes) if anchor_abs else None
    records: list[LogRecord] = []
    parse_errors = 0
    versions = file_versions or {}
    for series in result.series:
        # A directory may mix layouts (logs kept across a major upgrade): the
        # layout detected from each file's head selects its parser fork.
        record = _record_from_series(
            series, versions.get(series.file, server_version_num), encodings, clock
        )
        if record is None:
            parse_errors += 1
            continue
        if anchor_abs is not None and from_abs is not None and clock is not None:
            first_abs = clock.to_absolute(record.log_time, zone_suffix(series.first_ts))
            last_abs = clock.to_absolute(record.last_time, zone_suffix(series.last_ts))
            if first_abs is None or last_abs is None:
                continue
            if last_abs < from_abs or first_abs > anchor_abs:
                continue
        elif window_from_dt is not None and record.last_time < window_from_dt:
            continue
        elif window_to_dt is not None and record.log_time > window_to_dt:
            continue  # written after the server-side T0 (growing active file)
        records.append(record)
    if parse_errors:
        stats.truncation_reasons.add(REASON_PARSE_ERRORS)
        stats.dropped_lines += parse_errors
    # Any loss — dropped matches, unreadable or vanished files, parse errors —
    # forfeits completeness: absence of events must never be overclaimed.
    ranking_complete = (
        not stats.truncation_reasons
        and stats.files_vanished == 0
        and stats.files_unreadable == 0
        and stats.dropped_lines == 0
    )
    if not ranking_complete:
        # With any global loss every count is only a lower bound: the lost
        # region could have held more occurrences of any series.
        records = [replace(record, count_complete=False) for record in records]
    # Order on absolute time when offsets are known: after a fall-back the
    # wall clock runs backwards for an hour.
    records.sort(
        key=lambda record: (
            record.log_time - timedelta(seconds=record.utc_offset_seconds or 0),
            record.last_time,
        )
    )
    merged = list(
        merge_client_series(
            records,
            gap_seconds=SERIES_GAP_SECONDS,
            merge=_merge_records,
            can_merge=_can_merge_client_records,
        )
    )
    truncated = bool(stats.truncation_reasons)
    coverage = LogCoverage(
        requested_minutes=depth_minutes,
        requested_from=window_from,
        requested_to=window_to,
        covered_from=result.covered_from_ts,
        covered_to=result.covered_to_ts or window_to,
        files_seen=stats.files_seen,
        files_read=stats.files_read,
        files_vanished=stats.files_vanished,
        files_unreadable=stats.files_unreadable,
        scanned_bytes=stats.scanned_bytes,
        matched_lines=stats.matched_lines,
        parsed_records=len(records),
        dropped_lines=stats.dropped_lines,
        window_truncated=truncated,
        truncation_reasons=tuple(sorted(stats.truncation_reasons)),
        ranking_complete=ranking_complete,
        locale_supported=locale_supported,
    )
    return LogWindow(records=tuple(merged), coverage=coverage)


def _record_from_series(
    series: RawSeries,
    server_version_num: int,
    encodings: dict[str, str],
    clock: LogClock | None = None,
) -> LogRecord | None:
    parsed = parse_record(series.raw_record, server_version_num=server_version_num)
    if parsed is None or parsed.log_time is None:
        return None
    encoding = encodings.get(parsed.database_name or "", "utf-8")
    if encoding != "utf-8":
        reparsed = parse_record(
            series.raw_record, server_version_num=server_version_num, encoding=encoding
        )
        if reparsed is not None and reparsed.log_time is not None:
            parsed = reparsed
    raw_message = parsed.message or ""
    auto_explain_plan = parse_auto_explain(
        raw_message,
        complete=not (parsed.partial or series.raw_truncated),
    )
    message = sanitize_text(raw_message)
    # detail is internal evidence, already bounded by ScanRequest.raw_record_cap.
    # Keep it intact so item parsers can reach structured suffixes beyond the
    # display-oriented LINE_CAP used for messages.
    detail = sanitize_text(parsed.detail) if parsed.detail else None
    query = sanitize_text(parsed.query) if parsed.query else None
    query_truncated = bool(query and len(query) > QUERY_TEXT_CAP)
    if not query and auto_explain_plan is not None:
        query = auto_explain_plan.query_text
        query_truncated = auto_explain_plan.query_truncated
    if not query:
        duration_query = re.match(
            r"^duration:\s*\d+(?:\.\d+)?\s*ms\s+"
            r"(?:statement|(?:execute|parse|bind)\s+[^:]+):\s*(.*)\Z",
            message, re.DOTALL,
        )
        if duration_query:
            query = duration_query.group(1)
            query_truncated = len(query) > QUERY_TEXT_CAP
    if query:
        query = query[:QUERY_TEXT_CAP]
    context = sanitize_text(parsed.context)[:LINE_CAP] if parsed.context else None
    application_name = (
        sanitize_text(parsed.application_name)[:256] if parsed.application_name else None
    )
    last_time = parse_timestamp(series.last_ts) or parsed.log_time
    utc_offset = (
        clock.offset_for(parsed.log_time, zone_suffix(series.first_ts))
        if clock is not None and clock.known
        else None
    )
    return LogRecord(
        log_time=parsed.log_time,
        last_time=last_time,
        utc_offset_seconds=utc_offset,
        repeat_count=series.count,
        severity=parsed.severity or "UNKNOWN",
        sql_state=parsed.sql_state,
        message=message[:LINE_CAP],
        user_name=parsed.user_name,
        database_name=parsed.database_name,
        process_id=parsed.process_id,
        connection_from=parsed.connection_from,
        backend_type=parsed.backend_type,
        query_id=parsed.query_id,
        partial=parsed.partial or series.raw_truncated,
        count_complete=True,
        encoding_degraded=parsed.encoding_degraded,
        fingerprint=fingerprint(message),
        detail=detail,
        auto_explain_plan=auto_explain_plan,
        session_id=parsed.session_id[:128] if parsed.session_id else None,
        session_line_num=parsed.session_line_num,
        command_tag=parsed.command_tag[:128] if parsed.command_tag else None,
        session_start_time=parsed.session_start_time,
        transaction_id=parsed.transaction_id,
        application_name=application_name,
        query=query,
        query_truncated=query_truncated,
        context=context,
        message_full=message,
    )


def _merge_records(head: LogRecord, nxt: LogRecord) -> LogRecord:
    return replace(
        head,
        last_time=max(head.last_time, nxt.last_time),
        repeat_count=head.repeat_count + nxt.repeat_count,
        partial=head.partial or nxt.partial,
        query_truncated=head.query_truncated or nxt.query_truncated,
        count_complete=head.count_complete and nxt.count_complete,
        encoding_degraded=head.encoding_degraded or nxt.encoding_degraded,
    )


_SERIES_EVIDENCE_FIELDS = (
    "message", "message_full", "detail", "context", "query", "query_id",
    "process_id", "connection_from", "application_name", "backend_type",
    "session_id", "session_start_time", "command_tag", "transaction_id",
    "utc_offset_seconds",
)


def _can_merge_client_records(head: LogRecord, nxt: LogRecord) -> bool:
    """Collapse only repeated evidence, keeping chart timestamps individual.

    Fingerprints normalize numbers for top-error grouping. Event items need
    the original metrics, identities and DETAIL, so equality of fingerprints
    is insufficient here. The first session line number locates a repeated
    series; timestamps, counts and completeness flags are merged separately.
    """
    if head.partial or nxt.partial or head.query_truncated or nxt.query_truncated:
        return False
    if any(getattr(head, field) != getattr(nxt, field) for field in _SERIES_EVIDENCE_FIELDS):
        return False
    preserve_event_time = (
        "57014",
        "55P03",
        "57P01",
    )
    return not (
        head.message.startswith(("duration:", "temporary file:", "invalid record length"))
        or nxt.message.startswith(("duration:", "temporary file:", "invalid record length"))
        or head.auto_explain_plan is not None
        or nxt.auto_explain_plan is not None
        or head.sql_state in preserve_event_time
        or nxt.sql_state in preserve_event_time
        or "conflict with recovery" in head.message.lower()
        or "conflict with recovery" in nxt.message.lower()
        or "unexpected EOF on client connection with an open transaction" in head.message
        or "unexpected EOF on client connection with an open transaction" in nxt.message
        or head.message.startswith(("could not send data to client", "could not receive data from client",
                                    "connection to client lost"))
        or nxt.message.startswith(("could not send data to client", "could not receive data from client",
                                   "connection to client lost"))
        or head.message.startswith("background worker")
        or nxt.message.startswith("background worker")
        or _LOCK_WAIT_EVENT_RE.match(head.message)
        or _LOCK_WAIT_EVENT_RE.match(nxt.message)
    )
