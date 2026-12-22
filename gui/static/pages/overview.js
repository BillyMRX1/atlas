import { h, get, pill, icon, fmtTime, table, emptyState, yesNo, agentHref } from "../lib.js";
import { reviewById } from "../review.js";
import { eventSummary } from "./activity.js";
import { reviewSync } from "./harnesses.js";

const COMPONENTS = ["skills", "mcp", "instructions"];

function card(ic, value, label, sub) {
  return h("div", { class: "stat card" },
    h("div", { class: "stat-icon" }, icon(ic)),
    h("div", null, h("p", { class: "stat-value" }, String(value)), h("p", { class: "stat-label" }, label), sub ? h("p", { class: "stat-sub" }, sub) : null));
}

export async function render(view, _params, ctx) {
  const [st, hs, changes, events, skills, ag] = await Promise.all([
    get("/api/status"), get("/api/harnesses"), get("/api/changes?status=pending"), get("/api/events?limit=8"),
    get("/api/skills"), get("/api/agents"),
  ]);
  const detected = hs.filter((x) => x.detected).length;
  const installed = hs.filter((x) => COMPONENTS.some((c) => (x.components[c] || {}).status === "installed")).length;
  const a = st.agents || {};
  const agentTotal = Object.values(a).reduce((s, n) => s + n, 0);
  const drafts = ag.filter((x) => x.status === "draft").length;

  view.append(
    h("div", { class: "page-head" },
      h("div", null, h("h1", null, "Your AI environment"),
        h("p", { class: "lede" }, "Shared skills, MCP servers, specialist agents and harness integrations managed by Atlas.")),
      h("div", { class: "actions" },
        h("button", { type: "button", class: "btn btn-primary", onclick: () => reviewSync(ctx) }, icon("refresh"), "Review sync…"))),
  );

  const agentSub = agentTotal === 0 && drafts === 0 ? "No agents yet"
    : ["active", "validated", "draft", "disabled", "archived", "modified"].filter((k) => a[k]).map((k) => `${a[k]} ${k}`).concat(drafts && !a.draft ? [`${drafts} draft`] : []).join(" · ");
  const stats = h("section", { class: "stats", "aria-label": "Counts" },
    card("harness", installed, "Atlas integrations", `${detected} harnesses detected`),
    card("skills", st.skills.total, "Shared skills", `${st.skills.invalid} invalid · ${st.skills.disabled} disabled`),
    card("mcp", st.mcp_servers, "MCP servers", st.mcp_servers ? "in registry" : "None registered yet"),
    card("agents", agentTotal + (a.draft ? 0 : drafts), "Specialists", agentSub));

  // ---------------------------------------------------------- attention
  const attention = [];
  for (const c of changes) {
    attention.push(h("li", null,
      h("p", null, h("strong", null, "Pending change: "), c.title, " ", c.requires_owner_approval ? pill("warn", "approval required") : null),
      h("button", { type: "button", class: "btn btn-small", onclick: () => reviewById(c.id, { onDone: ctx.refresh }) }, "Review")));
  }
  for (const hh of hs) {
    for (const iss of hh.issues || []) {
      if (!iss.status && iss.component === "binary") continue; // not installed harness: informational, shown in table
      attention.push(h("li", null,
        h("p", null, h("strong", null, `${hh.name}: `), iss.message, iss.status ? [" ", pill(iss.status)] : null),
        iss.fix ? h("p", { class: "muted small" }, "Fix: ", iss.fix) : null));
    }
  }
  for (const s of skills.filter((x) => !x.valid)) {
    attention.push(h("li", null, h("p", null, h("strong", null, `Invalid skill ${s.id}: `), (s.errors || []).join("; ")),
      h("a", { href: "#/skills", class: "btn btn-small" }, "Open Skills")));
  }
  for (const x of ag.filter((x) => x.status === "modified" || x.status === "unregistered" || x.status === "missing")) {
    attention.push(h("li", null, h("p", null, h("strong", null, `Agent ${x.slug}: `), x.reason, " ", pill(x.status))));
  }

  const right = h("div", { class: "col-side" },
    h("section", { class: attention.length ? "card attention" : "card", "aria-labelledby": "att-h" },
      h("h2", { id: "att-h" }, "Needs attention ", h("span", { class: "count" }, String(attention.length))),
      attention.length ? h("ul", { class: "attention-list" }, attention) : h("p", { class: "muted" }, "Nothing needs attention: no pending changes, harness drift/conflicts or invalid skills.")),
    h("section", { class: "card", "aria-labelledby": "act-h" },
      h("div", { class: "card-head" }, h("h2", { id: "act-h" }, "Recent activity"), h("a", { href: "#/activity" }, "View all")),
      events.length ? h("ul", { class: "events" }, events.map((e) => h("li", null,
        h("span", null, e.status ? pill(e.status) : null, " ", eventSummary(e)),
        h("time", { class: "muted small", datetime: e.ts }, fmtTime(e.ts)))))
        : h("p", { class: "muted" }, "No events recorded yet.")),
    h("section", { class: "card", "aria-labelledby": "cfg-h" },
      h("h2", { id: "cfg-h" }, "Configuration & backups"),
      h("ul", { class: "linklist" },
        h("li", null, h("a", { href: "#/settings?section=changes" }, icon("file"), h("span", null, h("strong", null, "Pending changes & diff preview"), h("span", { class: "muted small block" }, `${changes.length} pending`)))),
        h("li", null, h("a", { href: "#/settings?section=backups" }, icon("backup"), h("span", null, h("strong", null, "Backups & rollback"), h("span", { class: "muted small block" }, "Every apply is backed up; restores are staged for review")))))),
  );

  // ----------------------------------------------------------- harnesses
  const htable = table([
    { label: "Harness", render: (x) => h("span", null, x.name, x.candidate ? h("span", { class: "muted small" }, " (candidate)") : null) },
    { label: "Detected", render: (x) => x.detected ? h("span", null, "yes", x.version ? h("span", { class: "muted small block" }, x.version) : null) : h("span", { class: "muted" }, "no") },
    ...COMPONENTS.map((c) => ({ label: { skills: "Skills", mcp: "MCP", instructions: "Instructions" }[c], render: (x) => pill((x.components[c] || {}).status) })),
    { label: "Verified", render: (x) => yesNo(x.verified) },
  ], hs, { caption: "Harness integrations" });

  const agentsList = ag.filter((x) => x.status !== "draft").slice(0, 5);
  const agentCard = h("section", { class: "card", "aria-labelledby": "ag-h" },
    h("div", { class: "card-head" }, h("h2", { id: "ag-h" }, "Specialist agents"), h("a", { href: "#/agents" }, "All agents")),
    agentsList.length
      ? h("ul", { class: "linklist" }, agentsList.map((x) => h("li", null, h("a", { href: agentHref(x.slug) },
        h("span", null, h("strong", null, x.name), h("span", { class: "muted small block" }, x.slug)), pill(x.status)))))
      : emptyState("No specialist agents yet",
        drafts ? `${drafts} draft(s) in progress — resume from the Agents page.` : "Create one when you need it. Atlas scaffolds, validates and stages it for your review; nothing runs automatically.",
        h("a", { class: "btn btn-primary", href: "#/agents/new" }, icon("plus"), "Create agent")));

  const pol = st.policy || {};
  const cm = pol.code_mode || {};
  const sys = h("section", { class: "card", "aria-labelledby": "sys-h" },
    h("h2", { id: "sys-h" }, "System status"),
    h("ul", { class: "rows" },
      h("li", null, h("span", null, "Code Mode (Atlas MCP gateway)"), pill(cm.enabled ? "enabled" : "disabled", cm.enabled ? "Enabled by policy" : "Disabled by policy")),
      h("li", null, h("span", null, "Default tool access"), h("span", null, String(pol.default_tool_access || "—"))),
      h("li", null, h("span", null, "Global default model"), h("span", null, st.global_default_model ? String(st.global_default_model) : "None (inherit)")),
      h("li", null, h("span", null, "Access"), h("span", null, "Local only (127.0.0.1 listener)")),
      h("li", null, h("span", null, "Unsandboxed cloud runs"), h("span", null, pol.allow_unsandboxed_cloud_runs ? "allowed" : "not allowed")),
      h("li", null, h("span", null, "Atlas root"), h("code", { class: "wrap" }, st.atlas_root))));

  view.append(h("div", { class: "grid-main" },
    h("div", { class: "col-main" },
      stats,
      h("section", { class: "card", "aria-labelledby": "h-h" },
        h("div", { class: "card-head" }, h("div", null, h("h2", { id: "h-h" }, "Harness integrations"),
          h("p", { class: "muted small" }, "Detected AI tools and whether Atlas's skill, MCP and instruction entries are installed.")),
          h("a", { class: "btn", href: "#/harnesses" }, "Manage harnesses")),
        htable),
      h("div", { class: "grid-2" }, agentCard, sys)),
    right));
}
