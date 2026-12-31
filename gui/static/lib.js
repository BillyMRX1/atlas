// Shared helpers: DOM builder (DOM nodes only), API client with CSRF, formatting, icons.
// Every value shown in the GUI comes from /api/* at render time; nothing is cached
// beyond the current page render.

const SVG_NS = "http://www.w3.org/2000/svg";

export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
      else if (k === "value") el.value = v;
      else if (k === "checked" || k === "disabled" || k === "selected" || k === "required" || k === "readOnly" || k === "multiple") el[k] = Boolean(v);
      else if (k === "dataset") Object.assign(el.dataset, v);
      else el.setAttribute(k, v === true ? "" : String(v));
    }
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c === undefined || c === null || c === false || c === true) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

// ------------------------------------------------------------------ icons
// Small stroke icons (24x24 viewBox), built with createElementNS.
const ICONS = {
  overview: ["M3 11l9-7 9 7", "M5 10v10h14V10", "M10 20v-6h4v6"],
  harness: ["M4 17l6-5-6-5", "M12 19h8"],
  skills: ["M12 3l9 5-9 5-9-5 9-5z", "M3 13l9 5 9-5", "M3 18l9 5 9-5"],
  mcp: ["M9 3v5", "M15 3v5", "M6 8h12v3a6 6 0 0 1-12 0V8z", "M12 17v4"],
  agents: ["M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z", "M2 21v-1a6 6 0 0 1 12 0v1", "M16 3.5a4 4 0 0 1 0 7", "M18 14a6 6 0 0 1 4 6v1"],
  models: ["M7 7h10v10H7z", "M10 3v4", "M14 3v4", "M10 17v4", "M14 17v4", "M3 10h4", "M3 14h4", "M17 10h4", "M17 14h4"],
  tools: ["M4 9h16v10H4z", "M9 9V5h6v4", "M4 13h16", "M12 12v3"],
  activity: ["M3 12h4l3-8 4 16 3-8h4"],
  settings: ["M4 7h8", "M16 7h4", "M12 5v4h4V5z", "M4 17h4", "M12 17h8", "M8 15v4h4v-4z"],
  lock: ["M6 11h12v10H6z", "M8 11V7a4 4 0 0 1 8 0v4"],
  refresh: ["M20 11a8 8 0 0 0-14.9-3", "M4 4v4h4", "M4 13a8 8 0 0 0 14.9 3", "M20 20v-4h-4"],
  plus: ["M12 5v14", "M5 12h14"],
  alert: ["M12 3l10 18H2L12 3z", "M12 10v5", "M12 18v.5"],
  check: ["M5 12l5 5 9-10"],
  x: ["M6 6l12 12", "M18 6L6 18"],
  file: ["M6 3h8l4 4v14H6z", "M14 3v4h4"],
  backup: ["M4 6c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3z", "M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6", "M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"],
  menu: ["M4 6h16", "M4 12h16", "M4 18h16"],
  chevron: ["M9 6l6 6-6 6"],
  copy: ["M9 9h11v11H9z", "M5 15H4V4h11v1"],
};

export function icon(name, cls = "icon") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  for (const d of ICONS[name] || []) {
    const p = document.createElementNS(SVG_NS, "path");
    p.setAttribute("d", d);
    svg.append(p);
  }
  return svg;
}

// -------------------------------------------------------------------- API
export class ApiError extends Error {
  constructor(status, body) {
    super((body && body.error) || `HTTP ${status}`);
    this.status = status;
    this.code = (body && body.code) || "http_" + status;
    this.body = body || {};
  }
}

let csrf = null;
let session = null;

export async function getSession() {
  if (!session) {
    session = await get("/api/session");
    csrf = session.csrf;
  }
  return session;
}

async function parse(resp) {
  let body = null;
  try { body = await resp.json(); } catch { body = null; }
  if (!resp.ok) throw new ApiError(resp.status, body);
  return body;
}

export async function get(path) {
  const resp = await fetch(path, { credentials: "same-origin", headers: { accept: "application/json" } });
  return parse(resp);
}

export async function post(path, body = {}) {
  if (!csrf) await getSession();
  const resp = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { "content-type": "application/json", "x-atlas-csrf": csrf, accept: "application/json" },
    body: JSON.stringify(body),
  });
  return parse(resp);
}

// ------------------------------------------------------------- formatting
export function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
    : d.toLocaleString([], { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function fmtDuration(s) {
  if (s === null || s === undefined) return "—";
  if (s < 60) return `${Number(s).toFixed(1)} s`;
  return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
}

export function shortPath(p, root) {
  if (!p) return "";
  if (root && p.startsWith(root + "/")) return "<atlas>/" + p.slice(root.length + 1);
  return p;
}

// Status pills are reserved for meaningful health/lifecycle states.
const TONE = {
  installed: "ok", verified: "ok", active: "ok", pass: "ok", passed: "ok", succeeded: "ok", applied: "ok",
  enabled: "ok", ready: "ok", valid: "ok", yes: "ok", loaded: "ok",
  drift: "warn", conflict: "bad", modified: "warn", warn: "warn", ask: "warn", pending: "warn", inferred: "info",
  running: "info", starting: "info", validated: "info", draft: "neutral", read_only: "info", unverified: "neutral",
  available: "info", staged: "info",
  not_installed: "neutral", unsupported: "neutral", disabled: "neutral", archived: "neutral", discarded: "neutral",
  expired: "neutral", noop: "neutral", none: "neutral", no: "neutral", cancelled: "neutral", canceled: "neutral",
  fail: "bad", failed: "bad", error: "bad", invalid: "bad", deny: "bad", denied: "bad", refused: "bad",
  unavailable: "bad", timeout: "bad", lost: "bad", missing: "bad", timed_out: "bad", interrupted: "bad", waiting_approval: "warn", waiting_resources: "info", waiting_quota: "info", unregistered: "warn", allow: "ok", stale: "bad",
};

export function pill(status, label) {
  const s = status === null || status === undefined ? "unknown" : String(status);
  return h("span", { class: `pill pill-${TONE[s] || "neutral"}` }, label ?? s.replace(/_/g, " "));
}

export function yesNo(v) {
  return pill(v ? "yes" : "no", v ? "yes" : "no");
}

// ---------------------------------------------------------- live region
export function announce(msg) {
  const r = document.getElementById("live");
  if (!r) return;
  r.textContent = "";
  // re-set on next frame so repeated identical messages are still announced
  requestAnimationFrame(() => { r.textContent = msg; });
}

export function errorBox(err, prefix) {
  const code = err && err.code ? err.code : "error";
  const msg = err && err.message ? err.message : String(err);
  const extra = [];
  if (err && err.body) {
    for (const [k, v] of Object.entries(err.body)) {
      if (k === "error" || k === "code") continue;
      extra.push(h("li", null, `${k}: ${Array.isArray(v) ? v.join(", ") : String(v)}`));
    }
  }
  return h("div", { class: "notice notice-bad", role: "alert" },
    h("p", null, h("strong", null, prefix ? `${prefix}: ` : "Error: "), msg, " ", h("code", { class: "code-tag" }, code)),
    extra.length ? h("ul", { class: "plain" }, extra) : null);
}

// Only the server knows how this home is reached. Without its answer the command names no home that might be the wrong one.
export const UNKNOWN_ATLAS = "atlas --home <folder of this Atlas>";
export function command(rest) {
  const el = h("code", { title: "asking the server which home this is" }, `… ${rest}`);
  get("/api/status").then((s) => { el.removeAttribute("title"); el.textContent = `${s.command} ${rest}`; }, () => {
    el.title = "The server did not say which home this is. Fill in its folder, or reload the page.";
    el.textContent = `${UNKNOWN_ATLAS} ${rest}`;
  });
  return el;
}

export function emptyState(title, body, action) {
  return h("div", { class: "empty" }, h("p", { class: "empty-title" }, title), body ? h("p", { class: "muted" }, body) : null, action || null);
}

// Retain table semantics when the responsive layout stacks the cells.
export function table(columns, rows, opts = {}) {
  const thead = h("thead", { role: "rowgroup" }, h("tr", { role: "row" }, columns.map((c) => h("th", { scope: "col", role: "columnheader" }, c.label))));
  const tbody = h("tbody", { role: "rowgroup" }, rows.map((r) => h("tr", { role: "row", ...r.__attrs },
    columns.map((c, i) => {
      const v = c.render ? c.render(r) : r[c.key];
      const header = i === 0 && opts.rowHeader !== false;
      return h(header ? "th" : "td", { scope: header ? "row" : null, role: header ? "rowheader" : "cell" },
        h("span", { class: "stack-label", "aria-hidden": "true" }, c.label), h("div", { class: "cell-content" }, v));
    }))));
  return h("div", { class: "table-wrap" }, h("table", { class: "data stack", role: "table" }, opts.caption ? h("caption", { class: "sr-only" }, opts.caption) : null, thead, tbody));
}

export function agentHref(slug, section) {
  return `#/agents/detail/${encodeURIComponent(slug)}${section ? `/${section}` : ""}`;
}

export function kv(pairs) {
  return h("dl", { class: "kv" }, pairs.filter(Boolean).map(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
}

export function copyButton(text, label = "Copy") {
  return h("button", {
    type: "button", class: "btn btn-small",
    onclick: async () => {
      try { await navigator.clipboard.writeText(text); announce("Copied to clipboard"); }
      catch { announce("Copy failed: select the text and copy it manually"); }
    },
  }, icon("copy"), label);
}

export function slugify(name) {
  return String(name || "").toLowerCase().normalize("NFKD").replace(/\p{M}/gu, "")
    .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 48).replace(/-+$/g, "");
}

export const SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$/;
