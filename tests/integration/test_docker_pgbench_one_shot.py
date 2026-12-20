from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import uuid

import asyncpg
import asyncssh
import pytest

from pg_diag.content_loader import load_content
from pg_diag.metric_engine import build_table_result
from pg_diag.planner import build_plan
from pg_diag.runtime_config import ONE_SHOT_MODE, REMOTE_COLLECTION_MODE, SNAPSHOTS_MODE
from pg_diag.versioning import select_query_variant


ENABLE_ENV = "PG_DIAG_DOCKER_INTEGRATION"
VERSIONS_ENV = "PG_DIAG_DOCKER_VERSIONS"
TRUE_VALUES = {"1", "true", "yes", "on"}
SUPPORTED_MAJORS = (10, 11, 12, 13, 14, 15, 16, 17, 18, 19)
REPO_ROOT = Path(__file__).resolve().parents[2]
CONTENT_PATH = REPO_ROOT / "src" / "pg_diag" / "content"
DOCKER_CONTEXT = Path(__file__).resolve().parent / "docker"


def docker_available() -> bool:
    return shutil.which("docker") is not None


def configured_postgres_majors() -> tuple[int, ...]:
    raw = os.environ.get(VERSIONS_ENV, ",".join(str(version) for version in SUPPORTED_MAJORS))
    try:
        majors = tuple(int(entry.strip()) for entry in raw.split(",") if entry.strip())
    except ValueError as exc:
        raise ValueError(f"{VERSIONS_ENV} must contain comma-separated PostgreSQL majors") from exc
    if not majors:
        raise ValueError(f"{VERSIONS_ENV} must select at least one PostgreSQL major")
    unsupported = sorted(set(majors).difference(SUPPORTED_MAJORS))
    if unsupported:
        raise ValueError(
            f"{VERSIONS_ENV} supports only PostgreSQL 10-19; unknown: "
            + ", ".join(str(version) for version in unsupported)
        )
    if len(set(majors)) != len(majors):
        raise ValueError(f"{VERSIONS_ENV} contains a duplicate PostgreSQL major")
    return majors


POSTGRES_MAJORS = configured_postgres_majors()

pytestmark = [
    pytest.mark.skipif(
        os.environ.get(ENABLE_ENV, "").lower() not in TRUE_VALUES,
        reason=f"set {ENABLE_ENV}=1 to run Docker PostgreSQL integration tests",
    ),
    pytest.mark.skipif(not docker_available(), reason="docker CLI is not installed"),
]


@dataclass(frozen=True)
class PreparedPostgres:
    major: int
    container_name: str
    host: str
    user: str
    password: str
    database: str
    ssh_user: str
    ssh_key: Path
    ssh_known_hosts: Path


def run(
    cmd: list[str],
    *,
    timeout: int = 60,
    check: bool = True,
    **kwargs: object,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
        **kwargs,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"command failed: {' '.join(cmd)}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def wait_for_postgres(container_name: str) -> None:
    deadline = time.time() + 90
    last_stderr = ""
    while time.time() < deadline:
        proc = run(
            [
                "docker",
                "exec",
                container_name,
                # The entrypoint also starts a socket-only server during initdb.
                # Wait until the final server accepts TCP before creating extensions.
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "postgres",
                "-d",
                "postgres",
            ],
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            return
        last_stderr = proc.stderr
        time.sleep(1)
    raise AssertionError(f"PostgreSQL did not become ready\nlast stderr:\n{last_stderr}")


def wait_for_tcp(host: str, port: int) -> None:
    deadline = time.time() + 30
    last_error: OSError | None = None
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.25)
    raise AssertionError(f"TCP endpoint {host}:{port} did not become ready: {last_error}")


def start_ssh(container_name: str, host: str) -> None:
    run(["docker", "exec", container_name, "install", "-d", "-m", "0755", "/run/sshd"])
    # -A creates missing keys only; pinned host keys survive a container restart.
    run(["docker", "exec", container_name, "ssh-keygen", "-A"])
    run(["docker", "exec", container_name, "/usr/sbin/sshd", "-t"])
    run(["docker", "exec", container_name, "/usr/sbin/sshd"])
    wait_for_tcp(host, 22)


def restart_postgres(cluster: PreparedPostgres) -> None:
    run(["docker", "restart", cluster.container_name])
    wait_for_postgres(cluster.container_name)
    # The postgres image entrypoint starts PostgreSQL only. sshd was launched
    # through docker exec, so it must be restored before reusing this fixture.
    start_ssh(cluster.container_name, cluster.host)


def build_integration_image(major: int) -> str:
    image_tag = f"{major}-bullseye" if major == 10 else f"{major}-bookworm"
    dockerfile = DOCKER_CONTEXT / "Dockerfile"
    digest = sha256()
    digest.update(dockerfile.read_bytes())
    digest.update(b"\0")
    digest.update(str(major).encode("ascii"))
    digest.update(b"\0")
    digest.update(image_tag.encode("ascii"))
    image = f"pg-diag-integration-pg{major}:sha-{digest.hexdigest()[:16]}"
    force_build = os.environ.get("PG_DIAG_DOCKER_PULL", "").lower() in TRUE_VALUES
    if not force_build:
        inspected = run(["docker", "image", "inspect", image], check=False)
        if inspected.returncode == 0:
            return image
    command = [
        "docker",
        "build",
        "--build-arg",
        f"PG_MAJOR={major}",
        "--build-arg",
        f"PG_IMAGE_TAG={image_tag}",
        "--tag",
        image,
        str(DOCKER_CONTEXT),
    ]
    if force_build:
        command.insert(2, "--pull")
    run(command, timeout=900)
    return image


def container_ip(container_name: str) -> str:
    proc = run(
        [
            "docker",
            "inspect",
            "--format",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
            container_name,
        ]
    )
    address = proc.stdout.strip()
    if not address:
        raise AssertionError(f"Docker did not assign an IPv4 address to {container_name}")
    return address


def psql(container_name: str, sql: str) -> subprocess.CompletedProcess[str]:
    return run(
        [
            "docker",
            "exec",
            container_name,
            "psql",
            "--set",
            "ON_ERROR_STOP=1",
            "--tuples-only",
            "--no-align",
            "--username",
            "postgres",
            "--dbname",
            "postgres",
            "--command",
            sql,
        ],
        timeout=60,
    )


def assert_legacy_host_tool_versions(cluster: PreparedPostgres) -> None:
    if cluster.major != 10:
        return
    versions = run(
        [
            "docker",
            "exec",
            cluster.container_name,
            "dpkg-query",
            "--show",
            "--showformat=${Package}=${Version}\\n",
            "lshw",
            "sysstat",
        ]
    ).stdout.splitlines()
    assert any(entry.startswith("lshw=02.18.") for entry in versions), versions
    assert any(entry.startswith("sysstat=12.5.") for entry in versions), versions


def prepare_postgres_extensions(container_name: str) -> None:
    preloads = {
        entry.strip()
        for entry in psql(container_name, "show shared_preload_libraries").stdout.split(",")
        if entry.strip()
    }
    assert {"pg_stat_statements", "pg_wait_sampling"} <= preloads

    for extension in ("pg_stat_statements", "pg_wait_sampling", "pg_buffercache"):
        psql(container_name, f"create extension if not exists {extension}")

    installed = {
        line.strip()
        for line in psql(
            container_name,
            "select extname from pg_extension order by extname",
        ).stdout.splitlines()
        if line.strip()
    }
    assert {"pg_stat_statements", "pg_wait_sampling", "pg_buffercache"} <= installed


def prepare_ssh(
    container_name: str,
    host: str,
    ssh_directory: Path,
) -> tuple[Path, Path]:
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    private_key = ssh_directory / "id_ed25519"
    private_key.write_bytes(client_key.export_private_key())
    private_key.chmod(0o600)
    public_key = client_key.export_public_key().decode("utf-8").strip() + "\n"

    run(["docker", "exec", container_name, "install", "-d", "-m", "0700", "/root/.ssh"])
    run(
        ["docker", "exec", "--interactive", container_name, "tee", "/root/.ssh/authorized_keys"],
        input=public_key,
    )
    run(
        [
            "docker",
            "exec",
            container_name,
            "chmod",
            "0600",
            "/root/.ssh/authorized_keys",
        ]
    )
    start_ssh(container_name, host)

    host_key = run(
        [
            "docker",
            "exec",
            container_name,
            "cat",
            "/etc/ssh/ssh_host_ed25519_key.pub",
        ]
    ).stdout.split()
    assert len(host_key) >= 2
    known_hosts = ssh_directory / "known_hosts"
    known_hosts.write_text(f"{host} {host_key[0]} {host_key[1]}\n", encoding="utf-8")
    known_hosts.chmod(0o600)
    return private_key, known_hosts


@pytest.fixture(scope="module", params=POSTGRES_MAJORS, ids=lambda major: f"pg{major}")
def prepared_postgres(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> PreparedPostgres:
    major = int(request.param)
    image = build_integration_image(major)
    container_name = f"pg-diag-it-pg{major}-{uuid.uuid4().hex[:10]}"
    password = "pg_diag_pw"

    postgres_options = [
        "docker",
        "run",
        "--name",
        container_name,
        "--network",
        container_name,
        "--init",
        "--shm-size",
        "256m",
        "--cap-add",
        "SYS_PTRACE",
        "--env",
        f"POSTGRES_PASSWORD={password}",
        "--detach",
        image,
        "postgres",
        "-c",
        "shared_preload_libraries=pg_stat_statements,pg_wait_sampling",
        "-c",
        "pg_stat_statements.track=all",
        "-c",
        "track_io_timing=on",
    ]
    if major >= 14:
        postgres_options.extend(["-c", "compute_query_id=on"])
    # Isolate the fixture so other containers cannot take the pinned SSH
    # address while PostgreSQL is restarting.
    run(["docker", "network", "create", "--internal", container_name])
    try:
        run(postgres_options, timeout=120)
        wait_for_postgres(container_name)
        prepare_postgres_extensions(container_name)
        run(
            [
                "docker",
                "exec",
                container_name,
                "pgbench",
                "--username",
                "postgres",
                "--initialize",
                "--scale",
                "1",
                "postgres",
            ],
            timeout=120,
        )
        host = container_ip(container_name)
        ssh_directory = tmp_path_factory.mktemp(f"pg{major}-ssh")
        ssh_key, known_hosts = prepare_ssh(container_name, host, ssh_directory)
        yield PreparedPostgres(
            major=major,
            container_name=container_name,
            host=host,
            user="postgres",
            password=password,
            database="postgres",
            ssh_user="root",
            ssh_key=ssh_key,
            ssh_known_hosts=known_hosts,
        )
    finally:
        run(["docker", "rm", "--force", "--volumes", container_name], timeout=60, check=False)
        run(["docker", "network", "rm", container_name], timeout=60)


def start_pgbench_load(cluster: PreparedPostgres) -> None:
    run(
        [
            "docker",
            "exec",
            "--detach",
            cluster.container_name,
            "pgbench",
            "--username",
            cluster.user,
            "--client",
            "2",
            "--jobs",
            "2",
            "--time",
            "180",
            cluster.database,
        ]
    )
    time.sleep(1)


def stop_pgbench_load(cluster: PreparedPostgres) -> None:
    run(
        ["docker", "exec", cluster.container_name, "pkill", "-TERM", "-x", "pgbench"],
        check=False,
    )


def report_error_summary(report_path: Path) -> str:
    if not report_path.is_file():
        return "report.json was not written"
    artifact = json.loads(report_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    for item_id, item in (artifact.get("items") or {}).items():
        if item.get("collection_status") == "error":
            errors.append(f"{item_id}: {item.get('reason')}")
    for index, snapshot in enumerate(artifact.get("snapshots") or []):
        for item_id, item in (snapshot.get("items") or {}).items():
            if item.get("collection_status") == "error":
                errors.append(f"snapshot[{index}] {item_id}: {item.get('reason')}")
    return "\n".join(errors) if errors else "no item errors found in written report"


def collect_report(
    cluster: PreparedPostgres,
    mode: str,
    out_dir: Path,
) -> tuple[dict[str, object], str]:
    command = [
        sys.executable,
        str(Path(__file__).resolve().parent / "_run_pg_diag.py"),
        mode,
        "--content",
        str(CONTENT_PATH),
        "--host",
        "127.0.0.1",
        "--port",
        "5432",
        "--database",
        cluster.database,
        "--user",
        cluster.user,
        "--password",
        cluster.password,
        "--collection-mode",
        REMOTE_COLLECTION_MODE,
        "--ssh-host",
        cluster.host,
        "--ssh-user",
        cluster.ssh_user,
        "--ssh-key",
        str(cluster.ssh_key),
        "--ssh-known-hosts",
        str(cluster.ssh_known_hosts),
        "--out",
        str(out_dir),
    ]
    if mode == SNAPSHOTS_MODE:
        command.extend(
            [
                "--duration-seconds",
                "5",
                "--interval-seconds",
                "5",
            ]
        )

    start_pgbench_load(cluster)
    try:
        proc = run(command, timeout=480, check=False, cwd=REPO_ROOT)
    finally:
        stop_pgbench_load(cluster)

    report_path = out_dir / "report.json"
    assert proc.returncode == 0, (
        f"PostgreSQL {cluster.major} {mode} failed\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}\n"
        f"item errors:\n{report_error_summary(report_path)}"
    )
    assert report_path.is_file()
    assert (out_dir / "report.html").is_file()
    report_log = out_dir / "report.log"
    assert report_log.is_file()
    return (
        json.loads(report_path.read_text(encoding="utf-8")),
        report_log.read_text(encoding="utf-8"),
    )


def assert_no_collection_errors(artifact: dict[str, object]) -> None:
    errors: list[tuple[str, object]] = []
    for item_id, item in (artifact.get("items") or {}).items():
        if item.get("collection_status") == "error":
            errors.append((item_id, item.get("reason")))
    for index, snapshot in enumerate(artifact.get("snapshots") or []):
        for item_id, item in (snapshot.get("items") or {}).items():
            if item.get("collection_status") == "error":
                errors.append((f"snapshot[{index}] {item_id}", item.get("reason")))
    assert errors == []


def assert_no_sampler_errors(artifact: dict[str, object]) -> None:
    errors = [
        diagnostic
        for diagnostic in artifact.get("diagnostics") or []
        if diagnostic.get("code") == "sampler_provider"
    ]
    assert errors == []


def assert_remote_host_items_ran(
    artifact: dict[str, object],
    report_log: str,
    mode: str,
) -> None:
    server_version_num = int(artifact["runtime"]["server_version_num"])
    content = load_content(CONTENT_PATH)
    plan = build_plan(
        content,
        server_version_num,
        mode=mode,
        collection_mode=REMOTE_COLLECTION_MODE,
    )
    expected = {
        item.item_id
        for item in plan.items
        if item.status == "planned" and item.source_kind in {"script", "python"}
    }
    actual = artifact.get("items") or {}
    missing = sorted(
        item_id
        for item_id in expected.difference(actual)
        if f"SKIP item={item_id} " not in report_log
        and f"ITEM item={item_id} " not in report_log
    )
    assert missing == []
    not_executed = sorted(
        item_id
        for item_id in expected.intersection(actual)
        if actual[item_id].get("collection_status") in {"error", "skipped"}
    )
    assert not_executed == []


def assert_items_ran(artifact: dict[str, object], item_ids: set[str]) -> None:
    items = artifact.get("items") or {}
    missing = sorted(item_ids.difference(items))
    assert missing == []
    failed = sorted(
        item_id
        for item_id in item_ids
        if items[item_id].get("collection_status") in {"error", "skipped", "unsupported"}
    )
    assert failed == []


def _psql_json_values(container_name: str, sql: str) -> list:
    # stdin returns every result on older psql versions too; -c only returns
    # the final result of a multi-statement command on PostgreSQL <= 14.
    proc = run(["docker", "exec", "--interactive", container_name, "psql", "-XqAt",
                "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres"], input=sql)
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize("query_name", [
    "grant_option_holders", "rls_table_privilege_mismatch", "direct_user_grants",
    "excessive_dml_privileges", "unused_privileged_grants", "object_acl_drift",
])
def test_security_checks_include_unanalyzed_tables(
    prepared_postgres: PreparedPostgres, query_name: str, populated: bool,
) -> None:
    query = (CONTENT_PATH / f"queries/security/{query_name}.sql").read_text().rstrip(";\n")
    insert = "insert into diag_acl_review.docs values (1);" if populated else ""
    sql = f"""
        begin;
        create role diag_acl_reader login;
        create schema diag_acl_review;
        create table diag_acl_review.docs(id integer);
        create table diag_acl_review.baseline(id integer);
        {insert}
        alter table diag_acl_review.docs enable row level security;
        grant all on diag_acl_review.docs to diag_acl_reader with grant option;
        select json_build_object('relpages', relpages) from pg_class
          where oid = 'diag_acl_review.docs'::regclass;
        select coalesce(jsonb_agg(q), '[]'::jsonb) from ({query}) q;
        rollback;
    """
    stats, rows = _psql_json_values(prepared_postgres.container_name, sql)
    assert stats["relpages"] == 0
    if query_name == "object_acl_drift":
        assert any(row.get("schema_name") == "diag_acl_review"
                   and "docs" in row.get("sample_objects", "") for row in rows)
    else:
        assert any("docs" in row.values() and "diag_acl_reader" in row.values() for row in rows)


def test_table_scan_delta_keeps_tables_without_indexes(prepared_postgres: PreparedPostgres) -> None:
    content = load_content(CONTENT_PATH)
    metric = content.metrics["objects.table_scan_delta"]
    source = content.queries[metric["source_query"]]
    variant = select_query_variant(source["title"], source, prepared_postgres.major * 10000).variant
    query = (CONTENT_PATH / "queries" / variant["sql_file"]).read_text().rstrip(";\n")
    sql = f"""
        begin;
        create table diag_scan_review(id integer);
        select row_to_json(q) from ({query}) q where relname = 'diag_scan_review';
        rollback;
    """
    [row] = _psql_json_values(prepared_postgres.container_name, sql)
    assert row["idx_scan"] == 0
    assert row["idx_tup_fetch"] == 0
    semantics = variant["semantic_columns"]
    result = build_table_result(metric, [
        {"timestamp": "2026-09-05T00:00:00Z", "rows": [{**row, "snapshot_time": "2026-09-05T00:00:00Z"}]},
        {"timestamp": "2026-09-05T00:00:10Z", "rows": [{
            **row, "snapshot_time": "2026-09-05T00:00:10Z", "seq_scan": row["seq_scan"] + 3,
            "seq_tup_read": row["seq_tup_read"] + 300,
        }]},
    ], semantics)
    assert result["interval_coverage"]["invalid"] == 0
    values = dict(zip((c["name"] for c in result["columns"]), result["rows"][0]))
    assert values["seq_scan_delta"] == 3
    assert values["seq_tup_read_delta"] == 300
    assert values["seq_scans_per_sec"] == 0.3


def test_container_restart_preserves_ssh_identity(prepared_postgres: PreparedPostgres) -> None:
    async def check_ssh() -> None:
        async with asyncssh.connect(
            prepared_postgres.host,
            username=prepared_postgres.ssh_user,
            client_keys=[str(prepared_postgres.ssh_key)],
            known_hosts=str(prepared_postgres.ssh_known_hosts),
            connect_timeout=10,
        ) as connection:
            await connection.run("pg_isready -U postgres -d postgres", check=True)

    asyncio.run(check_ssh())
    restart_postgres(prepared_postgres)
    # Reconnect using the original client key and pinned server identity.
    asyncio.run(check_ssh())


def test_logical_slot_delta_excludes_lost_slots(prepared_postgres: PreparedPostgres) -> None:
    if prepared_postgres.major < 14:
        pytest.skip("logical slot statistics require PostgreSQL 14+")
    name = prepared_postgres.container_name
    psql(name, "alter system set wal_level = logical")
    psql(name, "alter system set max_slot_wal_keep_size = 0")
    restart_postgres(prepared_postgres)
    try:
        psql(name, "select pg_create_logical_replication_slot('diag_lost_review', 'test_decoding')")
        query = (CONTENT_PATH / "queries/metrics/logical_decoding_slot_delta.sql").read_text().rstrip(";\n")
        read = f"select coalesce(jsonb_agg(q), '[]'::jsonb) from ({query}) q;"
        [healthy] = _psql_json_values(name, read)
        assert any(row["slot_name"] == "diag_lost_review" for row in healthy)
        for _ in range(2):
            psql(name, "select pg_switch_wal()")
            psql(name, "checkpoint")
        assert psql(name, "select wal_status from pg_replication_slots where slot_name = 'diag_lost_review'").stdout.strip() == "lost"
        [lost] = _psql_json_values(name, read)
        assert not any(row["slot_name"] == "diag_lost_review" for row in lost)
    finally:
        psql(name, "select pg_drop_replication_slot(slot_name) from pg_replication_slots where slot_name = 'diag_lost_review'")
        psql(name, "alter system reset max_slot_wal_keep_size")
        psql(name, "alter system reset wal_level")
        restart_postgres(prepared_postgres)


def test_remote_one_shot_runs_all_applicable_items(
    prepared_postgres: PreparedPostgres,
    tmp_path: Path,
) -> None:
    assert_legacy_host_tool_versions(prepared_postgres)
    artifact, report_log = collect_report(
        prepared_postgres,
        ONE_SHOT_MODE,
        tmp_path / f"pg{prepared_postgres.major}-one-shot-remote",
    )

    assert int(artifact["runtime"]["server_version_num"]) // 10000 == prepared_postgres.major
    assert_no_collection_errors(artifact)
    assert_remote_host_items_ran(artifact, report_log, ONE_SHOT_MODE)
    required_items = {
        "activity_locks.pg_wait_sampling_capabilities",
        "activity_locks.pg_wait_sampling_profile",
        "sql_workload.pg_stat_statements_capabilities",
        "sql_workload.top_sql_by_total_time",
        "sql_workload.top_sql_by_mean_time",
        "sql_workload.top_sql_by_calls",
        "sql_workload.top_sql_by_shared_io",
        "sql_workload.top_sql_by_temp_io",
    }
    if prepared_postgres.major >= 13:
        required_items.add("sql_workload.top_sql_by_wal")
    if prepared_postgres.major >= 19:
        required_items.add("activity_locks.lock_statistics")
    assert_items_ran(artifact, required_items)


def test_remote_snapshots_runs_all_items_and_collection_scopes(
    prepared_postgres: PreparedPostgres,
    tmp_path: Path,
) -> None:
    artifact, report_log = collect_report(
        prepared_postgres,
        SNAPSHOTS_MODE,
        tmp_path / f"pg{prepared_postgres.major}-snapshots-remote",
    )

    assert int(artifact["runtime"]["server_version_num"]) // 10000 == prepared_postgres.major
    assert len(artifact["snapshots"]) == 2
    assert_no_collection_errors(artifact)
    assert_no_sampler_errors(artifact)
    assert_remote_host_items_ran(artifact, report_log, SNAPSHOTS_MODE)
    required_items = {
        "activity_locks.wait_event_sample_profile",
        "activity_locks.pg_wait_sampling_capabilities",
        "activity_locks.pg_wait_sampling_profile",
        "snapshot_charts_db.buffer_allocation_rate",
        "snapshot_charts_db.buffer_writes_by_process",
        "snapshot_charts_db.checkpoint_trigger_events",
        "snapshot_charts_db.checkpoint_write_sync_time_delta",
        "snapshot_charts_db.writer_pressure_events",
        "snapshot_charts_os.os_disk_read_throughput",
        "snapshot_charts_os.os_disk_write_throughput",
        "snapshot_charts_os.os_disk_iops",
        "snapshot_charts_os.os_disk_utilization",
        "snapshot_charts_os.os_disk_latency",
        "sql_workload.pg_stat_statements_capabilities",
        "snapshot_delta_workload.sql_time_delta",
        "snapshot_delta_workload.sql_io_delta",
        "snapshot_delta_workload.sql_temp_io_delta",
    }
    if prepared_postgres.major >= 13:
        required_items.update(
            {
                "snapshot_delta_workload.sql_wal_delta",
                "snapshot_delta_workload.sql_planning_delta",
            }
        )
    if prepared_postgres.major >= 17:
        required_items.add("snapshot_charts_db.restartpoint_events")
    if prepared_postgres.major >= 19:
        required_items.update({
            "activity_locks.lock_statistics",
            "snapshot_delta_workload.lock_waits_delta",
            "snapshot_charts_db.lock_wait_time_rate",
        })
    if prepared_postgres.major >= 14:
        wal = artifact["items"]["snapshot_delta_workload.wal_activity_delta"]["result"]
        unsupported = wal.get("column_statuses", {})
        assert ("wal_fpi_pct" in unsupported) == (prepared_postgres.major < 19)
        assert any(c["name"] == "wal_fpi_pct" for c in wal["columns"])
    assert_items_ran(artifact, required_items)


def _selected_sql(content, query_id: str, major: int) -> str:
    variant = select_query_variant(query_id, content.queries[query_id], major * 10000).variant
    return (CONTENT_PATH / "queries" / variant["sql_file"]).read_text(encoding="utf-8").rstrip(";\n")


def test_pg19_reset_is_local_even_when_the_counter_regrows(prepared_postgres: PreparedPostgres) -> None:
    if prepared_postgres.major < 19:
        pytest.skip("object reset timestamps require PostgreSQL 19+")
    content = load_content(CONTENT_PATH)
    query = _selected_sql(content, "metrics.objects_table_dml_delta", prepared_postgres.major)
    scan = _selected_sql(content, "metrics.objects_table_scan_delta", prepared_postgres.major)
    read = f"select jsonb_agg(q order by relname) from ({query}) q where relname in ('diag_a', 'diag_b');"
    index_epoch = f"select to_json(counter_epoch) from ({scan}) q where relname = 'diag_a';"
    before, after, index_before, index_after, global_reset = _psql_json_values(
        prepared_postgres.container_name,
        f"""
        create table diag_a(id integer primary key);
        create table diag_b(id integer);
        insert into diag_a select generate_series(1,100);
        insert into diag_b values (1);
        do $$begin perform pg_stat_force_next_flush(); end$$;
        {read}
        do $$begin perform pg_stat_reset_single_table_counters('diag_a'::regclass); end$$;
        insert into diag_a select generate_series(101,300);
        insert into diag_b values (2);
        do $$begin perform pg_stat_force_next_flush(); end$$;
        {read}
        {index_epoch}
        do $$begin perform pg_stat_reset_single_table_counters('diag_a_pkey'::regclass); end$$;
        {index_epoch}
        do $$begin perform pg_stat_reset(); end$$;
        {read}
        drop table diag_a, diag_b;
        """,
    )
    assert [r["n_tup_ins"] for r in before] == [100, 1]
    assert [r["n_tup_ins"] for r in after] == [200, 2]
    assert index_before != index_after
    assert all(a["counter_epoch"] != b["counter_epoch"] for a, b in zip(after, global_reset))
    metric = content.metrics["objects.table_dml_delta"]
    source = content.queries[metric["source_query"]]
    variant = select_query_variant(metric["source_query"], source, prepared_postgres.major * 10000).variant
    result = build_table_result(metric, [
        {"timestamp": rows[0]["snapshot_time"], "rows": rows} for rows in (before, after)
    ], variant["semantic_columns"])
    assert result["interval_coverage"]["invalid"] == 1
    assert result["interval_coverage"]["comparable"] == 1
    assert len(result["rows"]) == 1 and "diag_b" in result["rows"][0]


def test_pg19_logical_replication(prepared_postgres: PreparedPostgres) -> None:
    cluster = prepared_postgres
    if cluster.major < 19:
        pytest.skip("publication exclusions and sequence synchronization require PostgreSQL 19+")
    content = load_content(CONTENT_PATH)

    async def verify() -> None:
        options = dict(host=cluster.host, user=cluster.user, password=cluster.password)
        pub = await asyncpg.connect(database=cluster.database, **options)
        sub = None

        async def collect(conn, query_id):
            return await conn.fetch(_selected_sql(content, query_id, cluster.major))

        try:
            [version] = await collect(pub, "cluster.version_eol_status")
            if cluster.major == 19:
                assert str(version["eol_date"]) == "2031-11-19"
            await pub.execute("create database diag_subscriber")
            sub = await asyncpg.connect(database="diag_subscriber", **options)
            await pub.execute("""
                create table diag_skip(id int);
                create table diag_root(id int) partition by range(id);
                create table diag_leaf partition of diag_root default;
                create table diag_visible(id int);
                create publication diag_except for all tables except (table diag_skip, diag_root);
                create table diag_data(id serial primary key);
                create publication diag_table for table diag_data;
                create publication diag_seq for all sequences;
            """)
            identity = await collect(pub, "replication.publication_replica_identity")
            names = {row["table_name"] for row in identity if row["publication_name"] == "diag_except"}
            assert "diag_visible" in names and not names.intersection({"diag_skip", "diag_leaf"})
            owners = {r["publication_name"]: r for r in await collect(pub, "roles.publication_ownership")}
            assert owners["diag_except"]["sampled_table_count"] == 0
            assert owners["diag_except"]["sampled_excluded_table_count"] == 2
            assert owners["diag_seq"]["all_sequences"] is True
            assert await pub.fetchval("show wal_level") == "replica"
            # Pre-create the slot when publisher and subscriber share a cluster.
            await pub.execute("select pg_create_logical_replication_slot('diag_slot', 'pgoutput')")
            await sub.execute("create table diag_data(id serial primary key)")
            await sub.execute("""
                create subscription diag_sub connection 'host=/var/run/postgresql user=postgres dbname=postgres'
                publication diag_table, diag_seq with (create_slot=false, slot_name='diag_slot')
            """)
            await pub.execute("insert into diag_data default values")
            for _ in range(150):
                if (await sub.fetchval("select count(*) from pg_subscription_rel where srsubstate='r'") == 2
                        and await sub.fetchval("select count(*) from diag_data") == 1):
                    break
                await asyncio.sleep(.1)
            else:
                pytest.fail("table and sequence did not synchronize")
            [sync] = await collect(sub, "replication.subscription_table_sync")
            assert sync["sampled_ready_tables"] == 1 and sync["table_name"] == "diag_data"
            assert sync["apply_worker_running"]
            cap = {row["resource"]: row for row in await collect(pub, "replication.capacity")}
            assert cap["wal_level"]["risk_level"] == "ok"
            assert "effective_wal_level=logical" in cap["wal_level"]["detail"]
            for query_id in ("replication.subscription_workers", "metrics.subscription_errors_delta"):
                assert not await collect(pub, query_id)
                rows = await collect(sub, query_id)
                assert rows and all(r["datname"] == "diag_subscriber" and r["sync_error_count"] == 0 for r in rows)
            # Force an initial-copy error without breaking the existing table.
            await pub.execute("""
                create table diag_bad(id int primary key);
                insert into diag_bad values (1);
                alter publication diag_table add table diag_bad;
            """)
            await sub.execute("create table diag_bad(id int primary key); insert into diag_bad values (1)")
            await sub.execute("alter subscription diag_sub refresh publication")
            for _ in range(150):
                if await sub.fetchval("select sync_table_error_count from pg_stat_subscription_stats") > 0:
                    break
                await asyncio.sleep(.1)
            await sub.execute("alter subscription diag_sub disable")
            workers = await collect(sub, "replication.subscription_workers")
            [delta] = await collect(sub, "metrics.subscription_errors_delta")
            assert workers[0]["sync_table_error_count"] > 0
            assert workers[0]["sync_seq_error_count"] == 0
            assert workers[0]["sync_error_count"] == workers[0]["sync_table_error_count"]
            assert delta["sync_error_count"] == workers[0]["sync_error_count"]
        finally:
            if sub is not None:
                try:
                    await sub.execute("drop subscription if exists diag_sub")
                finally:
                    await sub.close()
            await pub.execute("drop database if exists diag_subscriber")
            await pub.execute("""
                drop publication if exists diag_except, diag_table, diag_seq;
                drop table if exists diag_skip, diag_root, diag_visible, diag_data, diag_bad;
                select pg_drop_replication_slot(slot_name) from pg_replication_slots where slot_name='diag_slot';
            """)
            await pub.close()

    asyncio.run(verify())


def test_pg19_concurrent_repack_uses_separate_slot_capacity(prepared_postgres: PreparedPostgres) -> None:
    cluster = prepared_postgres
    if cluster.major < 19:
        pytest.skip("REPACK requires PostgreSQL 19+")
    content = load_content(CONTENT_PATH)

    async def verify() -> None:
        options = dict(host=cluster.host, user=cluster.user, password=cluster.password, database=cluster.database)
        observer = await asyncpg.connect(**options)
        worker = await asyncpg.connect(**options)
        try:
            await observer.execute("""
                create table diag_repack(id int primary key);
                insert into diag_repack values (1);
                create function diag_pause(int) returns int language plpgsql immutable as $$
                begin
                  perform pg_advisory_xact_lock(931928);
                  return $1;
                end$$;
                create index diag_pause_idx on diag_repack(diag_pause(id));
            """)
            # Pause the index rebuild at a known point without relying on table size.
            await observer.execute("select pg_advisory_lock(931928)")
            task = asyncio.create_task(worker.execute("repack (concurrently) diag_repack", timeout=30))
            try:
                for _ in range(100):
                    if task.done() or await observer.fetchval(
                        "select exists(select from pg_locks where pid=$1 and not granted and locktype='advisory')",
                        worker.get_server_pid(),
                    ):
                        break
                    await asyncio.sleep(.1)
                progress = await observer.fetch(_selected_sql(content, "progress.cluster", cluster.major))
                assert any(row["command"] == "REPACK" and row["relation"] == "diag_repack" for row in progress)
                cap = await observer.fetch(_selected_sql(content, "replication.capacity", cluster.major))
                used = {r["resource"]: r["used_value"] for r in cap}
                assert used["replication_slots"] == 0
                assert used["repack_replication_slots"] == 1
            finally:
                await observer.execute("select pg_advisory_unlock(931928)")
                await task
        finally:
            await worker.close()
            await observer.execute("drop table if exists diag_repack; drop function if exists diag_pause(int)")
            await observer.close()

    asyncio.run(verify())


def test_pg19_monitoring_sources(prepared_postgres: PreparedPostgres) -> None:
    cluster = prepared_postgres
    if cluster.major < 19:
        pytest.skip("server vacuum scores, FPI bytes and lock statistics require PostgreSQL 19")
    content = load_content(CONTENT_PATH)

    async def verify() -> None:
        options = dict(host=cluster.host, user=cluster.user, password=cluster.password)
        db = await asyncpg.connect(database=cluster.database, **options)
        try:
            await db.execute("create database diag_pg19_sources")
        finally:
            await db.close()
        db = await asyncpg.connect(database="diag_pg19_sources", **options)
        blocker = await asyncpg.connect(database="diag_pg19_sources", **options)

        def sql(query_id: str) -> str:
            return _selected_sql(content, query_id, cluster.major)

        try:
            await db.execute("""
                create extension pg_stat_statements version '1.12';
                create table diag_analyze(i integer) with (autovacuum_analyze_threshold=1);
                insert into diag_analyze values (1),(2),(3);
                create table diag_disabled(i integer)
                  with (autovacuum_enabled=false, autovacuum_vacuum_insert_threshold=1);
                insert into diag_disabled values (1),(2),(3);
                select pg_stat_force_next_flush();
            """)
            queue = {r["relname"]: r for r in await db.fetch(sql("vacuum.autovacuum_queue"))}
            analyze = queue["diag_analyze"]
            assert analyze["do_analyze"] and not analyze["do_vacuum"]
            assert analyze["score"] == analyze["analyze_score"] == 3
            assert analyze["pg_diag_internal_severity"] == "ok"
            assert not queue["diag_disabled"]["do_vacuum"]
            assert queue["diag_disabled"]["pg_diag_internal_severity"] == "ok"

            await db.execute("checkpoint")
            before = await db.fetchrow(sql("wal.stat_wal"))
            await db.execute("update diag_analyze set i = i+1; select pg_stat_force_next_flush()")
            after = await db.fetchrow(sql("wal.stat_wal"))
            assert 0 < after["wal_fpi_bytes"] - before["wal_fpi_bytes"] <= (
                after["wal_bytes"] - before["wal_bytes"]
            )
            assert float(after["wal_fpi_pct"]) == pytest.approx(
                float(100 * after["wal_fpi_bytes"] / after["wal_bytes"])
            )

            await db.execute("set deadlock_timeout = '10ms'")
            lock = f"select * from ({sql('locks.lock_statistics')}) q where locktype = 'advisory'"
            original = await db.fetchrow(lock)
            await blocker.execute("select pg_advisory_lock(1933)")
            waiting = asyncio.create_task(db.execute("select pg_advisory_lock(1933)"))
            try:
                for _ in range(100):
                    if await blocker.fetchval(
                        "select exists(select from pg_locks where pid=$1 and not granted)",
                        db.get_server_pid(),
                    ):
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
            finally:
                await blocker.execute("select pg_advisory_unlock(1933)")
                await asyncio.wait_for(waiting, timeout=5)
            await db.execute("select pg_stat_force_next_flush()")
            observed = await db.fetchrow(lock)
            assert observed["waits"] == original["waits"] + 1
            assert observed["wait_time_ms"] - original["wait_time_ms"] >= 10

            capabilities = sql("statements.pg_stat_statements_capabilities")
            top = sql("statements.top_by_total_time")
            delta = sql("metrics.statements_total_time_delta")
            assert await db.fetchval(
                f"select value from ({capabilities}) q where capability='plan_call_counters'"
            ) == "false"
            for query in (top, delta):
                row = await db.fetchrow(query)
                assert row["calls"] > 0
                assert row["generic_plan_calls"] is row["custom_plan_calls"] is None
            await db.execute("""
                alter extension pg_stat_statements update;
                set pg_stat_statements.track_planning=off;
                prepare diag_plan(int) as select count(*) from diag_analyze where i > $1;
                set plan_cache_mode=force_generic_plan;
                execute diag_plan(0);
                execute diag_plan(1);
                set plan_cache_mode=force_custom_plan;
                execute diag_plan(2);
            """)
            assert await db.fetchval(
                f"select value from ({capabilities}) q where capability='plan_call_counters'"
            ) == "true"
            plan = await db.fetchrow(f"select * from ({top}) q where query ilike 'prepare diag_plan%'")
            assert plan["generic_plan_calls"] == 2 and plan["custom_plan_calls"] == 1
            assert float(plan["generic_plan_pct"]) == pytest.approx(200 / 3)
            endpoint = await db.fetchrow(
                f"select * from ({delta}) q where query_id=$1", plan["query_id"]
            )
            assert endpoint["generic_plan_calls"] == 2 and endpoint["custom_plan_calls"] == 1
        finally:
            await blocker.close()
            await db.close()

    asyncio.run(verify())
