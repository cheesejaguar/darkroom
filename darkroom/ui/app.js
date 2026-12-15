// Darkroom dashboard: vanilla JS, no build step. All data is inserted as text (never as HTML),
// because task output, agent text and workflow names are untrusted.
"use strict";

const meta = document.querySelector('meta[name="darkroom-token"]');
let TOKEN = meta ? meta.content : sessionStorage.getItem("darkroom-token") || "";
const MARK = { succeeded: "✓", failed: "✗", cancelled: "⊘", skipped: "↷", running: "▶", leased: "▶", queued: "…",
  waiting: "·", approval: "?", pending: "?", approved: "✓", denied: "✗", lost: "!", revoked: "⊘", online: "●", offline: "○", expired: "⊘" };
let timer = null;
let state = {};

// --- tiny DOM helper -----------------------------------------------------------------------------
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;   // CSSOM, allowed by the page's CSP (style attributes are not)
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const pill = (s) => h("span", { class: `pill s-${s}`, "data-mark": MARK[s] || "" }, s);
const ago = (t) => { if (!t) return "–"; const s = Date.now() / 1000 - t; return s < 60 ? `${s | 0}s ago` : s < 3600 ? `${(s / 60) | 0}m ago` : s < 86400 ? `${(s / 3600) | 0}h ago` : `${(s / 86400) | 0}d ago`; };
const dur = (a, b) => { if (!a) return "–"; const s = ((b || Date.now() / 1000) - a) | 0; return s < 60 ? `${s}s` : s < 3600 ? `${(s / 60) | 0}m${String(s % 60).padStart(2, "0")}s` : `${(s / 3600) | 0}h${String(((s % 3600) / 60) | 0).padStart(2, "0")}m`; };
const clock = (t) => new Date(t * 1000).toLocaleTimeString();
const bytes = (n) => n == null ? "–" : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`;

// --- API -----------------------------------------------------------------------------------------
async function api(path, opts = {}) {
  const headers = { Accept: "application/json" };
  if (TOKEN) headers.Authorization = `Bearer ${TOKEN}`;
  if (opts.body) headers["Content-Type"] = "application/json";
  const r = await fetch(path, { method: opts.method || "GET", headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (r.status === 401 && !meta) { askToken(); throw new Error("an admin token is needed"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  setConn(true);
  return data;
}
const post = (path, body) => api(path, { method: "POST", body: body || {} });
function setConn(ok, msg) {
  const c = document.getElementById("conn");
  c.textContent = ok ? "live" : `controller unreachable${msg ? ": " + msg : ""}`;
  c.classList.toggle("down", !ok);
}
function askToken() {
  const d = document.getElementById("login");
  if (d.open) return;
  d.showModal();
  document.getElementById("login-form").onsubmit = () => {
    TOKEN = document.getElementById("login-token").value.trim();
    sessionStorage.setItem("darkroom-token", TOKEN);
    route();
  };
}
async function download(a) {
  const r = await fetch(`/api/artifacts/${a.id}/download`, { headers: TOKEN ? { Authorization: `Bearer ${TOKEN}` } : {} });
  if (!r.ok) return alert("download failed");
  const url = URL.createObjectURL(await r.blob());
  const link = h("a", { href: url, download: a.name.split("/").pop() });
  document.body.append(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}
async function act(fn, btn) {
  if (btn) btn.disabled = true;
  try { await fn(); } catch (e) { alert(e.message); }
  finally { if (btn) btn.disabled = false; refresh(); }
}

// --- views ---------------------------------------------------------------------------------------
function approvalCard(a) {
  const comment = h("input", { placeholder: "comment (recorded in the trace)", "aria-label": `Comment for approval ${a.id}` });
  return h("div", { class: "approval" },
    h("div", { class: "row spread" }, h("strong", {}, `#${a.id} · ${a.kind}`), h("span", { class: "sub" }, `run ${a.run_id} · ${ago(a.requested)}`)),
    h("div", {}, a.subject),
    a.kind === "tool" || a.kind === "grants" ? h("pre", {}, JSON.stringify(a.detail, null, 1)) : null,
    h("div", { class: "row", style: "margin-top:6px" }, comment,
      h("button", { class: "primary", onclick: (e) => act(() => post(`/api/approvals/${a.id}/approve`, { comment: comment.value, by: "dashboard" }), e.target) }, "Approve"),
      h("button", { class: "danger", onclick: (e) => act(() => post(`/api/approvals/${a.id}/deny`, { comment: comment.value, by: "dashboard" }), e.target) }, "Deny")));
}

function runsTable(runs) {
  if (!runs.length) return h("p", { class: "empty" }, "No runs yet.");
  return h("table", {}, h("thead", {}, h("tr", {}, ["Run", "Workflow", "Status", "Tasks", "Started", "Took"].map((x) => h("th", {}, x)))),
    h("tbody", {}, runs.map((r) => h("tr", { class: "click", onclick: () => (location.hash = `#/runs/${r.id}`) },
      h("td", {}, h("a", { href: `#/runs/${r.id}` }, `#${r.id}`)), h("td", {}, r.name),
      h("td", {}, pill(r.status), r.pending_approvals ? h("span", { class: "pill s-pending", "data-mark": "?" }, `${r.pending_approvals} waiting`) : null),
      h("td", { class: "sub" }, Object.entries(r.counts).map(([k, v]) => `${MARK[k] || k}${v}`).join(" ")),
      h("td", { class: "sub" }, ago(r.created)), h("td", { class: "sub" }, dur(r.started, r.ended))))));
}

function nodesTable(nodes, admin) {
  if (!nodes.length) return h("p", { class: "empty" }, "No nodes connected.");
  return h("table", {}, h("thead", {}, h("tr", {}, ["Node", "Status", "Machine", "Free / capacity", "Active", "Seen", admin ? "" : null].filter((x) => x !== null).map((x) => h("th", {}, x)))),
    h("tbody", {}, nodes.map((n) => {
      const c = n.capabilities || {};
      return h("tr", {},
        h("td", {}, h("strong", {}, n.name), n.draining ? h("div", { class: "sub" }, "draining") : null),
        h("td", {}, pill(n.status)),
        h("td", { class: "sub" }, `${c.os}/${c.arch} · ${c.accel} · ${c.class}`, c.memory_gb ? ` · ${c.memory_gb} GB` : "", (c.labels || []).length ? ` · ${c.labels.join(", ")}` : ""),
        h("td", { class: "mono" }, Object.entries(n.free).map(([k, v]) => `${k} ${+v.toFixed(2)}/${n.capacity[k]}`).join("  ")),
        h("td", {}, n.active), h("td", { class: "sub" }, ago(n.last_seen)),
        admin ? h("td", {}, h("button", { onclick: (e) => act(() => post(`/api/nodes-admin/${encodeURIComponent(n.name)}/${n.draining ? "undrain" : "drain"}`), e.target) }, n.draining ? "Undrain" : "Drain")) : null);
    })));
}

async function viewOverview(main) {
  const ov = await api("/api/overview");
  const online = ov.nodes.filter((n) => n.status === "online");
  const anyRun = ov.recent.length > 0;
  const done = ov.recent.some((r) => r.status === "succeeded");
  const parts = [];
  if (!online.length || !done) {
    parts.push(h("section", { class: "card next" }, h("h2", {}, "Get started"),
      h("ol", { class: "steps" },
        h("li", { class: "done" }, "Controller is running.", h("span", { class: "sub" }, ` Version ${ov.version}; plugins: ${ov.plugins.join(", ") || "none"}.`)),
        h("li", { class: online.length ? "done" : "" }, online.length ? `Node connected: ${online.map((n) => n.name).join(", ")}.` : "Connect a node.",
          online.length ? null : h("code", { class: "cmd" }, "darkroom up            # a local worker\ndarkroom token         # then on another machine:\ndarkroom worker --controller URL --join TOKEN")),
        h("li", { class: anyRun ? "done" : "" }, "Choose a template. ", h("a", { href: "#/new" }, "Pick one"), " or run ", h("code", {}, "darkroom templates"), "."),
        h("li", { class: done ? "done" : "" }, "Run a sample and open it to see its trace, outputs and next action."))));
  }
  if (ov.approvals.length) parts.push(h("section", { class: "card" }, h("h2", {}, `Waiting for you (${ov.approvals.length})`), ov.approvals.map(approvalCard)));
  parts.push(h("div", { class: "grid" },
    h("section", { class: "card" }, h("h2", {}, "Runs"), h("div", { class: "row" }, Object.entries(ov.runs).map(([k, v]) => h("span", {}, pill(k), " ", v)))),
    h("section", { class: "card" }, h("h2", {}, "Tasks"), h("div", { class: "row" }, Object.entries(ov.tasks).map(([k, v]) => h("span", {}, pill(k), " ", v))))));
  parts.push(h("section", { class: "card" }, h("div", { class: "row spread" }, h("h2", {}, "Recent runs"), h("a", { href: "#/runs" }, "All runs")), runsTable(ov.recent)));
  parts.push(h("section", { class: "card" }, h("h2", {}, "Nodes"), nodesTable(ov.nodes, false)));
  main.replaceChildren(...parts);
  badge(ov.approvals.length);
}

function badge(n) {
  const b = document.getElementById("ap-badge");
  b.hidden = !n; b.textContent = n || "";
}

async function viewRuns(main) {
  const runs = await api("/api/runs?limit=200");
  main.replaceChildren(h("section", { class: "card" }, h("h1", {}, "Runs"), runsTable(runs)));
}

async function viewApprovals(main) {
  const pend = await api("/api/approvals?status=pending");
  const all = await api("/api/approvals?status=");
  const decided = all.filter((a) => a.status !== "pending").reverse().slice(0, 50);
  main.replaceChildren(
    h("section", { class: "card" }, h("h1", {}, "Approvals"), pend.length ? pend.map(approvalCard) : h("p", { class: "empty" }, "Nothing waits for you.")),
    h("section", { class: "card" }, h("h2", {}, "Decided"), decided.length ? h("table", {}, h("tbody", {}, decided.map((a) =>
      h("tr", {}, h("td", {}, `#${a.id}`), h("td", {}, pill(a.status)), h("td", {}, a.subject), h("td", { class: "sub" }, `${a.decided_by || ""} ${a.comment ? "· " + a.comment : ""}`), h("td", {}, h("a", { href: `#/runs/${a.run_id}` }, `run ${a.run_id}`)))))) : h("p", { class: "empty" }, "None yet.")));
  badge(pend.length);
}

async function viewNodes(main) {
  const nodes = await api("/api/nodes");
  main.replaceChildren(h("section", { class: "card" }, h("h1", {}, "Nodes"),
    h("p", { class: "sub" }, "Workers advertise their machine; tasks match on ", h("code", {}, "requires"), " and fit in free capacity."),
    nodesTable(nodes, true)),
    h("section", { class: "card" }, h("h2", {}, "Connect another machine"),
      h("code", { class: "cmd" }, "# on this machine (the controller must listen beyond 127.0.0.1, see docs/SECURITY.md)\ndarkroom token\n# on the new machine\ndarkroom worker --controller http://THIS-HOST:PORT --join TOKEN")));
}

async function viewNew(main) {
  const tpls = await api("/api/templates");
  const src = h("textarea", { "aria-label": "Workflow source (TOML)", spellcheck: "false" });
  const out = h("div", { role: "status", "aria-live": "polite" });
  const pick = (t) => { src.value = t.source; out.replaceChildren(); document.querySelectorAll(".tpl").forEach((b) => b.setAttribute("aria-pressed", b.dataset.name === t.name)); };
  const list = h("div", { class: "grid" }, tpls.map((t) => h("button", { class: "card tpl", style: "text-align:left", "data-name": t.name, "aria-pressed": "false", onclick: () => pick(t) },
    h("strong", {}, t.name), h("div", { class: "sub" }, t.description))));
  main.replaceChildren(
    h("section", { class: "card" }, h("h1", {}, "New run"), h("p", { class: "sub" }, "Choose a template, edit it if you like, then validate and run it."), list),
    h("section", { class: "card" }, src, h("div", { class: "row", style: "margin-top:10px" },
      h("button", { onclick: (e) => act(async () => { const r = await post("/api/validate", { source: src.value }); out.replaceChildren(h("p", {}, `Valid: ${r.tasks.length} task(s): `, r.tasks.map((t) => t.name).join(", "))); }, e.target) }, "Validate"),
      h("button", { class: "primary", onclick: (e) => act(async () => { const r = await post("/api/runs", { source: src.value, by: "dashboard" }); location.hash = `#/runs/${r.run_id}`; }, e.target) }, "Run")), out));
  if (tpls.length) pick(tpls[0]);
}

function spark(points) {
  if (!points || points.length < 2) return h("span", { class: "sub" }, "–");
  const xs = points.map((p, i) => p[0] ?? i), ys = points.map((p) => p[1]);
  const [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  const d = points.map((p, i) => `${i ? "L" : "M"}${(((p[0] ?? i) - x0) / (x1 - x0 || 1) * 300).toFixed(1)},${(66 - ((p[1] - y0) / (y1 - y0 || 1)) * 62).toFixed(1)}`).join("");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 300 70"); svg.setAttribute("class", "spark"); svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img"); svg.setAttribute("aria-label", `from ${ys[0].toPrecision(4)} to ${ys[ys.length - 1].toPrecision(4)}`);
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path"); path.setAttribute("d", d); svg.append(path);
  return svg;
}

function meter(used, limit) {
  const f = Math.min(1, (used || 0) / limit);
  return h("div", { class: `meter${f >= 0.9 ? " hot" : ""}`, role: "meter", "aria-valuemin": 0, "aria-valuemax": limit, "aria-valuenow": used || 0 },
    h("span", { style: `width:${(f * 100).toFixed(0)}%` }));
}

async function viewRun(main, id, sel) {
  const d = await api(`/api/runs/${id}`);
  const evs = await api(`/api/runs/${id}/events?limit=2000`);
  const r = d.run;
  const names = Object.fromEntries(d.tasks.map((t) => [t.id, t.name]));
  const taskId = sel || state.selTask?.[id] || (d.tasks.find((t) => ["running", "failed"].includes(t.status)) || d.tasks[0] || {}).id;
  const budget = r.budget || {}, usage = r.usage || {};
  const head = h("section", { class: "card" },
    h("div", { class: "row spread" }, h("h1", {}, `#${r.id} ${r.name} `, pill(r.status)),
      h("div", { class: "row" }, ["queued", "running"].includes(r.status) ? h("button", { class: "danger", onclick: (e) => confirm("Cancel this run?") && act(() => post(`/api/runs/${id}/cancel`), e.target) }, "Cancel run") : null)),
    h("p", { class: "sub" }, `workflow ${r.workflow} · submitted ${ago(r.created)} by ${r.submitted_by || "?"} · took ${dur(r.started, r.ended)}`, r.reason ? ` · ${r.reason}` : ""),
    Object.keys(budget).length ? h("dl", { class: "kv" }, Object.entries(budget).map(([k, v]) => [h("dt", {}, `budget ${k}`), h("dd", { class: "row" }, `${+(usage[k] || 0).toFixed(4)} / ${v}`, meter(usage[k], v))])) : null);
  const next = h("section", { class: "card next" }, h("h2", {}, "Next"), h("ul", {}, d.next.map((n) => h("li", {}, n.text, h("code", { class: "cmd" }, n.command)))),
    d.approvals.filter((a) => a.status === "pending").map(approvalCard));
  const tasks = h("section", { class: "card" }, h("h2", {}, "Tasks"), h("table", {},
    h("thead", {}, h("tr", {}, ["", "Task", "Kind", "Status", "Needs", "Tries", "Took", "Why / progress"].map((x) => h("th", {}, x)))),
    h("tbody", {}, d.tasks.map((t) => h("tr", { class: `click${t.id === taskId ? " sel" : ""}`, onclick: () => { state.selTask = { ...(state.selTask || {}), [id]: t.id }; route(); } },
      h("td", { class: "sub" }, t.id), h("td", {}, h("strong", {}, t.name)), h("td", { class: "sub" }, t.kind), h("td", {}, pill(t.status)),
      h("td", { class: "sub" }, (t.needs || []).join(", ")), h("td", { class: "sub" }, `${t.attempts}/${t.max_attempts}`), h("td", { class: "sub" }, dur(t.started, t.ended)),
      h("td", { class: "sub" }, t.progress && t.status === "running" ? `${t.progress.done}/${t.progress.total ?? "?"} ${t.progress.unit || ""} ` : "", t.why || t.reason || ""))))));
  const arts = h("section", { class: "card" }, h("h2", {}, `Outputs (${d.artifacts.length})`), d.artifacts.length ? h("table", {}, h("tbody", {}, d.artifacts.map((a) =>
    h("tr", {}, h("td", { class: "sub" }, `#${a.id}`), h("td", {}, names[a.task_id] || ""), h("td", {}, a.name), h("td", { class: "sub" }, bytes(a.size)),
      h("td", { class: "mono sub", title: a.sha256 }, a.sha256.slice(0, 12) + "…"), h("td", {}, h("button", { onclick: () => download(a) }, "Download")))))) : h("p", { class: "empty" }, "None yet."));
  const trace = h("section", { class: "card" }, h("h2", {}, `Trace (${evs.length} events)`), h("div", { class: "trace" }, h("table", {}, h("tbody", {}, evs.map((e) => {
    const dd = e.data || {}; const bits = ["name", "status", "node", "reason", "why", "subject", "tool", "ok", "result", "by", "comment", "exit_code", "error", "keys", "message", "stop"].filter((k) => dd[k] !== undefined && dd[k] !== null && dd[k] !== "").map((k) => `${k}=${typeof dd[k] === "object" ? JSON.stringify(dd[k]) : dd[k]}`);
    return h("tr", {}, h("td", {}, clock(e.t)), h("td", {}, h("strong", {}, e.type)), h("td", { class: "sub" }, e.task_id ? names[e.task_id] || `task ${e.task_id}` : ""), h("td", { class: "sub" }, bits.join("  ")));
  })))));
  const panel = h("section", { class: "card", id: "task-panel" }, h("p", { class: "empty" }, "Select a task."));
  main.replaceChildren(head, next, tasks, h("div", { class: "grid" }, panel, arts), trace);
  if (taskId) taskPanel(panel, taskId);
}

async function taskPanel(panel, taskId) {
  const t = await api(`/api/tasks/${taskId}`);
  const metrics = t.metric_keys.length ? await api(`/api/tasks/${taskId}/metrics`) : {};
  const last = t.attempts_list[t.attempts_list.length - 1];
  const log = h("pre", { class: "log", tabindex: "0", "aria-label": "Log" }, last ? "loading…" : "not started");
  const s = t.spec;
  panel.replaceChildren(...[
    h("div", { class: "row spread" }, h("h2", {}, t.name, " ", pill(t.status)),
      h("div", { class: "row" },
        ["failed", "cancelled", "skipped"].includes(t.status) ? h("button", { onclick: (e) => act(() => post(`/api/tasks/${taskId}/retry`), e.target) }, "Retry") : null,
        t.status === "running" && last && !last.paused ? h("button", { onclick: (e) => act(() => post(`/api/tasks/${taskId}/pause`), e.target) }, "Pause") : null,
        t.status === "running" && last && last.paused ? h("button", { onclick: (e) => act(() => post(`/api/tasks/${taskId}/resume`), e.target) }, "Resume") : null,
        ["queued", "running", "waiting", "approval"].includes(t.status) ? h("button", { class: "danger", onclick: (e) => act(() => post(`/api/tasks/${taskId}/cancel`), e.target) }, "Cancel") : null)),
    h("dl", { class: "kv" },
      h("dt", {}, "kind"), h("dd", {}, t.kind),
      s.run ? [h("dt", {}, "run"), h("dd", { class: "mono" }, s.run.length > 300 ? s.run.slice(0, 300) + "…" : s.run)] : null,
      s.grants?.length ? [h("dt", {}, "grants"), h("dd", {}, s.grants.join(", "))] : null,
      Object.keys(s.requires || {}).length ? [h("dt", {}, "requires"), h("dd", { class: "mono" }, JSON.stringify(s.requires))] : null,
      Object.keys(s.budget || {}).length ? [h("dt", {}, "budget"), h("dd", { class: "mono" }, JSON.stringify(s.budget))] : null,
      Object.keys(t.usage || {}).length ? [h("dt", {}, "used"), h("dd", { class: "mono" }, JSON.stringify(t.usage))] : null,
      last && Object.keys(last.summary || {}).length ? [h("dt", {}, "summary"), h("dd", { class: "mono" }, JSON.stringify(last.summary))] : null),
    h("h3", {}, "Attempts"),
    t.attempts_list.length ? h("table", {}, h("tbody", {}, t.attempts_list.map((a) => h("tr", {}, h("td", {}, `#${a.n}`), h("td", {}, pill(a.status)),
      h("td", { class: "sub" }, a.node || ""), h("td", { class: "sub" }, a.exit_code ?? ""), h("td", { class: "sub" }, dur(a.started || a.created, a.ended)), h("td", { class: "sub" }, a.error || ""))))) : h("p", { class: "empty" }, "None yet."),
    Object.keys(metrics).length ? [h("h3", {}, "Metrics"), Object.entries(metrics).map(([k, pts]) => h("div", {}, h("div", { class: "row spread" }, h("span", {}, k), h("span", { class: "sub mono" }, pts[pts.length - 1][1].toPrecision(4))), spark(pts)))] : null,
    h("h3", {}, "Log"), log].flat(Infinity).filter(Boolean));
  if (last) {
    const r = await api(`/api/attempts/${last.id}/log?offset=0&limit=200000`);
    log.textContent = r.data || "(empty)";
    log.scrollTop = log.scrollHeight;
  }
}

// --- router --------------------------------------------------------------------------------------
async function route(sel) {
  const main = document.getElementById("main");
  const parts = location.hash.replace(/^#\/?/, "").split("/");
  const page = parts[0] || "overview";
  document.querySelectorAll("nav a").forEach((a) => a.toggleAttribute("aria-current", a.dataset.nav === page || (page === "runs" && a.dataset.nav === "runs")));
  if (document.querySelector("nav a[aria-current]")) document.querySelector("nav a[aria-current]").setAttribute("aria-current", "page");
  clearTimeout(timer);
  try {
    if (page === "overview") await viewOverview(main);
    else if (page === "runs" && parts[1]) await viewRun(main, +parts[1], sel);
    else if (page === "runs") await viewRuns(main);
    else if (page === "approvals") await viewApprovals(main);
    else if (page === "nodes") await viewNodes(main);
    else if (page === "new") { await viewNew(main); return; }   // no auto-refresh while editing
    else main.replaceChildren(h("p", {}, "Not found."));
  } catch (e) {
    setConn(false, e.message);
  }
  timer = setTimeout(refresh, 2500);
}
function refresh() {
  if (document.getElementById("login").open) return;
  const active = document.activeElement;
  if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA")) { timer = setTimeout(refresh, 2500); return; }
  const y = window.scrollY;
  route().then(() => window.scrollTo(0, y));
}
window.addEventListener("hashchange", () => route());
route();
