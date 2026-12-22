import { h, get, post, pill, yesNo, table, errorBox, emptyState, clear, agentHref } from "../lib.js";
import { openDialog, stageAndReview } from "../review.js";

let filterState = { q: "", kind: "", show: "" };

export async function render(view, _p, ctx) {
  const [shared, agents] = await Promise.all([get("/api/skills"), get("/api/agents")]);
  const skills = [...shared, ...agents.flatMap((agent) => (Array.isArray(agent.profile?.private_skills) ? agent.profile.private_skills : [])
    .map((id) => ({ id, name: id, kind: "agent-local", agent, description: agent.name })))];
  view.append(h("div", { class: "page-head" },
    h("div", null, h("h1", null, "Skills"),
      h("p", { class: "lede" }, "Shared skills are available through Atlas integrations. Agent-local skills belong to their specialist package."))));

  const kinds = [...new Set(skills.map((s) => s.kind))].sort();
  const q = h("input", { id: "sk-q", type: "search", value: filterState.q, placeholder: "id, name or description" });
  const kindSel = h("select", { id: "sk-kind" }, h("option", { value: "" }, "all"), kinds.map((k) => h("option", { value: k, selected: k === filterState.kind }, k)));
  const showSel = h("select", { id: "sk-show" }, [["", "all"], ["enabled", "enabled"], ["disabled", "disabled"], ["invalid", "invalid"]].map(([v, l]) => h("option", { value: v, selected: v === filterState.show }, l)));
  const listHost = h("div");

  const draw = () => {
    filterState = { q: q.value, kind: kindSel.value, show: showSel.value };
    const term = q.value.trim().toLowerCase();
    const rows = skills.filter((s) => (!term || [s.id, s.name, s.description].join(" ").toLowerCase().includes(term))
      && (!kindSel.value || s.kind === kindSel.value)
      && (!showSel.value || (!s.agent && (showSel.value === "enabled" ? s.enabled : showSel.value === "disabled" ? !s.enabled : !s.valid))));
    clear(listHost).append(h("p", { class: "muted small", role: "status" }, `${rows.length} of ${skills.length} skill(s)`),
      rows.length ? table([
        { label: "Skill", render: (s) => h("span", null, h("strong", null, s.id), s.name !== s.id ? h("span", { class: "muted small block" }, s.name) : null) },
        { label: "Kind", key: "kind" },
        { label: "Validation", render: (s) => s.agent ? h("span", { class: "muted" }, "See agent") : s.valid ? pill("valid") : h("span", null, pill("invalid"), h("span", { class: "small block" }, (s.errors || []).join("; "))) },
        { label: "Enabled", render: (s) => s.agent ? "Per agent" : yesNo(s.enabled) },
        { label: "Source", render: (s) => s.agent ? s.agent.slug : s.provenance?.source ? h("span", { class: "small wrap" }, String(s.provenance.source)) : "Atlas folder" },
        { label: "Description", render: (s) => h("span", { class: "small clamp" }, s.description || "—") },
        { label: "Actions", render: (s) => s.agent ? h("a", { class: "btn btn-small", href: s.agent.status === "draft"
          ? `#/agents/draft/${encodeURIComponent(s.agent.slug)}` : agentHref(s.agent.slug, "instructions") }, "Open agent") : h("div", { class: "actions" },
          h("button", { type: "button", class: "btn btn-small", onclick: () => detail(s.id, agents), "aria-label": `Details for ${s.id}` }, "Details"),
          s.kind === "global" ? h("button", { type: "button", class: "btn btn-small", "aria-label": `Update ${s.id}`,
            onclick: () => openDialog(`Update skill ${s.id}`, (body, dialog) => body.append(importForm(ctx, s, dialog))) }, "Update…") : null,
          h("button", { type: "button", class: "btn btn-small", "aria-label": `${s.enabled ? "Disable" : "Enable"} ${s.id}`,
            onclick: () => stageAndReview(`${s.enabled ? "Disable" : "Enable"} skill ${s.id}`,
              () => post(`/api/skills/${encodeURIComponent(s.id)}/enabled`, { enabled: !s.enabled }), { onApplied: ctx.refresh }) },
          s.enabled ? "Disable…" : "Enable…")) },
      ], rows, { caption: "Skills" }) : emptyState("No skills match", skills.length ? "Clear the filters to see all skills." : "Import a skill directory below."));
  };
  for (const el of [q, kindSel, showSel]) el.addEventListener("input", draw);

  view.append(h("section", { class: "card" },
    h("div", { class: "filters", role: "search" },
      h("div", { class: "field" }, h("label", { for: "sk-q" }, "Search"), q),
      h("div", { class: "field" }, h("label", { for: "sk-kind" }, "Kind"), kindSel),
      h("div", { class: "field" }, h("label", { for: "sk-show" }, "Show"), showSel)),
    listHost));
  draw();

  view.append(h("section", { class: "card", "aria-labelledby": "imp-h" },
    h("h2", { id: "imp-h" }, "Import a skill"),
    h("p", { class: "muted" }, "Stage a copy of a skill directory containing SKILL.md. Atlas records the source when you apply the plan."), importForm(ctx)));
}

function importForm(ctx, skill, dialog) {
  const source = skill?.provenance?.source;
  const prefix = skill ? "update" : "imp";
  const pathIn = h("input", { id: `${prefix}-path`, type: "text", required: true, placeholder: "/absolute/path/to/skill-dir", autocomplete: "off",
    value: typeof source === "string" && source.startsWith("/") ? source : "" });
  const idIn = h("input", { id: `${prefix}-id`, type: "text", value: skill?.id || "", readOnly: Boolean(skill), placeholder: "defaults to the folder name" });
  return h("form", { class: "form-row", onsubmit: (ev) => {
    ev.preventDefault();
    const body = { path: pathIn.value.trim() };
    if (idIn.value.trim()) body.id = idIn.value.trim();
    stageAndReview(skill ? `Review update for ${skill.id}` : "Review skill import", () => post("/api/skills/import", body), {
      onApplied: () => { dialog?.close(); ctx.refresh(); },
    });
  } },
  h("div", { class: "field grow" }, h("label", { for: pathIn.id }, "Skill directory path"), pathIn),
  h("div", { class: "field" }, h("label", { for: idIn.id }, skill ? "Skill id" : "Skill id (optional)"), idIn),
  h("div", { class: "field field-actions" }, h("button", { type: "submit", class: "btn btn-primary" }, skill ? "Stage update" : "Stage import")));
}

function detail(id, agents) {
  openDialog(`Skill: ${id}`, async (body) => {
    try {
      const s = await get(`/api/skills/${encodeURIComponent(id)}`);
      const consumers = agents.filter((agent) => Array.isArray(agent.profile?.skills) && agent.profile.skills.includes(id));
      body.append(
        h("dl", { class: "kv" },
          h("dt", null, "Kind"), h("dd", null, s.kind),
          h("dt", null, "Valid"), h("dd", null, s.valid ? pill("valid") : pill("invalid")),
          h("dt", null, "Enabled"), h("dd", null, yesNo(s.enabled)),
          h("dt", null, "Path"), h("dd", null, h("code", { class: "wrap" }, s.path)),
          h("dt", null, "Digest"), h("dd", null, h("code", { class: "wrap" }, s.digest || "—")),
          h("dt", null, "Provenance"), h("dd", null, Object.keys(s.provenance || {}).length ? h("code", { class: "wrap" }, JSON.stringify(s.provenance)) : "Atlas folder")),
        (s.errors || []).length ? h("div", { class: "notice notice-bad" }, h("ul", null, s.errors.map((e) => h("li", null, e)))) : null,
        (s.warnings || []).length ? h("div", { class: "notice notice-warn" }, h("ul", null, s.warnings.map((e) => h("li", null, e)))) : null,
        h("h3", null, "Agent references"), consumers.length ? h("ul", null, consumers.map((agent) => h("li", null,
          h("a", { href: agent.status === "draft" ? `#/agents/draft/${encodeURIComponent(agent.slug)}` : agentHref(agent.slug, "instructions"),
            onclick: () => body.closest("dialog").close() }, agent.name), " ", pill(agent.status)))) : h("p", { class: "muted" }, "No agent references."),
        h("h3", null, "SKILL.md"),
        h("pre", { class: "code", tabindex: "0", "aria-label": "SKILL.md content" }, s.content || ""));
    } catch (e) { body.append(errorBox(e)); }
  }, { wide: true });
}
