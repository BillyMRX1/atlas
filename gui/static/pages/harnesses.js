import { h, get, post, pill, yesNo, table, errorBox, emptyState, icon, fmtTime } from "../lib.js";
import { openDialog, stageAndReview } from "../review.js";

const COMPONENTS = ["skills", "mcp", "instructions"];

export async function render(view, _p, ctx) {
  const hs = await get("/api/harnesses");
  view.append(h("div", { class: "page-head" },
    h("div", null, h("h1", null, "Harnesses"),
      h("p", { class: "lede" }, "AI tools Atlas can integrate with. Installing adds only Atlas-owned entries (skill link, MCP server entry, instruction block); unmanaged entries are never touched.")),
    h("div", { class: "actions" },
      h("button", { type: "button", class: "btn btn-primary", onclick: () => reviewSync(ctx) }, icon("refresh"), "Review sync…"),
      h("button", { type: "button", class: "btn", onclick: () => planDialog(hs, "install", ctx) }, "Plan install…"))));

  if (!hs.length) {
    view.append(emptyState("No harness adapters", "Adapters live in integrations/adapters/*.yaml."));
    return;
  }
  view.append(h("section", { class: "card" }, table([
    { label: "Harness", render: (x) => h("span", null, h("strong", null, x.name), h("span", { class: "muted small block" }, x.id, x.candidate ? " · candidate adapter" : "")) },
    { label: "Detected", render: (x) => x.detected ? h("span", null, "yes", h("span", { class: "muted small block" }, x.version || "version unknown")) : h("span", { class: "muted" }, "no") },
    ...COMPONENTS.map((c) => ({ label: c[0].toUpperCase() + c.slice(1), render: (x) => pill((x.components[c] || {}).status) })),
    { label: "Configured", render: (x) => yesNo(x.configured) },
    { label: "Verification", render: (x) => h("span", null, pill(x.verified ? "verified" : "unverified"),
      x.verification?.verified_at ? h("span", { class: "muted small block" }, fmtTime(x.verification.verified_at)) : null) },
    { label: "Reload", render: (x) => x.reload_required ? h("span", { class: "small" }, String(x.reload_required)) : h("span", { class: "muted" }, "—") },
    { label: "Issues", render: (x) => (x.issues || []).length
      ? h("ul", { class: "plain small" }, x.issues.map((i) => h("li", null, i.status ? [pill(i.status), " "] : null, `${i.component}: ${i.message}`, i.fix ? h("span", { class: "muted block" }, `Fix: ${i.fix}`) : null)))
      : h("span", { class: "muted" }, "none") },
    { label: "Actions", render: (x) => h("div", { class: "actions" },
      h("button", { type: "button", class: "btn btn-small", onclick: () => integration(x), "aria-label": `Integration details for ${x.name}` }, "Details"),
      h("button", { type: "button", class: "btn btn-small", onclick: () => inventory(x), "aria-label": `Inventory of ${x.name}` }, "Inventory")) },
  ], hs, { caption: "Harness status" })));

  const notes = hs.filter((x) => (x.notes || []).length);
  if (notes.length) {
    view.append(h("section", { class: "card", "aria-labelledby": "notes-h" }, h("h2", { id: "notes-h" }, "Adapter notes"),
      h("ul", null, notes.map((x) => h("li", null, h("strong", null, `${x.name}: `), x.notes.join(" · "))))));
  }
  view.append(h("section", { class: "card danger-zone", "aria-labelledby": "uninstall-h" },
    h("h2", { id: "uninstall-h" }, "Uninstall integration"),
    h("button", { type: "button", class: "btn btn-danger", onclick: () => planDialog(hs, "uninstall", ctx) }, "Plan uninstall…")));
}

export function reviewSync(ctx) {
  stageAndReview("Review sync plan", () => post("/api/sync", {}), { onApplied: ctx.refresh });
}

function planDialog(hs, kind, ctx) {
  const uninstall = kind === "uninstall";
  const label = uninstall ? "uninstall" : "install";
  openDialog(`Plan ${label}`, (body, dlg) => {
    const boxes = hs.map((x) => {
      const id = `ph-${kind}-${x.id}`;
      return [x, h("input", { type: "checkbox", id, value: x.id, checked: kind === "install" ? x.detected && !x.candidate : x.configured })];
    });
    const comps = COMPONENTS.map((c) => [c, h("input", { type: "checkbox", id: `pc-${c}`, value: c, checked: true })]);
    const err = h("div");
    const form = h("form", { onsubmit: async (ev) => {
      ev.preventDefault();
      const harnesses = boxes.filter(([, b]) => b.checked).map(([x]) => x.id);
      const components = comps.filter(([, b]) => b.checked).map(([c]) => c);
      if (!harnesses.length) { err.replaceChildren(errorBox({ message: "Select at least one harness", code: "client_validation" })); return; }
      if (!uninstall && !components.length) { err.replaceChildren(errorBox({ message: "Select at least one component", code: "client_validation" })); return; }
      dlg.close();
      stageAndReview(`Review ${label} plan`,
        () => post(`/api/${label}`, uninstall ? { harnesses } : { harnesses, components }),
        { onApplied: ctx.refresh });
    } },
    h("fieldset", null, h("legend", null, "Harnesses"),
      boxes.map(([x, b]) => h("div", { class: "check" }, b, h("label", { for: b.id }, x.name,
        h("span", { class: "muted small" }, x.detected ? ` (detected${x.version ? " " + x.version : ""})` : " (not detected)"))))),
    !uninstall ? h("fieldset", null, h("legend", null, "Components"),
      comps.map(([c, b]) => h("div", { class: "check" }, b, h("label", { for: b.id }, c)))) : h("p", { class: "muted" }, "Only entries that still match what Atlas wrote are removed; changed entries are reported as conflicts and left alone."),
    err,
    h("p", { class: "muted small" }, "Nothing is written yet: this stages a plan you review next."),
    h("div", { class: "actions" }, h("button", { type: "submit", class: "btn btn-primary" }, "Stage plan"),
      h("button", { type: "button", class: "btn", onclick: () => dlg.close() }, "Cancel")));
    body.append(form);
  });
}

function integration(x) {
  openDialog(`Integration details for ${x.name}`, (body) => {
    const items = COMPONENTS.flatMap((component) => (x.components[component]?.items || []).map((item) => ({ ...item, component })));
    body.append(x.reload_required ? h("p", { class: "notice notice-warn" }, x.reload_required) : null,
      items.length ? table([
        { label: "Component", key: "component" },
        { label: "Entry", key: "key" },
        { label: "Status", render: (item) => pill(item.status) },
        { label: "Path", render: (item) => h("code", { class: "wrap" }, item.path) },
        { label: "Notes", render: (item) => item.reason || "—" },
      ], items, { caption: "Integration paths and status" }) : h("p", { class: "muted" }, "No integration paths reported."));
  }, { wide: true });
}

function inventory(x) {
  openDialog(`Inventory: ${x.name}`, async (body) => {
    body.append(h("p", { class: "muted" }, "Read-only listing of this harness's existing skills and MCP servers. Secret values, env values, args and full URLs are never returned."));
    try {
      const inv = await get(`/api/import/${encodeURIComponent(x.id)}`);
      body.append(h("h3", null, `Skills (${inv.skills.length})`),
        inv.skills.length ? table([
          { label: "Name", key: "name" },
          { label: "Valid", render: (s) => pill(s.valid ? "valid" : "invalid") },
          { label: "Managed by Atlas", render: (s) => yesNo(s.managed_by_atlas) },
          { label: "Importable", render: (s) => yesNo(s.importable) },
          { label: "Path", render: (s) => h("code", { class: "wrap" }, s.path) },
          { label: "Description", render: (s) => s.description || "—" },
        ], inv.skills) : h("p", { class: "muted" }, "No skills found."),
        h("h3", null, `MCP servers (${inv.mcp_servers.length})`),
        inv.mcp_servers.length ? table([
          { label: "Name", render: (m) => m.name || "—" },
          { label: "Details", render: (m) => h("code", { class: "wrap" }, JSON.stringify(Object.fromEntries(Object.entries(m).filter(([k]) => k !== "name")))) },
        ], inv.mcp_servers) : h("p", { class: "muted" }, "No MCP servers found."),
        (inv.notes || []).length ? h("ul", null, inv.notes.map((n) => h("li", null, String(n)))) : null,
        h("p", { class: "muted small" }, "To import a skill, copy its path into Skills → Import (the copy is staged for review)."));
    } catch (e) { body.append(errorBox(e)); }
  }, { wide: true });
}
