import { h, get, pill, yesNo, table, emptyState } from "../lib.js";

export async function render(view) {
  const [rows, wp] = await Promise.all([get("/api/models"), get("/api/worker-policy")]);
  view.append(h("div", { class: "page-head" }, h("div", null, h("h1", null, "Models & Worker Policy"),
    h("p", { class: "lede" }, "Providers from config/providers.yaml with live facts observed by the backend, plus active Atlas worker execution policies."))));
  view.append(h("div", { class: "notice notice-info", role: "note" },
    h("p", null, h("strong", null, "No global default model. "),
      "Agents inherit the calling harness's provider and model unless a worker policy, agent profile, or invocation specifies one explicitly. There is no silent fallback to another provider, model or paid API.")));
  const eff = (wp && wp.effective) || { mode: "inherit", source: "default", on_unavailable: "refuse" };
  const sessEntries = Object.entries((wp && wp.sessions) || {});
  const projEntries = Object.entries((wp && wp.projects) || {});
  view.append(h("section", { class: "card", "aria-labelledby": "wp-h" },
    h("div", { class: "card-head" },
      h("h2", { id: "wp-h" }, "Active worker policy"),
      pill(eff.mode === "inherit" ? "ok" : "warn", `${eff.mode} (${eff.source || "default"})`)),
    h("dl", { class: "kv kv-inline" },
      h("dt", null, "Effective mode"), h("dd", null, h("code", null, eff.mode)),
      h("dt", null, "Worker"), h("dd", null, eff.provider ? h("code", null, `${eff.provider}${eff.model ? ` / ${eff.model}` : ""}`) : "inherit (calling harness)"),
      h("dt", null, "On unavailable"), h("dd", null, h("code", null, eff.on_unavailable || "refuse")),
      h("dt", null, "Session policies"), h("dd", null, sessEntries.length ? sessEntries.map(([k, v]) => `${k}: ${v.mode}${v.provider ? ` (${v.provider}${v.model ? `/${v.model}` : ""})` : ""}`).join(" · ") : "None (inherit)"),
      h("dt", null, "Project policies"), h("dd", null, projEntries.length ? projEntries.map(([k, v]) => `${k}: ${(v.worker_policy || {}).mode || "inherit"}`).join(" · ") : "None")),
    h("p", { class: "muted small" }, (wp && wp.native_subagents_note) || "")));
  if (!rows.length) { view.append(emptyState("No providers configured", "Providers are declared in config/providers.yaml.")); return; }
  const byProv = new Map();
  for (const r of rows) { if (!byProv.has(r.provider)) byProv.set(r.provider, []); byProv.get(r.provider).push(r); }
  for (const [pid, models] of byProv) {
    const p = models[0];
    const live = p.live || {};
    view.append(h("section", { class: "card", "aria-labelledby": `prov-${pid}` },
      h("div", { class: "card-head" }, h("div", null, h("h2", { id: `prov-${pid}` }, pid), h("p", { class: "muted small" }, p.provider_description || "")),
        live.state ? pill(live.state === "ready" ? "ready" : live.state, `live: ${live.state}`) : null),
      h("dl", { class: "kv kv-inline" },
        h("dt", null, "Executor"), h("dd", null, p.executor || "—"),
        h("dt", null, "Locality"), h("dd", null, p.locality || "—"),
        h("dt", null, "Auth"), h("dd", null, p.account_mode || "—"),
        h("dt", null, "Isolation"), h("dd", null, p.isolation || "—"),
        h("dt", null, "Delegated runs"), h("dd", null, p.delegation.eligible ? "accepted" : `refused: ${p.delegation.blockers.map((b) => b.reason).join("; ")}`),
        p.endpoint ? [h("dt", null, "Endpoint"), h("dd", null, h("code", null, p.endpoint))] : null,
        h("dt", null, "Live facts"), h("dd", null, Object.keys(live).length ? Object.entries(live).map(([k, v], i) => [i ? " · " : "", `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`]) : "—")),
      table([
        { label: "Model", render: (m) => h("code", null, m.model) },
        { label: "Status", render: (m) => pill(m.status) },
        { label: "Aliases", render: (m) => (m.aliases || []).join(", ") || "—" },
        { label: "Capabilities", render: (m) => (m.capabilities || []).join(", ") || "—" },
        { label: "Allowed", render: (m) => yesNo(m.allowed) },
        { label: "Evidence", render: (m) => h("span", { class: "small" }, m.evidence || "—") },
      ], models, { caption: `Models for ${pid}` })));
  }
}
