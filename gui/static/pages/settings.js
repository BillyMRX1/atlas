import { h, get, post, pill, table, emptyState, fmtTime, getSession, errorBox, announce, shortPath } from "../lib.js";
import { stageAndReview, reviewById } from "../review.js";

function policyRows(obj, prefix = "") {
  const out = [];
  for (const [k, v] of Object.entries(obj || {})) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (v && typeof v === "object" && !Array.isArray(v)) out.push(...policyRows(v, key));
    else out.push({ key, value: Array.isArray(v) ? v.join(", ") : String(v) });
  }
  return out;
}

export async function render(view, _p, ctx) {
  const [st, backups, changes, sess] = await Promise.all([get("/api/status"), get("/api/backups"), get("/api/changes"), getSession()]);
  view.append(h("div", { class: "page-head" }, h("div", null, h("h1", null, "Settings"),
    h("p", { class: "lede" }, "Owner policy, local binding, pending changes and backups. Policy is edited in config/policy.yaml by the owner; this page is read-only for policy."))));

  view.append(h("div", { class: "grid-2" },
    h("section", { class: "card", "aria-labelledby": "bind-h" }, h("h2", { id: "bind-h" }, "Local binding"),
      h("dl", { class: "kv" },
        h("dt", null, "Listening on"), h("dd", null, h("code", null, `${sess.bind}:${sess.port}`)),
        h("dt", null, "Access"), h("dd", null, "Loopback only; session cookie from the one-time launch URL; CSRF token on every change"),
        h("dt", null, "Atlas root"), h("dd", null, h("code", { class: "wrap" }, st.atlas_root)),
        h("dt", null, "Global default model"), h("dd", null, st.global_default_model ? String(st.global_default_model) : "None (inherit)")),
      h("p", { class: "muted small" }, "Closing the GUI changes nothing; the CLI and harness integrations work without it.")),
    h("section", { class: "card", "aria-labelledby": "pol-h" }, h("h2", { id: "pol-h" }, "Policy (read-only)"),
      table([{ label: "Setting", render: (r) => h("code", null, r.key) }, { label: "Value", key: "value" }], policyRows(st.policy), { caption: "Policy" }),
      h("p", { class: "muted small" }, "protected_paths are not exposed to the GUI."))));

  // ------------------------------------------------------------- changes
  const pending = changes.filter((c) => c.status === "pending");
  const other = changes.filter((c) => c.status !== "pending").slice(0, 20);
  const msg = h("div");
  view.append(h("section", { class: "card", "data-section": "changes", "aria-labelledby": "ch-h" }, h("h2", { id: "ch-h" }, `Pending changes (${pending.length})`), msg,
    pending.length ? table([
      { label: "Change", render: (c) => h("span", null, h("strong", null, c.title), h("span", { class: "muted small block" }, c.kind, " · ", h("code", null, c.id))) },
      { label: "Approval", render: (c) => c.requires_owner_approval ? pill("warn", "owner approval") : pill("none", "none") },
      { label: "Staged", render: (c) => fmtTime(c.created_at) },
      { label: "Expires", render: (c) => (c.expires_in_s > 0 ? `in ${Math.ceil(c.expires_in_s / 60)} min` : pill("expired")) },
      { label: "Actions", render: (c) => h("div", { class: "actions" },
        h("button", { type: "button", class: "btn btn-small", onclick: () => reviewById(c.id, { onDone: ctx.refresh }) }, "Review"),
        h("button", { type: "button", class: "btn btn-small", onclick: async () => {
          try { await post(`/api/changes/${c.id}/discard`, {}); announce(`Discarded ${c.title}`); ctx.refresh(); }
          catch (e) { msg.replaceChildren(errorBox(e, "Discard failed")); }
        } }, "Discard")) },
    ], pending, { caption: "Pending changes" }) : emptyState("No pending changes", "Staged plans appear here until they are applied, discarded or expire."),
    other.length ? h("details", null, h("summary", null, `Recent non-pending plans (${other.length})`),
      table([{ label: "Change", key: "title" }, { label: "Status", render: (c) => pill(c.status) }, { label: "Staged", render: (c) => fmtTime(c.created_at) }], other)) : null));

  // ------------------------------------------------------------- backups
  view.append(h("section", { class: "card", "data-section": "backups", "aria-labelledby": "bk-h" }, h("h2", { id: "bk-h" }, `Backups (${backups.length})`),
    h("p", { class: "muted" }, "Atlas backs up each applied plan. Changes made since then appear as restore conflicts. Harness configuration and its ownership record must be restored together."),
    backups.length ? table([
      { label: "Backup", render: (b) => h("span", null, h("strong", null, b.title || b.id), h("span", { class: "muted small block" }, h("code", null, b.id))) },
      { label: "Kind", render: (b) => b.kind || "—" },
      { label: "Created", render: (b) => fmtTime(b.created_at) },
      { label: "Paths", render: (b) => h("ul", { class: "plain small" }, (b.paths || []).map((p) => h("li", null, h("code", { class: "wrap" }, shortPath(p, st.atlas_root))))) },
      { label: "Actions", render: (b) => h("button", { type: "button", class: "btn btn-small", "aria-label": `Plan restore of ${b.title || b.id}`,
        onclick: () => stageAndReview("Review restore", () => post(`/api/backups/${encodeURIComponent(b.id)}/restore`, {}), { onApplied: ctx.refresh }) }, "Plan restore…") },
    ], backups, { caption: "Backups" }) : emptyState("No backups yet", "Backups are created automatically when a plan is applied.")));
}
