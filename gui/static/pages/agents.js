import { h, get, post, pill, yesNo, table, errorBox, emptyState, clear, fmtTime, icon, kv, announce, copyButton, agentHref, command, UNKNOWN_ATLAS } from "../lib.js";
import { stageAndReview, openDialog } from "../review.js";
import { eventSummary } from "./activity.js";

const STATUSES = ["draft", "validated", "active", "disabled", "archived", "modified", "unregistered", "missing"];
const TABS = [
  ["overview", "Overview"], ["instructions", "Instructions & Skills"], ["tools", "MCP & Tools"], ["execution", "Execution"],
  ["permissions", "Permissions"], ["validation", "Validation"], ["versions", "Versions"], ["activity", "Activity"],
];

export async function render(view, params, ctx) {
  if (params.slug) return detail(view, params, ctx);
  return list(view, params, ctx);
}

// ------------------------------------------------------------------- list
async function list(view, params, ctx) {
  const agents = await get("/api/agents");
  view.append(h("div", { class: "page-head" },
    h("div", null, h("h1", null, "Agents"),
      h("p", { class: "lede" }, "Specialist packages: instructions, skill references, tool grants and execution policy. An agent is not a model and never runs on its own.")),
    h("div", { class: "actions" }, h("a", { class: "btn btn-primary", href: "#/agents/new" }, icon("plus"), "Create agent"))));

  if (!agents.length) {
    view.append(h("section", { class: "card" }, emptyState("No agents yet",
      ["Atlas starts with zero agents. Create one here, with the CLI (", command("agents create <slug>"), "), or by asking any Atlas-aware harness to draft one — drafts from any path show up here for review."],
      h("a", { class: "btn btn-primary", href: "#/agents/new" }, icon("plus"), "Create agent"))));
    return;
  }
  const sel = h("select", { id: "ag-status" }, h("option", { value: "" }, "all"),
    STATUSES.map((s) => h("option", { value: s, selected: s === params.status }, s)));
  const q = h("input", { id: "ag-q", type: "search", placeholder: "name, slug, tag" });
  const host = h("div");
  const msg = h("div");
  const draw = () => {
    const term = q.value.trim().toLowerCase();
    const rows = agents.filter((a) => (!sel.value || a.status === sel.value)
      && (!term || [a.slug, a.name, a.description, ...(a.tags || [])].join(" ").toLowerCase().includes(term)));
    clear(host).append(h("p", { class: "muted small", role: "status" }, `${rows.length} of ${agents.length}`), rows.length ? table([
      { label: "Agent", render: (a) => h("span", null, h("strong", null, a.name), h("span", { class: "muted small block" }, a.slug)) },
      { label: "Status", render: (a) => h("span", null, pill(a.status), a.status === "draft" && a.draft_valid !== null && a.draft_valid !== undefined
        ? h("span", { class: "muted small block" }, a.draft_valid ? "last validation passed" : "last validation failed") : null) },
      { label: "Version", render: (a) => a.version ? `v${a.version}` : "—" },
      { label: "Category", render: (a) => a.category || "—" },
      { label: "Tags", render: (a) => (a.tags || []).join(", ") || "—" },
      { label: "Updated", render: (a) => fmtTime(a.updated_at) },
      { label: "Actions", render: (a) => a.status === "draft"
        ? h("div", { class: "actions" },
          h("a", { class: "btn btn-small btn-primary", href: `#/agents/draft/${encodeURIComponent(a.slug)}`, "aria-label": `Resume draft ${a.slug}` }, "Resume draft"),
          h("button", { type: "button", class: "btn btn-small", "aria-label": `Discard draft ${a.slug}`, onclick: () => discardDraft(a.slug, msg, ctx) }, "Discard draft"))
        : h("a", { class: "btn btn-small", href: agentHref(a.slug), "aria-label": `Open ${a.slug}` }, "Open") },
    ], rows, { caption: "Agents" }) : emptyState("No agents match", "Clear the filter to see all agents."));
  };
  sel.addEventListener("change", draw);
  q.addEventListener("input", draw);
  view.append(h("section", { class: "card" }, msg,
    h("div", { class: "filters", role: "search" },
      h("div", { class: "field" }, h("label", { for: "ag-status" }, "Status"), sel),
      h("div", { class: "field" }, h("label", { for: "ag-q" }, "Search"), q)), host));
  draw();
}

async function discardDraft(slug, msg, ctx) {
  const confirmBtn = h("button", { type: "button", class: "btn btn-danger btn-small" }, `Yes, discard draft ${slug}`);
  const cancel = h("button", { type: "button", class: "btn btn-small" }, "Keep it");
  clear(msg).append(h("div", { class: "notice notice-warn", role: "alert" },
    h("p", null, `Discard the draft '${slug}'? Drafts are not committed state; this removes the staged files (registered agents are not affected).`),
    h("div", { class: "actions" }, confirmBtn, cancel)));
  cancel.focus();
  cancel.addEventListener("click", () => clear(msg));
  confirmBtn.addEventListener("click", async () => {
    try { await post(`/api/agents/drafts/${encodeURIComponent(slug)}/discard`, {}); announce(`Draft ${slug} discarded`); ctx.refresh(); }
    catch (e) { clear(msg).append(errorBox(e, "Discard failed")); }
  });
}

// ----------------------------------------------------------------- detail
async function detail(view, params, ctx) {
  const slug = params.slug;
  const [a, all] = await Promise.all([get(`/api/agents/${encodeURIComponent(slug)}`), get("/api/agents")]);
  const hasDraft = all.some((x) => x.slug === slug && x.status === "draft");
  if (a.status === "draft") {
    view.append(h("h1", null, a.name), h("p", null, pill("draft"), " This agent is still a draft (not applied)."),
      h("a", { class: "btn btn-primary", href: `#/agents/draft/${encodeURIComponent(slug)}` }, "Resume draft in the wizard"));
    return;
  }
  const prof = a.profile || {};
  const tab = TABS.some(([t]) => t === params.tab) ? params.tab : "overview";
  const msg = h("div");

  const stateBtn = (state, label, cls = "btn") => h("button", { type: "button", class: cls,
    onclick: () => stageAndReview(`${label} agent ${slug}`, () => post(`/api/agents/${encodeURIComponent(slug)}/state`, { state }), { onApplied: ctx.refresh }) }, `${label}…`);
  const actions = h("div", { class: "actions" },
    h("button", { type: "button", class: "btn", onclick: () => startEdit(slug, hasDraft, msg) }, "Edit"),
    h("a", { class: "btn", href: `#/agents/new?from=${encodeURIComponent(slug)}` }, "Duplicate"),
    ["disabled", "validated", "archived"].includes(a.status) ? stateBtn("active", "Enable") : null);

  view.append(
    h("p", { class: "crumbs" }, h("a", { href: "#/agents" }, "Agents"), " / ", slug),
    h("div", { class: "page-head" },
      h("div", null, h("h1", null, a.name, " ", pill(a.status)), h("p", { class: "lede" }, a.description || "")),
      actions),
    msg);
  if (hasDraft) {
    view.append(h("div", { class: "notice notice-info" }, h("p", null, "An unapplied draft exists for this agent. The active definition is unchanged until that draft is validated, reviewed and applied. ",
      h("a", { href: `#/agents/draft/${encodeURIComponent(slug)}` }, "Resume the draft"))));
  }
  if (a.reason) view.append(h("p", { class: "notice notice-warn" }, `Not invokable: ${a.reason}`));

  view.append(h("nav", { class: "tabs", "aria-label": "Agent sections" },
    TABS.map(([t, label]) => h("a", { href: agentHref(slug, t), "aria-current": t === tab ? "page" : null }, label))));
  const panel = h("section", { class: "card tab-panel", "aria-label": TABS.find(([t]) => t === tab)[1] });
  view.append(panel);
  await TAB_RENDER[tab](panel, a, prof, { ...ctx, hasDraft });

  view.append(h("section", { class: "card danger-zone", "aria-labelledby": "dz-h" },
    h("h2", { id: "dz-h" }, "Disable, archive or delete"),
    h("p", null, "Disabling or archiving stops new invocations. Manage any existing delegated jobs in ", h("a", { href: `#/activity?agent=${encodeURIComponent(slug)}` }, "Activity"), ". Deleting removes the package and its lifecycle record after backup. The plan lists dependent projects."),
    h("div", { class: "actions" }, a.status === "active" ? stateBtn("disabled", "Disable") : null,
      a.status !== "archived" ? stateBtn("archived", "Archive") : null,
      h("button", { type: "button", class: "btn btn-danger", onclick: () => stageAndReview(`Delete agent ${slug}`,
        () => post(`/api/agents/${encodeURIComponent(slug)}/delete`, {}), { onApplied: () => { location.hash = "#/agents"; } }) }, `Delete ${slug}…`))));
}

function startEdit(slug, hasDraft, msg) {
  if (hasDraft) {
    const resume = h("a", { class: "btn btn-primary btn-small", href: `#/agents/draft/${encodeURIComponent(slug)}` }, "Resume existing draft");
    const over = h("button", { type: "button", class: "btn btn-small btn-danger" }, "Start over from the active version");
    clear(msg).append(h("div", { class: "notice notice-warn", role: "alert" }, h("p", null, "A draft for this agent already exists."), h("div", { class: "actions" }, resume, over)));
    resume.focus();
    over.addEventListener("click", () => createEditDraft(slug, msg, true));
    return;
  }
  createEditDraft(slug, msg);
}

async function createEditDraft(slug, msg, overwrite = false) {
  try {
    await post("/api/agents/drafts", { slug, from_agent: slug, overwrite });
    announce(`Edit draft created for ${slug}`);
    location.hash = `#/agents/draft/${encodeURIComponent(slug)}`;
  } catch (e) { clear(msg).append(errorBox(e, "Could not create edit draft")); }
}

function list_(items, empty = "none") {
  return items && items.length ? h("ul", { class: "plain" }, items.map((x) => h("li", null, typeof x === "string" ? h("code", null, x) : x))) : h("span", { class: "muted" }, empty);
}

function grantsTable(grants, registry) {
  if (!grants || !grants.length) return h("p", { class: "muted" }, "No grants: every tool is denied (policy default).");
  return table([
    { label: "Tool", render: (g) => h("code", null, g.tool) },
    { label: "Access", render: (g) => pill(g.access) },
    { label: "Registry", render: (g) => {
      if (!registry) return "—";
      const [srv, tool] = g.tool.split(".");
      const s = registry.find((x) => x.name === srv);
      if (!s) return pill("missing", "server not registered");
      const meta = tool && tool !== "*" ? (s.tools || {})[tool] : null;
      return h("span", { class: "small" }, `${s.transport}, ${s.exposure || "—"}, ${s.data_locality || "unknown"}`, meta ? ` · effect ${meta.effect || "?"}` : "");
    } },
  ], grants, { caption: "Grants" });
}

const TAB_RENDER = {
  async overview(panel, a, prof) {
    const ex = prof.execution || {};
    const rep = await get(`/api/agents/${encodeURIComponent(a.slug)}/validation`);
    panel.append(h("h2", null, "Overview"), kv([
      ["Slug", h("code", null, a.slug)],
      ["Status", h("span", null, pill(a.status), a.invokable ? " invokable" : " not invokable")],
      ["Version", a.version ? `v${a.version}` : "—"],
      ["Category", prof.category || "—"],
      ["Tags", (prof.tags || []).join(", ") || "—"],
      ["Scope", (prof.scope || {}).availability || "global"],
      ["Folder", h("span", null, h("code", { class: "wrap" }, a.path), " ", copyButton(a.path, "Copy folder path"))],
      ["Last modified", fmtTime(a.updated_at)],
      ["Validation", h("span", null, rep.ok ? pill("pass", "passed") : pill("fail", "failed"), " ", h("a", { href: agentHref(a.slug, "validation") }, "See checks"))],
      ["Shared skills", (prof.skills || []).length],
      ["MCP tool grants", (prof.permissions?.mcp_tools || []).length],
      ["Execution", `provider ${ex.provider || "inherit"}, model ${ex.model || "inherit"}`],
      ["Files", (a.files || []).join(", ") || "—"],
    ]),
    h("h3", null, "Use it"),
    usage(a.slug));
  },
  async instructions(panel, a, prof) {
    const skills = await get("/api/skills");
    panel.append(h("h2", null, "Instructions & Skills"),
      h("h3", null, `Instructions (${prof.instructions || "AGENT.md"})`),
      h("pre", { class: "code prose", tabindex: "0" }, a.instructions_text || ""),
      h("h3", null, "Shared skills (referenced, not copied)"),
      (prof.skills || []).length ? table([
        { label: "Skill", render: (id) => h("code", null, id) },
        { label: "Status", render: (id) => { const s = skills.find((x) => x.id === id); return !s ? pill("missing") : !s.valid ? pill("invalid") : !s.enabled ? pill("disabled") : pill("valid", "available"); } },
        { label: "Description", render: (id) => { const s = skills.find((x) => x.id === id); return s ? h("span", { class: "small clamp" }, s.description) : "—"; } },
      ], prof.skills, { caption: "Shared skills" }) : h("p", { class: "muted" }, "No shared skills referenced."),
      h("h3", null, "Agent-local skills"), list_(prof.private_skills));
  },
  async tools(panel, a, prof) {
    const [reg, tools] = await Promise.all([get("/api/mcp"), get("/api/tools")]);
    const perm = prof.permissions || {};
    panel.append(h("h2", null, "MCP & Tools"),
      h("h3", null, "MCP tool grants"), grantsTable(perm.mcp_tools, reg),
      h("h3", null, "Deterministic tool grants"), grantsTable(perm.tools, null),
      h("p", { class: "muted small" }, `${reg.length} MCP server(s) and ${tools.length} tool(s) registered. Grants are enforced by the Atlas MCP gateway; 'ask' is denied in non-interactive calls.`));
  },
  async execution(panel, a, prof) {
    const [models, st] = await Promise.all([get("/api/models"), get("/api/status")]);
    const ex = prof.execution || {};
    const pol = st.policy || {};
    panel.append(h("h2", null, "Execution"),
      h("p", { class: "notice notice-info" }, "No global default model; no silent fallback. 'inherit' means the calling harness's provider and configured model."),
      kv([
        ["Provider", ex.provider || "inherit"], ["Model", ex.model || "inherit"],
        ["Allow provider override", yesNo(ex.allow_provider_override !== false)], ["Allow model override", yesNo(ex.allow_model_override !== false)],
        ["Allowed providers", (ex.allowed_providers || []).join(", ") || "any authorized"],
        ["Automatic fallback", "never"], ["Sandbox required", yesNo(ex.sandbox_required !== false)],
        ["Timeout", `${ex.timeout_seconds ?? "—"} s (policy ceiling ${pol.max_timeout_seconds ?? "—"} s)`],
        ["Delegation depth", `${ex.max_delegation_depth ?? "—"} (ceiling ${pol.max_delegation_depth ?? "—"})`],
        ["Concurrency", `${ex.max_concurrency ?? "—"} (ceiling ${pol.max_concurrency ?? "—"})`],
        ["Capability requirements", (prof.requirements || []).join(", ") || "none"],
      ]));
    panel.append(resolvePreview(a.slug, models));
  },
  async permissions(panel, a, prof) {
    const perm = prof.permissions || {};
    panel.append(h("h2", null, "Permissions"), kv([
      ["Project scope", perm.project_scope || "invocation_authorized"],
      ["Filesystem", perm.filesystem || "—"], ["Network", perm.network || "—"],
      ["External destinations", (perm.external_destinations || []).join(", ") || "none"],
    ]), h("h3", null, "MCP tool grants"), grantsTable(perm.mcp_tools, null),
    h("h3", null, "Tool grants"), grantsTable(perm.tools, null),
    h("p", { class: "muted small" }, "Any change that adds or widens a grant needs owner approval in the review step. Rollbacks never restore old grants silently."));
  },
  async validation(panel, a) {
    panel.append(h("h2", null, "Validation"), h("p", { class: "muted" }, "Re-checked now against the current policy and registries."));
    const rep = await get(`/api/agents/${encodeURIComponent(a.slug)}/validation`);
    panel.append(checksView(rep));
  },
  async versions(panel, a, _prof, ctx) {
    const vs = await get(`/api/agents/${encodeURIComponent(a.slug)}/versions`);
    panel.append(h("h2", null, "Versions"),
      h("p", { class: "muted" }, "Restore a snapshot as a draft, then validate it against current policy and review the update and its grants."),
      vs.length ? table([
        { label: "Version", render: (v) => h("span", null, `v${v.version}`, v.current ? [" ", pill("active", "current")] : null) },
        { label: "Digest", render: (v) => h("code", { class: "small" }, (v.digest || "").slice(0, 16)) },
        { label: "Actions", render: (v) => v.current ? h("span", { class: "muted" }, "—") : h("button", { type: "button", class: "btn btn-small",
          onclick: () => restore(a.slug, v.version, ctx.hasDraft) }, `Restore v${v.version} as draft…`) },
      ], vs, { caption: "Versions" }) : h("p", { class: "muted" }, "No version snapshots."),
      (a.history || []).length ? [h("h3", null, "History"), table([
        { label: "When", render: (x) => fmtTime(x.at) }, { label: "Action", key: "action" }, { label: "Version", render: (x) => `v${x.version}` },
        { label: "Origin", render: (x) => x.origin || "—" },
      ], [...a.history].reverse())] : null);
  },
  async activity(panel, a) {
    const evs = (await get("/api/events?limit=200")).filter((e) => e.agent === a.slug || (e.title || "").includes(`'${a.slug}'`) || (e.meta && e.meta.agent === a.slug));
    panel.append(h("h2", null, "Activity"), evs.length
      ? h("ul", { class: "events" }, evs.map((e) => h("li", null, h("span", null, e.status ? pill(e.status) : null, " ", eventSummary(e)), h("time", { class: "muted small", datetime: e.ts }, fmtTime(e.ts)))))
      : h("p", { class: "muted" }, "No events for this agent in the last 200 events."),
    h("p", null, h("a", { href: `#/activity?agent=${encodeURIComponent(a.slug)}` }, "Open in Activity")));
  },
};

export function usage(slug) {
  const box = h("div", { class: "usage" });
  // the server knows the command that reaches this home
  get("/api/status").then((s) => s.command, () => UNKNOWN_ATLAS).then((atlas) => fillUsage(box, slug, atlas));
  return box;
}

function fillUsage(box, slug, atlas) {
  const load = `${atlas} agents load ${slug}`;
  const run = `${atlas} run ${slug} --task "…"`;
  const mcp = `atlas_load_agent slug=${slug}`;
  box.append(
    h("p", { class: "muted small" }, "Nothing runs automatically. Use the agent from a harness or the CLI:"),
    h("ul", { class: "plain" },
      h("li", null, h("code", null, load), " ", copyButton(load), h("span", { class: "muted small block" }, "Load its instructions into the current harness session (no second model call).")),
      h("li", null, h("code", null, run), " ", copyButton(run), h("span", { class: "muted small block" }, "Delegated run; provider/model inherit unless you pass --provider/--model.")),
      h("li", null, h("code", null, mcp), " ", copyButton(mcp), h("span", { class: "muted small block" }, "From any harness with the Atlas MCP server."))));
}

export function checksView(rep) {
  const fails = (rep.checks || []).filter((c) => c.status === "fail");
  return h("div", null,
    h("p", { class: rep.ok ? "notice notice-ok" : "notice notice-bad", role: rep.ok ? "status" : "alert" },
      h("strong", null, rep.ok ? "Validation passed. " : "Validation failed. "),
      `${rep.errors} error(s), ${rep.warnings} warning(s)`, rep.validated_at ? ` · checked ${fmtTime(rep.validated_at)}` : ""),
    table([
      { label: "Check", render: (c) => h("code", null, c.id) },
      { label: "Status", render: (c) => pill(c.status) },
      { label: "Result", render: (c) => c.message },
      { label: "How to fix", render: (c) => c.status === "pass" ? h("span", { class: "muted" }, "—") : (c.fix || "—") },
    ], [...fails, ...(rep.checks || []).filter((c) => c.status !== "fail")], { caption: "Validation checks" }));
}

function resolvePreview(slug, models) {
  const providers = [...new Set(models.map((m) => m.provider))];
  const provSel = h("select", { id: "rs-prov" }, h("option", { value: "" }, "(not specified — inherit from caller)"), providers.map((p) => h("option", { value: p }, p)));
  const modelSel = h("select", { id: "rs-model" });
  const modeSel = h("select", { id: "rs-mode" }, h("option", { value: "run" }, "run (delegated)"), h("option", { value: "load" }, "load (into the calling session)"));
  const fillModels = () => {
    clear(modelSel).append(h("option", { value: "" }, "(not specified — inherit)"),
      models.filter((m) => m.provider === provSel.value && m.model !== "inherit").map((m) => h("option", { value: m.model }, `${m.model} (${m.status})`)));
  };
  provSel.addEventListener("change", fillModels);
  fillModels();
  const out = h("div", { "aria-live": "polite" });
  return h("section", { class: "subsection", "aria-labelledby": "rs-h" },
    h("h3", { id: "rs-h" }, "Resolve preview"),
    h("p", { class: "muted small" }, "Shows how Atlas would resolve provider and model for this agent, and any errors such as a capability mismatch. Nothing is executed. The GUI is not a harness, so with no provider chosen the caller is unknown unless the backend sees a harness hint."),
    h("form", { class: "form-row", onsubmit: async (ev) => {
      ev.preventDefault();
      clear(out).append(h("p", { class: "muted" }, "Resolving…"));
      try {
        const body = { agent: slug, mode: modeSel.value };
        if (provSel.value) body.provider = provSel.value;
        if (modelSel.value) body.model = modelSel.value;
        const r = await post("/api/resolve", body);
        clear(out).append(
          h("p", { class: r.ok ? "notice notice-ok" : "notice notice-bad" }, h("strong", null, r.ok ? "Resolves. " : "Does not resolve. "),
            `provider ${r.provider || "—"} (${r.provider_source || "—"}), model ${r.model || "—"} (${r.model_source || "—"})`),
          (r.errors || []).length ? h("ul", null, r.errors.map((e) => h("li", null, h("code", { class: "code-tag" }, e.code), " ", e.message))) : null,
          (r.checks || []).length ? table([
            { label: "Check", render: (c) => h("code", null, c.id) }, { label: "Status", render: (c) => pill(c.status) }, { label: "Message", key: "message" },
          ], r.checks, { caption: "Resolution checks" }) : null,
          kv([["Caller", `${r.caller || "unknown"}${r.caller_source ? ` (${r.caller_source})` : ""}`], ["Isolation", r.isolation || "—"],
            ["Delegated runs", r.delegation ? (r.delegation.eligible ? "accepted" : `refused: ${r.delegation.blockers.map((b) => b.reason).join("; ")}`) : "not used in this mode"], ["Model status", r.model_status || "—"], ["Auth", r.account_mode || "—"]]));
        announce(r.ok ? "Resolution succeeded" : "Resolution has errors");
      } catch (e) { clear(out).append(errorBox(e, "Resolve failed")); }
    } },
    h("div", { class: "field" }, h("label", { for: "rs-prov" }, "Provider"), provSel),
    h("div", { class: "field" }, h("label", { for: "rs-model" }, "Model"), modelSel),
    h("div", { class: "field" }, h("label", { for: "rs-mode" }, "Mode"), modeSel),
    h("div", { class: "field field-actions" }, h("button", { type: "submit", class: "btn btn-primary" }, "Preview resolution"))),
    out);
}

function restore(slug, version, hasDraft) {
  const draftHref = `#/agents/draft/${encodeURIComponent(slug)}`;
  openDialog(`Restore v${version} as draft`, (body, dialog) => {
    const confirmBtn = h("button", { type: "button", class: hasDraft ? "btn btn-danger" : "btn btn-primary", onclick: async () => {
      confirmBtn.disabled = true;
      try {
        await post(`/api/agents/${encodeURIComponent(slug)}/rollback`, { version, overwrite: hasDraft });
        dialog.close();
        announce(`Draft created from v${version}`);
        location.hash = draftHref;
      } catch (e) {
        confirmBtn.disabled = false;
        body.append(errorBox(e, "Restore failed"));
      }
    } }, hasDraft ? "Replace existing draft" : "Create draft");
    body.append(hasDraft ? h("p", { class: "notice notice-warn" }, "This replaces the pending draft. ",
      h("a", { href: draftHref, onclick: () => dialog.close() }, "Open the existing draft"), ".") : null,
    h("p", null, "Open the snapshot in the wizard to validate and review it before applying."), confirmBtn);
  });
}
