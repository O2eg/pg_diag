/* The service uses the report's CSS classes and theme. No report data is executable HTML. */
"use strict";
const $ = id => document.getElementById(id);
const state = {session: null, view: "reports", catalog: null, config: null, revision: null,
  jobs: [], daemon: null, stream: null, job: null, rule: null, originalRule: null, items: new Set(), tags: new Set(), ready: false, saving: false,
  selectedArchives: new Set(), pendingDeletion: [], deleting: false, daemonAction: false,
  targetInventory: [], targetSelection: null, targetLoading: false, reportSubmitting: false, navigation: 0, authAction: false};
const clone = value => JSON.parse(JSON.stringify(value));
const stamp = value => value ? new Date(value * 1000).toLocaleString() : "—";
const size = value => value >= 1e9 ? (value / 1e9).toFixed(2) + " GB" : value >= 1e6 ? (value / 1e6).toFixed(1) + " MB" : value >= 1000 ? (value / 1000).toFixed(1) + " kB" : value + " B";
function node(tag, attrs = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") element.className = value;
    else if (["value", "checked", "disabled", "hidden", "multiple"].includes(key)) element[key] = value;
    else element.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child !== null && child !== undefined) element.append(child instanceof Node ? child : document.createTextNode(String(child)));
  return element;
}
function notice(text, kind = "error") {
  $("message").hidden = !text;
  $("message").className = "service-message " + kind;
  $("message").textContent = text;
}
async function guarded(fn) {
  try { return await fn(); } catch (error) { notice(error.message); }
}
function button(label, fn, primary = false) {
  const b = node("button", {class: "btn" + (primary ? " primary" : ""), type: "button"}, label);
  b.addEventListener("click", () => guarded(async () => {
    b.disabled = true;
    try { await fn(); } finally { b.disabled = false; }
  }));
  return b;
}
function badge(value) {
  const kind = ["success", "ready", "armed", "connected", "active"].includes(value) ? "ok" : ["failed", "error", "interrupted", "unavailable"].includes(value) ? "error" : "source";
  return node("span", {class: "badge " + kind}, value || "—");
}
function download(job) {
  const report = ["success", "item_errors"].includes(job.result);
  return node("div", {},
    node("a", {class: "btn", href: `/api/archives/${encodeURIComponent(job.id)}/download`,
      title: report ? "Download report archive" : "Collection output and failure details; no completed report"}, report ? "Download" : "Download logs"));
}
function targetLabel(target) {
  return target ? `${target.name || "PostgreSQL"} :${target.port} / ${target.database || "—"}` : "Not recorded (older job)";
}
function newKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(24)), n => n.toString(16).padStart(2, "0")).join("");
}
async function api(url, method = "GET", data, key) {
  const headers = {};
  if (method !== "GET") { headers["Content-Type"] = "application/json"; headers["X-CSRF-Token"] = state.session?.csrf || ""; }
  if (key) headers["Idempotency-Key"] = key;
  const response = await fetch(url, {method, headers, credentials: "same-origin", body: data === undefined ? undefined : JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) {
    if (response.status === 401 && state.session?.authenticated) {
      state.session = await api("/api/session");
      displaySession();
    }
    throw new Error(value.message || `Request failed (${response.status})`);
  }
  return value;
}

class DataTable {
  constructor(id, columns, empty, selection = null, details = null) {
    this.columns = columns; this.rows = []; this.query = ""; this.page = 0; this.limit = 25; this.sort = null; this.direction = 1;
    this.root = $(id); this.empty = empty; this.selection = selection; this.details = details; this.visibleRows = [];
    this.search = node("input", {class: "input", placeholder: "Filter rows…", "aria-label": "Filter " + id});
    this.search.addEventListener("input", () => { this.query = this.search.value.toLowerCase(); this.page = 0; this.render(); });
    this.count = node("span", {class: "row-counter"});
    const pageSize = node("select", {class: "select", "aria-label": "Rows per page"}, [25, 50, 100].map(n => node("option", {value: n}, n + " rows")));
    pageSize.addEventListener("change", () => { this.limit = Number(pageSize.value); this.page = 0; this.render(); });
    this.previous = node("button", {class: "btn", type: "button"}, "Previous");
    this.next = node("button", {class: "btn", type: "button"}, "Next");
    this.previous.addEventListener("click", () => { this.page--; this.render(); });
    this.next.addEventListener("click", () => { this.page++; this.render(); });
    const toolbar = node("div", {class: "table-toolbar"}, this.search, this.count, pageSize, this.previous, this.next);
    this.head = node("tr"); this.body = node("tbody");
    if (selection) {
      this.selectPage = node("input", {type: "checkbox", "aria-label": "Select all archives on this page"});
      this.selectionHeader = node("th", {class: "service-selection-column"}, this.selectPage);
      this.head.append(this.selectionHeader);
      this.selectPage.addEventListener("change", () => {
        for (const row of this.visibleRows) this.selection.ids[this.selectPage.checked ? "add" : "delete"](row.id);
        this.render();
      });
    }
    this.headers = columns.map((column, i) => {
      const b = node("button", {class: "sort-button", type: "button"}, column.label, node("span", {class: "sort-indicator"}));
      b.addEventListener("click", () => { this.direction = this.sort === i ? -this.direction : 1; this.sort = i; this.render(); });
      const th = node("th", {}, b); this.head.append(th); return th;
    });
    this.table = node("table", {}, node("thead", {}, this.head), this.body);
    this.noRows = node("div", {class: "service-empty"}, empty);
    this.root.replaceChildren(toolbar, node("div", {class: "table-scroll"}, this.table), this.noRows);
  }
  update(rows) {
    this.rows = rows;
    if (this.selection) {
      const available = new Set(rows.map(row => row.id));
      for (const id of this.selection.ids) if (!available.has(id)) this.selection.ids.delete(id);
    }
    this.render();
  }
  updateSelection() {
    if (!this.selection) return;
    const count = this.visibleRows.filter(row => this.selection.ids.has(row.id)).length;
    this.selectPage.checked = count > 0 && count === this.visibleRows.length;
    this.selectPage.indeterminate = count > 0 && count < this.visibleRows.length;
    this.selection.onChange();
  }
  matches(row) {
    return this.columns.some(c => [c.value(row), c.search?.(row)].some(value => String(value ?? "").toLowerCase().includes(this.query)));
  }
  render() {
    const rows = this.rows.filter(row => this.matches(row) || this.details?.matches(row, this.query));
    if (this.sort !== null) {
      const value = this.columns[this.sort].value;
      rows.sort((a, b) => this.direction * (typeof value(a) === "number" && typeof value(b) === "number" ? value(a) - value(b) : String(value(a) ?? "").localeCompare(String(value(b) ?? ""), undefined, {numeric: true})));
    }
    this.page = Math.max(0, Math.min(this.page, Math.ceil(rows.length / this.limit) - 1));
    this.visibleRows = rows.slice(this.page * this.limit, (this.page + 1) * this.limit);
    const selectable = this.selection?.enabled();
    if (this.selectionHeader) this.selectionHeader.hidden = !selectable;
    this.body.replaceChildren(...this.visibleRows.flatMap(row => {
      const tr = node("tr", this.details ? {class: "service-instance-row"} : {});
      if (selectable) {
        const checkbox = node("input", {type: "checkbox", "data-archive-id": row.id,
          "aria-label": "Select archive " + row.label, checked: this.selection.ids.has(row.id)});
        checkbox.addEventListener("change", () => {
          this.selection.ids[checkbox.checked ? "add" : "delete"](row.id);
          this.updateSelection();
        });
        tr.append(node("td", {class: "service-selection-column"}, checkbox));
      }
      tr.append(...this.columns.map(c => node("td", {class: c.numeric ? "numeric" : ""}, c.render ? c.render(row) : c.value(row) ?? "—")));
      return [tr, ...(this.details?.render(row, this.matches(row) ? "" : this.query) || [])];
    }));
    this.updateSelection();
    this.headers.forEach((th, i) => th.className = this.sort === i ? (this.direction > 0 ? "sort-asc" : "sort-desc") : "");
    this.previous.disabled = this.page === 0;
    this.next.disabled = (this.page + 1) * this.limit >= rows.length;
    this.count.textContent = rows.length ? `${this.page * this.limit + 1}–${Math.min((this.page + 1) * this.limit, rows.length)} of ${rows.length}` : "0 rows";
    this.table.hidden = !rows.length; this.noRows.hidden = !!rows.length;
    this.noRows.textContent = this.query ? "No matching rows." : this.empty;
  }
}
const reports = new DataTable("reports-table", [
  {label: "Completed", value: r => r.finished_at, render: r => stamp(r.finished_at), search: r => stamp(r.finished_at)},
  {label: "Profile", value: r => r.label}, {label: "Source", value: r => r.source},
  {label: "Target", value: r => targetLabel(r.target)},
  {label: "Result", value: r => r.result, render: r => badge(r.result)},
  {label: "Size", value: r => r.archive.size, render: r => size(r.archive.size), search: r => size(r.archive.size), numeric: true},
  {label: "Expires", value: r => r.expires_at, render: r => stamp(r.expires_at), search: r => stamp(r.expires_at)},
  {label: "Archive", value: r => r.id, render: download}
], "No reports yet. Completed collections appear here automatically.", {
  ids: state.selectedArchives, enabled: () => state.session?.role === "writer", onChange: syncArchiveSelection
});
function syncArchiveSelection() {
  const count = state.selectedArchives.size;
  $("delete-archives").hidden = !count || state.session?.role !== "writer";
  $("delete-archives").textContent = `Delete (${count})`;
}
function syncDeleteConfirmation() {
  $("confirm-delete-archives").disabled = state.deleting || $("delete-confirmation").value !== "DELETE";
  $("cancel-delete-archives").disabled = state.deleting;
  $("delete-confirmation").disabled = state.deleting;
}
$("delete-archives").addEventListener("click", () => {
  if (state.session?.role !== "writer" || !state.selectedArchives.size) return;
  state.pendingDeletion = [...state.selectedArchives];
  const selected = reports.rows.filter(row => state.selectedArchives.has(row.id));
  $("delete-archives-summary").textContent = `Permanently delete ${selected.length} archive(s) from disk? Job history and collection output will be kept.`;
  $("delete-archives-list").replaceChildren(...selected.map(row => node("li", {}, `${row.label} · ${stamp(row.finished_at)} · ${size(row.archive.size)}`)));
  $("delete-confirmation").value = "";
  $("delete-archives-error").hidden = true;
  syncDeleteConfirmation();
  $("delete-archives-dialog").showModal();
});
$("delete-confirmation").addEventListener("input", syncDeleteConfirmation);
$("cancel-delete-archives").addEventListener("click", () => $("delete-archives-dialog").close());
$("delete-archives-dialog").addEventListener("cancel", e => { if (state.deleting) e.preventDefault(); });
$("delete-archives-dialog").addEventListener("close", () => { state.pendingDeletion = []; });
$("delete-archives-form").addEventListener("submit", async e => {
  e.preventDefault();
  if (state.deleting || $("delete-confirmation").value !== "DELETE" || !state.pendingDeletion.length) return;
  state.deleting = true; syncDeleteConfirmation();
  $("delete-archives-error").hidden = true;
  try {
    const result = await api("/api/archives/delete", "POST", {ids: state.pendingDeletion, confirmation: $("delete-confirmation").value});
    for (const id of result.deleted) state.selectedArchives.delete(id);
    syncArchiveSelection();
    $("delete-archives-dialog").close();
    await refresh();
    const failures = result.failed.length ? ` Could not delete ${result.failed.length} archive(s): ${result.failed.map(item => item.message).join("; ")}` : "";
    notice(`Deleted ${result.deleted.length} archive(s).` + failures, result.failed.length ? "error" : "success");
  } catch (error) {
    if ($("delete-archives-dialog").open) {
      $("delete-archives-error").textContent = error.message;
      $("delete-archives-error").hidden = false;
    } else notice(error.message);
  } finally { state.deleting = false; syncDeleteConfirmation(); }
});
const jobsTable = new DataTable("jobs-table", [
  {label: "Created", value: j => j.created_at, render: j => stamp(j.created_at), search: j => stamp(j.created_at)},
  {label: "Profile", value: j => j.profile.label || j.profile.command},
  {label: "Target", value: j => targetLabel(j.target)},
  {label: "Source / actor", value: j => `${j.source} / ${j.actor}`},
  {label: "State", value: j => j.phase === "finished" ? j.result : j.phase, render: j => badge(j.phase === "finished" ? j.result : j.phase)},
  {label: "Archive", value: j => j.archive_status, render: j => badge(j.archive_status)},
  {label: "Actions", value: j => j.id, render: j => node("div", {class: "service-actions"}, button("Open", () => openJob(j.id)), button("Retry", () => retryJob(j.id)))}
], "No collection jobs yet.");
const eventTable = new DataTable("events-table", [
  {label: "Time", value: e => e.created, render: e => stamp(e.created), search: e => stamp(e.created)}, {label: "Event", value: e => e.kind},
  {label: "Details", value: e => JSON.stringify(e.data)}
], "No recent events.");
const metricTable = new DataTable("metrics-table", [
  {label: "Metric", value: m => m.id}, {label: "Value", value: m => m.value, render: m => m.value === null ? "Unknown" : Number.isInteger(m.value) ? String(m.value) : m.value.toFixed(2), numeric: true},
  {label: "Unit", value: m => m.unit}
], "Measurements appear while the daemon has enabled rules.");
function visibleDatabases(instance) {
  return (instance.databases || []).filter(db => !["postgres", "template0", "template1"].includes(db.name));
}
function shortPostgresVersion(version) {
  return String(version || "").match(/^\d+(?:\.\d+)?/)?.[0] || "—";
}
function databaseRows(instance, query) {
  if (instance.databases_error || !instance.databases?.length) {
    return [node("tr", {class: "service-database-row"}, node("td", {colspan: 9, class: "service-database-name muted"},
      "Databases unavailable: " + (instance.databases_error || "no database information returned")))];
  }
  return visibleDatabases(instance).filter(db => db.name.toLowerCase().includes(query)).map(db => {
    const counters = node("div", {class: "service-connection-counts", "aria-label": "Connections to " + db.name});
    for (const [key, label] of [["total", "Total"], ["active", "Active"], ["idle", "Idle"], ["idle_in_transaction", "Idle in tx"], ...(db.other ? [["other", "Other"]] : [])]) {
      const title = key === "idle_in_transaction" ? `Idle in transaction, including ${db.idle_in_transaction_aborted} aborted` : label + " client connections";
      counters.append(node("span", {class: "service-connection-count", title, "data-counter": key},
        node("span", {class: "muted"}, label), node("strong", {class: key === "idle_in_transaction" && db[key] ? "badge source" : ""}, (db.hidden ? "≥" : "") + db[key])));
    }
    const label = node("div", {class: "service-database-label"}, node("strong", {}, db.name));
    if (state.session?.role === "writer") {
      const make = button("Make Report", () => navigate("new?" + new URLSearchParams({instance: instance.id, database: db.name})), db.total > 1);
      make.disabled = !db.allow_connections || db.can_connect === false || instance.status !== "connected";
      if (make.disabled) make.title = "Connections to this database are not allowed";
      label.append(make);
    }
    return node("tr", {class: "service-database-row", "data-database": db.name, "data-instance": instance.id},
      node("td", {}, node("div", {class: "service-database-name"}, node("span", {class: "muted", "aria-hidden": "true"}, "↳"), label)),
      node("td", {}, counters, db.hidden ? node("div", {class: "muted service-connection-note"},
        `${db.hidden} session(s) hidden. Counts are lower bounds; pg_read_all_stats is required for full visibility.`) : null),
      node("td", {colspan: 7}, db.is_template ? badge("template") : null, !db.allow_connections ? badge("connections disabled") : null));
  });
}
const instanceTable = new DataTable("instances-table", [
  {label: "Instance / database", value: r => r.name, render: r => node("div", {}, r.name, r.configured ? node("div", {}, badge("Diagnostic target")) : null)},
  {label: "Status", value: r => r.status, render: r => node("div", {}, badge(r.status), r.error || r.slots_error ? node("div", {class: "muted"}, r.error || r.slots_error) : null)},
  {label: "Address / socket", value: r => r.host},
  {label: "Port", value: r => r.port, numeric: true},
  {label: "Version", value: r => shortPostgresVersion(r.version), render: r => node("span", {title: r.version || ""}, shortPostgresVersion(r.version))},
  {label: "Role", value: r => r.role}, {label: "PID", value: r => r.pid, numeric: true},
  {label: "Data directory", value: r => r.data_directory},
  {label: "Log directory", value: r => r.log_directory, render: r => node("div", {}, r.log_directory || "Unavailable", r.logs_error ? node("div", {class: "muted"}, r.logs_error) : null)}
], "Discovering local PostgreSQL instances…", null, {
  matches: (r, query) => visibleDatabases(r).some(db => db.name.toLowerCase().includes(query)), render: databaseRows
});
const replicationTable = new DataTable("replication-slots-table", [
  {label: "Instance / port", value: s => s.instance}, {label: "Slot", value: s => s.slot_name},
  {label: "Type", value: s => s.slot_type}, {label: "Database", value: s => s.database},
  {label: "Active", value: s => s.active ? "Yes" : "No", render: s => badge(s.active ? "active" : "inactive")},
  {label: "Plugin", value: s => s.plugin}, {label: "Restart LSN", value: s => s.restart_lsn},
  {label: "Confirmed flush LSN", value: s => s.confirmed_flush_lsn}
], "No replication slots on the connected instances.");
const ruleTable = new DataTable("rules-table", [
  {label: "Rule", value: r => r.id}, {label: "Enabled", value: r => r.enabled ? "Yes" : "No"},
  {label: "Condition", value: r => describe(r.condition)}, {label: "Profile", value: r => r.profile || state.config.default_profile},
  {label: "State", value: r => r.status || (r.enabled ? "Not running" : "disabled"), render: r => badge(r.status || (r.enabled ? "Not running" : "disabled"))},
  {label: "Actions", value: r => r.id, render: r => node("div", {class: "service-actions"}, button("Edit", () => editRule(r)), button(r.enabled ? "Disable" : "Enable", async () => {
    const cfg = clone(state.config); cfg.rules.find(v => v.id === r.id).enabled = !r.enabled; await saveConfig({config: cfg}); renderRules();
  }))}
], "No trigger rules. Add a rule to start automatic diagnostics.");
function describe(expr) {
  if (expr.all || expr.any) return "(" + (expr.all || expr.any).map(describe).join(expr.all ? " AND " : " OR ") + ")";
  return `${expr.metric} ${expr.aggregate}${expr.window ? "(" + expr.window + ")" : ""} ${expr.operator} ${expr.value}`;
}

function displaySession() {
  const active = !!state.session?.authenticated, writer = state.session?.role === "writer";
  document.body.classList.toggle("service-signed-out", !active);
  $("session-actions").hidden = !active;
  $("login-view").hidden = active; $("navigation").hidden = !active; $("logout").hidden = !active; $("account").hidden = !active;
  $("account").textContent = active ? `${state.session.user} · ${state.session.role}` : "";
  $("host-summary").hidden = !active;
  document.querySelectorAll(".writer-only").forEach(e => e.hidden = !writer);
  if (!writer) {
    state.selectedArchives.clear();
    $("delete-archives-dialog").close();
  }
  reports.render();
  if (!active) {
    state.ready = false;
    state.stream?.close(); state.stream = null;
    document.querySelectorAll("[data-page]").forEach(e => e.hidden = true);
    $("login-form").elements.username.focus();
  }
}
async function navigate(route) {
  if (!state.session?.authenticated) return;
  const navigation = ++state.navigation;
  const [path, query = ""] = route.split("?");
  let [view, jobId] = path.split("/");
  if (state.session.role !== "writer" && view !== "instances") view = "reports";
  if (!["reports", "instances", "jobs", "new", "automation", "settings"].includes(view)) view = "reports";
  jobId = view === "jobs" && /^[a-f0-9]{32}$/.test(jobId || "") ? jobId : null;
  const hash = view + (jobId ? "/" + jobId : "") + (view === "new" && query ? "?" + query : "");
  if (location.hash.slice(1) !== hash) history.pushState(null, "", "#" + hash);
  state.view = view;
  notice("");
  document.querySelectorAll("[data-page]").forEach(e => e.hidden = e.dataset.page !== view);
  document.querySelectorAll("[data-view]").forEach(e => e.setAttribute("aria-current", e.dataset.view === view ? "page" : "false"));
  state.stream?.close(); state.stream = null; state.job = jobId;
  $("job-detail").hidden = !jobId;
  window.scrollTo(0, 0);
  if (jobId) await openJob(jobId, false);
  if (view === "new") await loadTargets(new URLSearchParams(query), navigation);
  if (navigation !== state.navigation) return;
  await refresh();
}
document.querySelectorAll("[data-view]").forEach(b => b.addEventListener("click", () => guarded(() => navigate(b.dataset.view))));
window.addEventListener("hashchange", () => { if (state.ready) guarded(() => navigate(location.hash.slice(1))); });
async function loadConfig() {
  const cfg = await api("/api/config");
  state.config = cfg.effective; state.revision = cfg.revision;
  $("yaml-editor").value = cfg.text;
  showConfigStatus(cfg);
  if (state.config) {
    const options = () => Object.entries(state.config.profiles).map(([id, p]) => node("option", {value: id}, p.label || id));
    for (const id of ["profile-preset", "default-profile", "rule-profile"]) {
      const previous = $(id).value; $(id).replaceChildren(...options());
      $(id).value = Object.hasOwn(state.config.profiles, previous) ? previous : state.config.default_profile;
    }
    $("default-profile").value = state.config.default_profile;
    $("retention").value = state.config.archive.retention;
    $("cleanup-interval").value = state.config.archive.cleanup_interval;
  }
}
function showConfigStatus(cfg) {
  const short = value => value ? value.slice(0, 10) : "none";
  $("config-revision").textContent = `Disk ${short(cfg.revision)} · editor ${short(state.revision)} · web ${short(cfg.applied_revision)}`;
  const changed = cfg.revision !== state.revision;
  $("config-error").hidden = !cfg.error && !changed;
  $("config-error").textContent = cfg.error || (changed ? "The file changed externally. Reload before saving; the current editor contents have been kept." : "");
}
async function enter() {
  displaySession();
  if (!state.session.authenticated) return;
  showHost(await api("/api/host"));
  if (state.session.role === "writer") {
    state.catalog = await api("/api/catalog");
    await loadConfig();
    if (state.config) fillProfile(state.config.profiles[state.config.default_profile]);
  }
  state.ready = true;
  await navigate(location.hash.slice(1) || "reports");
}
async function changeSession(action) {
  if (state.authAction) return;
  state.authAction = true;
  const controls = [$("login-form").querySelector('button[type="submit"]'), $("logout")];
  controls.forEach(control => control.disabled = true);
  try { await action(); }
  finally { state.authAction = false; controls.forEach(control => control.disabled = false); }
}
$("login-form").addEventListener("submit", e => {
  e.preventDefault(); guarded(() => changeSession(async () => {
    const form = e.target;
    state.session = await api("/login", "POST", {username: form.elements.username.value, password: form.elements.password.value});
    form.elements.password.value = ""; notice(""); await enter();
  }));
});
$("logout").addEventListener("click", () => guarded(() => changeSession(async () => {
  await api("/logout", "POST", {}); state.session = await api("/api/session"); displaySession(); notice("");
})));
function theme(value) {
  document.documentElement.dataset.theme = value;
  $("theme").checked = value === "light";
  try { localStorage.setItem("pg-diag-theme", value); } catch (_) { /* storage can be disabled */ }
}
$("theme").addEventListener("change", e => theme(e.target.checked ? "light" : "dark"));
try { theme(localStorage.getItem("pg-diag-theme") === "light" ? "light" : "dark"); } catch (_) { theme("dark"); }

async function refresh() {
  if (!state.session?.authenticated) return;
  if (state.view === "reports") {
    const data = await api("/api/archives"); reports.update(data.archives);
    $("archive-size").textContent = size(data.archives.reduce((sum, a) => sum + a.archive.size, 0)) + " / 1 GB";
  } else if (state.view === "instances") {
    const data = await api("/api/instances");
    showHost(data.host);
    instanceTable.update(data.instances);
    const unreadable = data.instances.filter(item => item.slots_error);
    replicationTable.empty = unreadable.length ? "No slots retrieved. Some instances could not be inspected; see their status above." : "No replication slots on the connected instances.";
    replicationTable.update(data.instances.flatMap(item => item.slots.map(slot => ({...slot, instance: `${item.name} :${item.port}`}))));
    $("instances-time").textContent = "Updated " + stamp(data.time);
    const warnings = [...data.warnings, ...(unreadable.length ? [`Replication slots are unavailable for ${unreadable.length} instance(s).`] : [])];
    $("instances-error").hidden = !warnings.length; $("instances-error").textContent = warnings.join("\n");
  } else if (state.view === "jobs") {
    const data = await api("/api/jobs"); state.jobs = data.jobs; jobsTable.update(data.jobs); eventTable.update(data.events);
    $("slots").replaceChildren(...["web", "daemon"].map(slot => {
      const active = data.jobs.find(j => j.slot === slot && j.phase !== "finished");
      return node("div", {class: "service-slot"}, node("strong", {}, slot === "web" ? "Web slot" : "Daemon slot"),
        active ? node("div", {class: "service-actions"}, badge(active.phase), active.profile.label || active.profile.command, button("Open", () => openJob(active.id))) : badge("Available"));
    }));
  } else if (state.view === "automation") {
    state.daemon = await api("/api/daemon/status");
    renderDaemon();
    const data = state.daemon.status;
    $("metric-time").textContent = (data.time ? stamp(data.time) : "No measurements") + " · applied revision " + (data.revision?.slice(0, 10) || "none");
    metricTable.update(Object.entries(data.metrics || {}).map(([id, value]) => ({id, value, unit: state.catalog.metrics[id]})));
    renderRules();
    const errors = Object.values(data.sources?.errors || {});
    const error = state.daemon.error || state.daemon.config_error || data.error || state.daemon.owner.config_error ||
      (!state.daemon.in_sync && state.daemon.command_result.state === "error" ? state.daemon.command_result.error : null) || errors.join("\n");
    $("daemon-error").hidden = !error; $("daemon-error").textContent = error;
  } else if (state.view === "settings") {
    showConfigStatus(await api("/api/config"));
  }
}
function showHost(host) {
  $("host-summary").textContent = `${host.hostname} · ${host.addresses.join(", ") || "IP unavailable"}`;
}
function renderDaemon() {
  const daemon = state.daemon, phase = daemon.phase;
  const changed = daemon.disk_revision !== state.revision;
  const pending = state.daemonAction || !!daemon.pending;
  $("daemon-badge").textContent = ({running: "Daemon running", starting: "Daemon starting…", stopping: "Daemon stopping…", stopped: "Daemon not running"})[phase];
  $("start-daemon").hidden = phase !== "stopped";
  $("start-daemon").disabled = pending || changed || !!daemon.config_error;
  $("stop-daemon").hidden = phase === "stopped";
  $("stop-daemon").disabled = state.daemonAction || phase === "stopping";
  $("apply-rules").disabled = phase !== "running" || pending || daemon.in_sync || changed || !!daemon.config_error;
  $("rules-stale").hidden = !changed;
  const short = revision => revision?.slice(0, 10) || "none";
  const status = daemon.pending?.action === "apply" ? "Waiting for daemon confirmation…" :
    daemon.in_sync ? "Saved rules are applied." : phase === "stopped" ? "Saved rules will be applied on start." : "Saved rules are not yet confirmed by the daemon.";
  $("daemon-revision").textContent = `${status} Saved ${short(daemon.disk_revision)} · ${daemon.running ? "applied" : "last applied"} ${short(daemon.applied.revision)}` +
    (daemon.applied.time ? ` · ${stamp(daemon.applied.time)}` : "");
}
for (const [id, action] of [["start-daemon", "start"], ["stop-daemon", "stop"], ["apply-rules", "apply"]]) {
  $(id).addEventListener("click", () => guarded(async () => {
    if (state.daemonAction) return;
    state.daemonAction = true; renderDaemon(); notice("");
    try {
      state.daemon = await api(`/api/daemon/${action}`, "POST", action === "stop" ? {} : {revision: state.revision});
    } finally { state.daemonAction = false; renderDaemon(); }
    await refresh();
  }));
}
$("reload-rules").addEventListener("click", () => guarded(async () => { await loadConfig(); await refresh(); }));
function renderRules() {
  const statuses = new Map((state.daemon?.status?.rules || []).map(r => [r.id, r.status]));
  ruleTable.update((state.config?.rules || []).map(r => ({...r, status: state.daemon?.running ? statuses.get(r.id) : null})));
}
async function openJob(id, navigateFirst = true) {
  if (navigateFirst) return navigate("jobs/" + id);
  state.stream?.close(); state.stream = null; state.job = id;
  $("job-detail").hidden = false; $("job-output").textContent = "";
  $("job-title").textContent = "Loading job…";
  $("job-status").textContent = "Loading…"; $("job-time").textContent = "";
  $("job-actions").replaceChildren(); $("job-error").hidden = true;
  $("job-parameters").textContent = ""; $("job-progress").removeAttribute("value");
  $("job-target").textContent = ""; $("job-progress-label").textContent = "";
  let job;
  try { job = await api(`/api/jobs/${id}`); }
  catch (error) {
    if (state.job === id && state.view === "jobs") {
      $("job-detail").hidden = true;
      state.job = null;
      notice(error.message);
    }
    return;
  }
  if (state.job !== id || state.view !== "jobs") return;
  updateJob(job);
  const source = new EventSource(`/api/jobs/${id}/events`); state.stream = source;
  source.addEventListener("output", e => {
    if (state.stream !== source) return;
    const message = JSON.parse(e.data), output = $("job-output");
    output.textContent = (output.textContent + message.text).slice(-400000);
    if ($("autoscroll").checked) output.scrollTop = output.scrollHeight;
  });
  source.addEventListener("status", e => { if (state.stream === source) updateJob(JSON.parse(e.data)); });
  source.addEventListener("done", () => { source.close(); if (state.stream === source) state.stream = null; });
}
function updateJob(job) {
  if (state.view !== "jobs" || state.job !== job.id) return;
  $("job-title").textContent = `${job.profile.label || job.profile.command} · ${job.id.slice(0, 8)}`;
  $("job-status").textContent = job.phase === "finished" ? `${job.result} · archive ${job.archive_status}` : job.phase;
  $("job-status").className = badge(job.result || job.phase).className;
  $("job-target").textContent = "Target: " + targetLabel(job.target) + (job.target?.log_directory ? " · Logs: " + job.target.log_directory : "");
  $("job-time").textContent = `${job.source} / ${job.actor} · ${stamp(job.created_at)}`;
  const completed = job.phase === "finished" && ["success", "item_errors"].includes(job.result);
  if (job.progress === null && job.phase !== "finished") $("job-progress").removeAttribute("value"); else $("job-progress").value = completed ? 100 : job.progress ?? 0;
  $("job-progress-label").textContent = job.phase === "finalizing" ? "Creating archive…" : job.phase === "finished" ?
    `Collection finished${job.exit_code === null || job.exit_code === undefined ? "" : " · exit code " + job.exit_code}` :
    job.progress === null ? "Waiting for collection progress…" : `Collection progress: ${job.progress}%`;
  $("job-parameters").textContent = JSON.stringify({target: job.target, profile: job.profile, trigger: job.trigger, retry_of: job.retry_of}, null, 2);
  $("job-error").hidden = !(job.archive_error || job.reason);
  $("job-error").textContent = job.archive_error || job.reason || "";
  const actions = [];
  if (["starting", "collecting", "cancelling"].includes(job.phase)) actions.push(button("Cancel", async () => updateJob(await api(`/api/jobs/${job.id}/cancel`, "POST", {}))));
  actions.push(button("Retry", () => retryJob(job.id)));
  if (job.archive_status === "ready") actions.push(download(job));
  if (job.phase === "finished" && job.archive_status === "error") actions.push(button("Retry archive", async () => { await api(`/api/jobs/${job.id}/archive/retry`, "POST", {}); await openJob(job.id); }));
  $("job-actions").replaceChildren(...actions);
}
async function retryJob(id) { const job = await api(`/api/jobs/${id}/retry`, "POST", {}, newKey()); await openJob(job.id); }

function selectedInstance() {
  return state.targetInventory.find(item => item.id === $("target-instance").value);
}
function selectedTarget() {
  const instance = selectedInstance();
  return instance ? {instance_id: instance.id, database: $("target-database").value, identity: instance.identity} : null;
}
function targetError() {
  if (state.targetLoading) return "Loading target information…";
  const instance = selectedInstance();
  if (!instance || instance.status !== "connected") return "Select an available PostgreSQL instance.";
  const database = instance.databases.find(db => db.name === $("target-database").value);
  if (!database || !database.allow_connections || database.can_connect === false) return "Select a database that allows connections.";
  if ($("command").value === "logs" && (!instance.log_directory || instance.logs_error)) return instance.logs_error || "The instance log directory is unavailable.";
  return null;
}
function showTarget() {
  const instance = selectedInstance();
  $("target-summary").textContent = instance ? `Address / socket: ${instance.host} · Port: ${instance.port} · User: ${instance.database_user || "configured user"} · PostgreSQL ${instance.version || "—"}` : "No instance selected.";
  $("target-log-directory").textContent = "Log directory: " + (instance?.log_directory || "Unavailable") + (instance?.logs_error ? " · " + instance.logs_error : "");
  state.targetSelection = selectedTarget();
  if (state.view === "new" && state.targetSelection) history.replaceState(null, "", "#new?" + new URLSearchParams({instance: state.targetSelection.instance_id, database: state.targetSelection.database}));
  previewProfile();
}
function fillTargetDatabases(name) {
  const instance = selectedInstance();
  $("target-database").replaceChildren(node("option", {value: ""}, "Choose a database…"), ...(instance?.databases || []).map(db =>
    node("option", {value: db.name, disabled: !db.allow_connections || db.can_connect === false}, db.name + (!db.allow_connections || db.can_connect === false ? " (connections unavailable)" : ""))));
  $("target-database").value = name || "";
  showTarget();
}
async function loadTargets(params, navigation) {
  state.targetLoading = true; state.targetInventory = []; previewProfile();
  try {
    const data = await api("/api/instances");
    if (navigation !== state.navigation || state.view !== "new") return;
    state.targetInventory = data.instances;
    const configured = data.instances.find(item => item.configured);
    const requested = params.has("instance") ? {instance_id: params.get("instance"), database: params.get("database")} : state.targetSelection || {instance_id: configured?.id, database: configured?.database};
    $("target-instance").replaceChildren(node("option", {value: ""}, "Choose an instance…"), ...data.instances.map(item =>
      node("option", {value: item.id, disabled: item.status !== "connected"}, `${item.name} · ${item.host}:${item.port}${item.configured ? " (service default)" : ""}`)));
    $("target-instance").value = requested.instance_id || "";
    fillTargetDatabases(requested.database);
  } finally {
    if (navigation === state.navigation) { state.targetLoading = false; previewProfile(); }
  }
}
$("target-instance").addEventListener("change", () => fillTargetDatabases(selectedInstance()?.database));
$("target-database").addEventListener("change", showTarget);

function fillProfile(profile) {
  $("profile-label").value = profile.label || profile.command; $("command").value = profile.command;
  $("timeout").value = profile.timeout; const p = profile.parameters;
  $("duration").value = p.duration_seconds ?? 300; $("interval").value = p.interval_seconds ?? 5;
  $("formats").value = ["html", "json"].filter(format => p.output_format.includes(format)).join(","); $("log-depth").value = p.log_depth_time_min ?? 10;
  $("disable-ddl").checked = !!p.disable_ddl; $("strip-meta").checked = !!p.strip_meta;
  $("selection-mode").value = profile.selection.item_ids ? "item_ids" : profile.selection.tags ? "tags" : "all";
  state.items = new Set(profile.selection.item_ids || []);
  state.tags = new Set((profile.selection.tags || []).map(tag => state.catalog.tags.find(t => t.toLowerCase() === tag.toLowerCase()) || tag));
  for (const input of $("item-types").querySelectorAll('input[type="checkbox"]')) input.checked = (profile.selection.item_types || []).includes(input.value);
  $("save-profile-id").value = $("profile-preset").value;
  renderPickers(); modeFields(); previewProfile();
}
function getProfile() {
  const command = $("command").value, selectionMode = $("selection-mode").value;
  const selection = selectionMode === "all" ? {all: true} : {[selectionMode]: [...(selectionMode === "tags" ? state.tags : state.items)]};
  const types = [...$("item-types").querySelectorAll('input[type="checkbox"]:checked')].map(input => input.value);
  if (types.length) selection.item_types = types;
  const parameters = {output_format: $("formats").value.split(","), strip_meta: $("strip-meta").checked,
    log_depth_time_min: Number($("log-depth").value)};
  if (command !== "logs") parameters.disable_ddl = $("disable-ddl").checked;
  if (command === "snapshots") { parameters.duration_seconds = Number($("duration").value); parameters.interval_seconds = Number($("interval").value); }
  return {label: $("profile-label").value, command, timeout: $("timeout").value, selection, parameters,
    ...(command === "logs" ? {log_source: "instance"} : {})};
}
function modeFields() {
  const mode = $("command").value;
  document.querySelectorAll(".snapshot-field").forEach(e => e.hidden = mode !== "snapshots");
  for (const id of ["duration", "interval"]) $(id).disabled = mode !== "snapshots";
  document.querySelectorAll(".logs-field").forEach(e => e.hidden = mode !== "logs");
  document.querySelectorAll(".ddl-field").forEach(e => e.hidden = mode === "logs");
  $("log-depth").min = mode === "logs" ? "1" : "0";
  $("profile-note").textContent = mode === "snapshots" ? "Charts and deltas cover the observation window. Regular tables are point-in-time snapshots. Packaging follows collection." : mode === "logs" ? "Builds the server-log section from local CSV logs." : "Collects a current-state diagnostic report.";
  $("tag-picker").hidden = $("selection-mode").value !== "tags";
  $("item-picker").hidden = $("selection-mode").value !== "item_ids";
}
function renderPickers() {
  if (!state.catalog) return;
  $("tag-picker").replaceChildren(...state.catalog.tags.map(tag => {
    const input = node("input", {type: "checkbox", checked: state.tags.has(tag)});
    input.addEventListener("change", () => { input.checked ? state.tags.add(tag) : state.tags.delete(tag); previewProfile(); });
    return node("label", {}, input, " " + tag);
  }));
  const query = $("item-search").value.toLowerCase();
  const mode = $("command").value;
  const items = state.catalog.items.filter(i => (i.modes.includes(mode) || state.items.has(i.id)) && `${i.id} ${i.title} ${i.tags.join(" ")}`.toLowerCase().includes(query));
  $("item-choices").replaceChildren(...items.map(item => {
    const input = node("input", {type: "checkbox", checked: state.items.has(item.id)});
    input.addEventListener("change", () => { input.checked ? state.items.add(item.id) : state.items.delete(item.id); previewProfile(); });
    return node("label", {class: "service-item-choice"}, input, node("span", {}, item.title, node("small", {}, `${item.id} · ${item.type} · ${item.tags.join(", ")}${item.modes.includes(mode) ? "" : " · Unavailable in " + mode}`)));
  }));
  if (!items.length) $("item-choices").append(node("div", {class: "service-empty"}, "No matching items for this mode."));
}
function previewProfile() {
  $("profile-label").setCustomValidity($("profile-label").value.trim() ? "" : "Enter a profile name.");
  const profile = getProfile(), selection = profile.selection;
  $("profile-preview").textContent = JSON.stringify({target: selectedTarget(), profile}, null, 2);
  if (!state.catalog) return;
  const selected = state.catalog.items.filter(item =>
    (selection.all || selection.item_ids?.includes(item.id) || selection.tags?.some(tag => item.tags.includes(tag))) &&
    (!selection.item_types || selection.item_types.includes(item.type)));
  const compatible = selected.filter(item => item.modes.includes(profile.command) &&
    (profile.parameters.log_depth_time_min > 0 || item.section !== "server_log"));
  const skipped = selected.length - compatible.length;
  $("selection-summary").textContent = `${compatible.length} compatible items selected.` + (skipped ? ` ${skipped} items will be skipped by the current mode or log-depth setting.` : "") +
    (!compatible.length ? " Choose items, tags or types that can run with these settings." : "");
  const error = targetError();
  $("target-error").textContent = error || ""; $("target-error").hidden = !error;
  $("run-report").disabled = !compatible.length || !!error || state.targetLoading || state.reportSubmitting;
}
$("profile-preset").addEventListener("change", () => { if (state.config) fillProfile(state.config.profiles[$("profile-preset").value]); });
$("item-search").addEventListener("input", renderPickers);
$("report-form").addEventListener("input", previewProfile);
$("report-form").addEventListener("change", e => { modeFields(); if (e.target.id === "command") renderPickers(); previewProfile(); });
$("report-form").addEventListener("submit", e => {
  e.preventDefault(); guarded(async () => {
    if (state.reportSubmitting || targetError() || !e.target.reportValidity()) return;
    state.reportSubmitting = true;
    $("run-report").disabled = true;
    try { const job = await api("/api/jobs", "POST", {profile: getProfile(), target: selectedTarget()}, newKey()); notice(""); await openJob(job.id); }
    finally { state.reportSubmitting = false; previewProfile(); }
  });
});
$("save-profile").addEventListener("click", () => guarded(async () => {
  if (!$("report-form").reportValidity()) return;
  const id = $("save-profile-id").value.trim(); if (!id) throw new Error("Enter a profile ID to save.");
  if (!state.config) throw new Error("Repair the YAML configuration first.");
  const cfg = clone(state.config); cfg.profiles = {...cfg.profiles, [id]: getProfile()};
  if (await saveConfig({config: cfg})) { $("profile-preset").value = id; notice("Profile saved.", "success"); }
}));

async function saveConfig(payload) {
  if (state.saving) throw new Error("A configuration save is already in progress.");
  state.saving = true;
  const controls = [...document.querySelectorAll("#save-profile, #save-yaml, #reload-config, #retention-form button, #rule-form button, #rules-table button")];
  const disabled = controls.map(control => control.disabled);
  controls.forEach(control => control.disabled = true);
  try {
    const preview = await api("/api/config/validate", "POST", payload);
    if (preview.rotation.count && !window.confirm(`This retention policy removes ${preview.rotation.count} archives (${size(preview.rotation.bytes)}). Save it?`)) return false;
    await api("/api/config", "PUT", {...payload, revision: state.revision});
    await loadConfig();
    if (state.view === "automation") await refresh();
    return true;
  } finally {
    state.saving = false;
    controls.forEach((control, index) => control.disabled = disabled[index]);
  }
}
$("validate-yaml").addEventListener("click", () => guarded(async () => {
  notice(""); $("config-status").textContent = "";
  const result = await api("/api/config/validate", "POST", {text: $("yaml-editor").value});
  $("config-status").textContent = `Valid configuration. ${result.rotation.count} archives affected by retention.`;
}));
$("save-yaml").addEventListener("click", () => guarded(async () => { if (await saveConfig({text: $("yaml-editor").value})) notice("Configuration saved.", "success"); }));
$("reload-config").addEventListener("click", () => guarded(async () => { await loadConfig(); notice(""); $("config-status").textContent = ""; }));
$("yaml-editor").addEventListener("input", () => $("config-status").textContent = "");
$("retention-form").addEventListener("submit", e => { e.preventDefault(); guarded(async () => {
  if (!state.config) throw new Error("Repair the YAML configuration first.");
  const cfg = clone(state.config); cfg.archive.retention = $("retention").value; cfg.archive.cleanup_interval = $("cleanup-interval").value;
  cfg.default_profile = $("default-profile").value;
  if (await saveConfig({config: cfg})) notice("Settings saved.", "success");
}); });

const leaf = () => ({metric: "pg.lock_wait_max_seconds", aggregate: "last", operator: "gte", value: 30});
function expressionEditor(target, expression, replace) {
  target.replaceChildren();
  const root = node("div", {class: "service-expression"});
  const kind = node("select", {class: "select", "aria-label": "Condition type"}, [
    node("option", {value: "metric"}, "Metric condition"), node("option", {value: "all"}, "All conditions (AND)"), node("option", {value: "any"}, "Any condition (OR)")]);
  kind.value = expression.all ? "all" : expression.any ? "any" : "metric";
  kind.addEventListener("change", () => { const changed = kind.value === "metric" ? leaf() : {[kind.value]: [leaf()]}; replace(changed); expressionEditor(target, changed, replace); });
  root.append(kind);
  if (expression.all || expression.any) {
    const key = expression.all ? "all" : "any", children = node("div", {class: "service-rule-children"});
    const renderChildren = () => {
      children.replaceChildren(...expression[key].map((child, index) => {
        const wrapper = node("div"), editor = node("div");
        wrapper.append(editor, button("Remove condition", () => { expression[key].splice(index, 1); renderChildren(); }));
        expressionEditor(editor, child, changed => expression[key][index] = changed); return wrapper;
      }));
    };
    root.append(children, button("Add condition", () => { expression[key].push(leaf()); renderChildren(); })); renderChildren();
  } else {
    const fields = node("div", {class: "service-grid"});
    const choices = {metric: Object.keys(state.catalog.metrics), aggregate: ["last", "mean", "min", "max"], operator: ["gt", "gte", "lt", "lte", "eq", "ne"]};
    for (const [key, title] of [["metric", "Metric"], ["aggregate", "Aggregation"], ["operator", "Comparison"], ["value", "Threshold"], ["window", "Window"]]) {
      const input = choices[key] ? node("select", {class: "select"}, choices[key].map(v => node("option", {value: v}, v))) : node("input", {class: "input", type: key === "value" ? "number" : "text", step: "any"});
      input.setAttribute("aria-label", title);
      input.required = true;
      input.value = expression[key] ?? (key === "window" ? "1m" : "");
      if (key === "window") input.disabled = expression.aggregate === "last";
      input.addEventListener("change", () => {
        expression[key] = key === "value" ? Number(input.value) : input.value;
        if (key === "aggregate") {
          if (input.value === "last") delete expression.window; else expression.window ??= "1m";
          expressionEditor(target, expression, replace);
        }
      });
      fields.append(node("label", {class: "field"}, node("span", {}, title), input));
    }
    root.append(fields);
  }
  target.append(root);
}
function editRule(rule = null) {
  state.originalRule = rule?.id || null;
  state.rule = rule ? clone(state.config.rules.find(r => r.id === rule.id)) : {id: "", enabled: false, condition: leaf(), for: "0s", cooldown: "10m",
    recovery: {condition: {metric: "pg.lock_waiting_sessions", aggregate: "last", operator: "eq", value: 0}, for: "30s"}};
  const r = state.rule;
  $("rule-editor").hidden = false; $("rule-id").value = r.id; $("rule-enabled").checked = r.enabled;
  $("rule-profile").value = r.profile || state.config.default_profile;
  $("rule-for").value = r.for; $("rule-cooldown").value = r.cooldown; $("recovery-for").value = r.recovery.for;
  $("delete-rule").hidden = !state.originalRule;
  expressionEditor($("rule-condition"), r.condition, e => r.condition = e);
  expressionEditor($("rule-recovery"), r.recovery.condition, e => r.recovery.condition = e);
  $("rule-editor").scrollIntoView({behavior: "smooth", block: "start"});
}
$("new-rule").addEventListener("click", () => guarded(() => { if (!state.config) throw new Error("Repair the YAML configuration first."); editRule(); }));
$("discard-rule").addEventListener("click", () => $("rule-editor").hidden = true);
$("rule-form").addEventListener("submit", e => { e.preventDefault(); guarded(async () => {
  const rule = clone(state.rule), cfg = clone(state.config);
  Object.assign(rule, {id: $("rule-id").value.trim(), enabled: $("rule-enabled").checked, profile: $("rule-profile").value, for: $("rule-for").value, cooldown: $("rule-cooldown").value});
  rule.recovery.for = $("recovery-for").value;
  const index = cfg.rules.findIndex(r => r.id === state.originalRule);
  if (index < 0) cfg.rules.push(rule); else cfg.rules[index] = rule;
  if (await saveConfig({config: cfg})) { $("rule-editor").hidden = true; renderRules(); notice("Rule saved.", "success"); }
}); });
$("delete-rule").addEventListener("click", () => guarded(async () => {
  const cfg = clone(state.config); cfg.rules = cfg.rules.filter(r => r.id !== state.originalRule);
  if (await saveConfig({config: cfg})) { $("rule-editor").hidden = true; renderRules(); }
}));

let refreshing = false;
setInterval(() => {
  if (!refreshing && state.session?.authenticated && ["reports", "instances", "jobs", "automation", "settings"].includes(state.view)) {
    refreshing = true; guarded(refresh).finally(() => refreshing = false);
  }
}, 2500);
guarded(async () => { state.session = await api("/api/session"); await enter(); });
