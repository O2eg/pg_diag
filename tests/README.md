# Tests

This directory contains unit and integration tests for `pg_diag`.

Web/daemon checks and their optional dependencies are documented in
[Web interface and automatic diagnostics](../docs/web-daemon.md#development-checks).
They cover real subprocess ownership/cancellation, HTTP roles and CSRF, the
browser workflow, and an opt-in temporary local PostgreSQL cluster with lock
triggers, report collection and a short pgbench comparison. Unit CI installs
the web extra, and Python 3.12 CI exercises both report and service interfaces
in Chromium. Release tests also install the web extra; distribution smoke tests
still install the core wheel alone.

For existing JSON/HTML files, use the reusable
[report debugging tools](../tools/report_debug/README.md). They include actual
graph-to-item clicks, exhaustive cause-route checks, animated SVG inspection,
metric and log replay, and updates to only the graph assets of one saved HTML.

## Layout

- `conftest.py` - shared pytest fixtures for the repository root and bundled
  content path.
- `unit/` - fast tests that do not require PostgreSQL, Docker, or network
  access.
- `integration/` - tests that start a real PostgreSQL container and collect a
  report from a loaded database.
- `data/` - reserved for small static fixtures when a test needs file-based
  input.

## Unit Tests

Run all unit tests:

```bash
cd /home/oleg/Desktop/dev/pg_diag
. .venv/bin/activate

PYTHONDONTWRITEBYTECODE=1 python -m pytest -q tests/unit
```

Run one test module:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q tests/unit/test_metric_engine.py
```

Run one test:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/unit/test_content_contract.py::test_content_manifests_are_valid
```

The main unit-test groups are:

- `test_cli.py` - CLI command behavior for validation, report selection by
  item-ID arrays or tag intersections, selection-list output, planning, query
  inspection, and rendering from JSON.
- `test_core_engine.py` - scheduler bounds, collection scopes, compact snapshots, strict artifact
  validation, secure output, Python timeouts, renderer substitution safety,
  metric source statuses, and content path/checksum contracts.
- `test_content_contract.py` - declarative content rules: report references,
  version ranges, collection policy, default sort hints, snapshot promotion, and
  semantic metric references.
- `test_dependency_policy.py` - runtime dependency policy. Keep the dependency
  set small.
- `test_metric_engine.py` - rate, delta, top-N, ratio, chart, and table metric
  calculations from snapshots.
- `test_diagnostic_graph.py` - diagnostic graph contract: `graph.json` tree and
  bindings against the catalog, evaluator names, HTML embedding, and the node
  test suite in `tests/js/` (`node --test tests/js/*.test.js`; skipped without `node`).
  The JS regressions cover critical-child propagation, overlapping log/deadlock
  counts, mixed log event types, idle standby replay age, I/O wait versus CPU
  work, one-point event charts, and explanations reused across graph branches.
  Network tests cover all Network-tagged bindings, per-interface throughput,
  explicit current link speed, error/drop rates and hidden-zero evidence,
  counter resets, client waits, disconnect-source overlap, and the distinction
  between WAL transport and replay/disk delays.
- `test_os_metrics.py` - Linux provider parsing, derived values, and backend
  process window-endpoint rates.
- `test_sampler_runtime.py` - declarative provider dispatch, output/error
  contracts, and enforcement that core modules contain no bundled sampler or
  item implementation names.
- `test_python_executor.py` - trusted content Python source execution and
  source-specific behavior.
- `test_public_output.py` - public artifact shape, column-name cleanup,
  redaction, source text embedding, and item-level error diagnostics.
- `test_render.py` - generated HTML/JS/CSS behavior used by the report UI.
- `test_report_output_paths.py` - one-shot and snapshots output-format selection and JSON/HTML paths,
  secure mirrored progress logs, planner-skipped source suppression, and
  once/endpoints/chart-window execution order selection.
- `test_log_report_limits.py` - seven-day log windows, the soft retained-string memory
  budget, complete-record retention and shared SQL/plan accounting (including
  SQL arriving after a bare query ID), valid partial JSON/HTML, and accelerated
  deadline tests with blocked validation, planning, artifact creation, discovery,
  scanning, parsing, query catalogs, item construction, output and cleanup workers.
  Also verifies worker cleanup and removal of interrupted JSON/HTML temporary
  files without touching existing reports or another run's files.
- `test_logscan_harvester.py` also compares local/SSH record selection and
  coverage at wire limits, across files, multiline records and buffer sizes.
- `test_users_roles_content.py` - the `users_roles` section contract: item set,
  database scopes, PostgreSQL 10-19 query variants and column statuses,
  bounded catalog sampling with coverage flags, and the pg_hba/pg_ident
  trusted Python sources.
- `test_ssh_transport.py` - strict AsyncSSH key authentication, known-host
  verification, dynamic PostgreSQL forwarding, stdin shell execution, SFTP
  host access, remote OS sampling, local evaluation of every host-dependent
  Python item, passfile matching, and cleanup. It includes an in-process
  loopback SSH server and needs no external sshd or network access.

## Browser Renderer Test

Run the optional self-contained HTML renderer test in Chromium:

```bash
python -m pip install -e '.[browser]'
python -m playwright install chromium
PG_DIAG_BROWSER_TESTS=1 python -m pytest -q tests/browser/test_echarts_report.py
PG_DIAG_BROWSER_TESTS=1 python -m pytest -q tests/browser/test_diagnostic_graph_browser.py
```

The diagnostic graph test checks computed edge/cause colors, the no-data color
and panel background in both themes, inline detail-card placement and scaling
at normal and wide viewport sizes, zoom/pan and drag-versus-click behavior,
wrapped labels inside enlarged roots, selected-only cause links, non-percentage
statuses, as well as node and item navigation. Animation tests sample intermediate
positions and check open/close, interruptions, reduced motion and re-render
cleanup. The Node renderer tests also check tree geometry, measured card space
and that cause routes avoid unrelated nodes, labels and open cards.

The browser test opens the generated report through `file://`, rejects external
HTTP requests and console errors, and checks SVG rendering, line/stacked chart
configuration, zoom, drag-pan, six-row scrollable legends, consistent
axis/tooltip unit scaling, theme switching, and SVG/PNG/CSV export.

## Integration Tests

Integration tests are opt-in. They are skipped unless
`PG_DIAG_DOCKER_INTEGRATION` is set to a true value.

Requirements:

- installed project development dependencies;
- Docker CLI available to the current user;
- the project and test dependencies installed in the active Python interpreter;
- Python 3.10 or newer.

Install useful extras:

```bash
cd /home/oleg/Desktop/dev/pg_diag
. .venv/bin/activate

python -m pip install -e ".[dev]"
python -m pip install -e ".[docker]"
```

Run the complete Docker matrix for PostgreSQL 10 through 19:

```bash
PG_DIAG_DOCKER_INTEGRATION=1 \
PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/integration
```

Run only selected PostgreSQL majors while developing a fix:

```bash
PG_DIAG_DOCKER_INTEGRATION=1 \
PG_DIAG_DOCKER_VERSIONS=10,13,18,19 \
PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/integration
```

Each major uses a content-addressed cached image derived from an official PostgreSQL image.
If the matching Dockerfile, major, and base tag are already present locally, the test skips
`docker build` entirely; `PG_DIAG_DOCKER_PULL=1` deliberately forces a rebuild. PostgreSQL
image selection is:
PostgreSQL 10 uses `postgres:10-bullseye`, while PostgreSQL 11-19 use
`postgres:<major>-bookworm`. The image installs OpenSSH, host inspection
utilities, and the matching `postgresql-<major>-pg-wait-sampling` package. Set
`PG_DIAG_DOCKER_PULL=1` when the official base images must be refreshed.
The PostgreSQL 10 image intentionally retains Bullseye's legacy
`lshw 02.18.x` and `sysstat/iostat 12.5.x`; the test asserts those package
generations so compatibility is not accidentally proved with newer binaries.
Bullseye LTS ended on 2026-08-31. The PostgreSQL 10 test image pins its Debian
repositories (`bullseye`, `bullseye-updates`, and `bullseye-security`) to the
`20260901T000000Z` snapshot on `snapshot.debian.org`, keeping indexes and package
files consistent when live mirrors remove old packages. These snapshot sources
use `check-valid-until=no`; APT signature verification remains enabled. The PGDG
source and PostgreSQL 11-19 images retain their existing repository configuration.

For every PostgreSQL major, one module-scoped container is prepared and reused
by both report tests. An isolated network preserves its address across restarts.
Readiness waits for TCP so the temporary bootstrap server cannot satisfy the probe.
Preparation is mandatory and verifies all of the
following before collection starts:

- `shared_preload_libraries` contains `pg_stat_statements,pg_wait_sampling`;
- `pg_stat_statements`, `pg_wait_sampling`, and `pg_buffercache` are created in
  the target database;
- pgbench data is initialized and a short background workload is started for
  each report;
- a fresh Ed25519 client key, root `authorized_keys`, SSH host keys, and a
  strict generated `known_hosts` file are installed;
- pg_diag reaches both PostgreSQL and the operating-system collectors through
  the container IP and the SSH tunnel used by `--collection-mode remote`.

The first test builds a complete remote `one-shot` report. The second builds a
remote `snapshots` report and exercises both `every_snapshot` and
`window_endpoints` sources. The integration-only launcher reduces the snapshots
window to five seconds with exactly two points; the production CLI minimum is
unchanged.

On PostgreSQL 19 the matrix also checks logical replication between two
databases, table exclusions including partition trees, sequence synchronization,
concurrent REPACK progress and slot limits, and counter growth after a reset.
The report smoke tests require
every applicable SQL, shell, Python, metric, and compact snapshot item to avoid
`collection_status=error`. Runtime `empty`, `unsupported`, and
configuration-dependent `skipped` results remain valid. Every planned shell and
Python report item must either appear in the report or have an explicit runtime
entry in `report.log`. Snapshot collection additionally rejects sampler-provider
errors and requires the `iostat`-backed disk charts to be materialized. The
container is removed after both tests for its major; the derived Docker image
remains cached for later test iterations.

## Full Test Run

Run the default suite:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q
```

Without `PG_DIAG_DOCKER_INTEGRATION=1`, the Docker matrix cases are reported
as skipped.

## When Adding Tests

- Add content contract tests for new rules in `src/pg_diag/content/*.yaml`, query catalogs,
  SQL files, scripts, Python sources, or metric declarations.
- Add Python executor tests for new trusted Python source behavior, especially
  local file access, diagnostics, issues, and result shape.
- Add metric engine tests for every new transform, top-N mode, ratio mode,
  chart shape, or table metric behavior.
- Add renderer tests when HTML, CSS, JavaScript, item controls, chart controls,
  search, filtering, or navigation behavior changes.
- Add public output tests when `report.json` shape, redaction, diagnostics,
  metadata, or public column naming changes.
- Add core engine tests when scheduling, orchestration policy, artifact storage,
  output security, or content loading contracts change.
- Add integration coverage only for behavior that needs a real PostgreSQL
  server or external command execution.

Prefer narrow tests with explicit fixture data. Do not make unit tests depend on
generated reports in `reports/`.

## When Correcting Tests

- If a test fails because the implementation is wrong, fix the implementation
  first.
- If a content contract intentionally changes, update the contract test and the
  relevant content documentation in the same change.
- If a renderer assertion becomes stale after an intentional UI change, keep the
  assertion tied to stable behavior rather than incidental formatting.
- If a metric output changes, verify whether the source data, transform, time
  axis, or units changed before updating expected values.
- Keep integration tests opt-in and self-cleaning. Containers, ports, and output
  directories must not leak into the developer environment.

## Useful Checks

Validate content:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pg_diag.cli validate
```

Preview a PostgreSQL 18 snapshots plan:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pg_diag.cli explain-plan \
  --pg-version 180000 \
  --run-mode snapshots \
  --collection-mode local
```

Compile Python files:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m py_compile \
  src/pg_diag/*.py \
  src/pg_diag/executors/*.py \
  src/pg_diag/render/*.py
```

`tests/js/diagnostic_graph_regressions.test.js` covers checkpoint log/window
completeness, hidden CPU/network zeros, actual delta durations, simultaneous
packet/CPU pressure, receiver write versus flush lag, SQLSTATE precedence,
consistent deadlock/SyncRep scores, and block-size-aware I/O calculations.
It also checks storage I/O incidents reaching the Disk root, shared parent/direction
checkpoint denominators and logical-replication counter windows (including partial
or reset deltas), and hot buffers remaining informational while cache misses score.
`test_metric_engine.py` also checks missing interface partitions through the
Linux provider; `test_server_log_items.py` checks incident signatures and checkpoint
cap/RLE metadata at collection time.

`tests/js/diagnostic_graph_architecture.test.js` audits actual source dependencies,
failed-source isolation for every rule, timestamp alignment and missing-value
policies, explicit rule parameters, single pressure/cap application, graph rename
and traversal invariance, and CommonJS/browser asset parity. The data/rules/engine
modules are inlined in dependency order by the existing HTML renderer.

`test_diagnostic_graph.py` also builds real catalog metrics, applies presentation
normalization, and evaluates the resulting charts in Node: one-interval deadlock
counts and changing top-N wait groups must retain their diagnostic evidence.
The pytest wrapper passes explicit test file paths for compatibility with Node
18 and 22. Architecture tests also cover event metadata, writer-pressure counts,
and wait-profile shares with unequal sample counts.
`test_metric_engine.py` verifies that UTC timestamps emitted by `json_safe`
produce valid delta and rate intervals on Python 3.10 as well as newer versions.
