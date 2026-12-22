// Shared Review panel: every mutation in the GUI stages a plan and ends here.
// Apply needs the explicit checkbox and sends {confirm: true, reviewed_id: <id>}.
import { h, clear, get, post, pill, errorBox, announce, icon, fmtTime, shortPath } from "./lib.js";

let atlasRoot = null;
export function setAtlasRoot(r) { atlasRoot = r; }

function diffView(diff) {
  if (!diff) return h("p", { class: "muted" }, "No textual diff (binary, directory metadata or state-only change).");
  const pre = h("pre", { class: "diff", tabindex: "0", "aria-label": "Unified diff (secrets redacted by the backend)" });
  for (const line of diff.split("\n")) {
    let cls = "d-ctx";
    if (line.startsWith("+++") || line.startsWith("---")) cls = "d-file";
    else if (line.startsWith("@@")) cls = "d-hunk";
    else if (line.startsWith("+")) cls = "d-add";
    else if (line.startsWith("-")) cls = "d-del";
    pre.append(h("span", { class: cls }, line + "\n"));
  }
  return pre;
}

function fmtExpiry(plan) {
  if (plan.expires_in_s === undefined || plan.expires_in_s === null) return "—";
  const s = Number(plan.expires_in_s);
  if (s <= 0) return "expired";
  return `${Math.floor(s / 60)} min ${s % 60} s after it was loaded (approval window from policy)`;
}

/**
 * Render a review panel into `host` for a staged plan.
 * @param {HTMLElement} host
 * @param {object} staged  plan returned by a stage endpoint (may carry extras: conflicts, warnings, harnesses)
 * @param {{onApplied?:Function, onDiscarded?:Function, applyLabel?:string}} opts
 */
export async function renderReview(host, staged, opts = {}) {
  clear(host);
  if (!staged || !staged.id) {
    host.append(h("div", { class: "notice" },
      h("p", null, h("strong", null, staged && staged.title ? staged.title : "Nothing to change")),
      h("p", null, (staged && staged.message) || "The backend returned no plan: there is nothing to apply."),
      extras(staged || {})));
    return;
  }
  host.append(h("p", { class: "muted" }, "Loading plan preview…"));
  let plan;
  try {
    plan = await get(`/api/changes/${staged.id}`);
  } catch (e) {
    clear(host).append(errorBox(e, "Could not load plan"));
    return;
  }
  clear(host);
  const titleId = `plan-title-${plan.id}`;
  const panel = h("section", { class: "review", "aria-labelledby": titleId });
  panel.append(
    h("div", { class: "review-head" },
      h("h3", { id: titleId }, plan.title),
      h("div", { class: "review-meta" }, pill(plan.status), " ", h("span", { class: "muted" }, `risk: ${plan.risk || "—"} · plan `), h("code", null, plan.id))),
  );
  if (plan.stale) {
    panel.append(h("div", { class: "notice notice-bad", role: "alert" },
      h("p", null, h("strong", null, "Stale plan. "), "Files changed since this plan was staged. Discard it and stage again."),
      plan.stale_paths && plan.stale_paths.length ? h("ul", { class: "plain mono" }, plan.stale_paths.map((p) => h("li", null, shortPath(p, atlasRoot)))) : null));
  }
  const reasons = plan.approval_reasons || [];
  panel.append(h("div", { class: reasons.length ? "notice notice-warn" : "notice" },
    h("p", null, h("strong", null, reasons.length ? "Owner approval required" : "No extra approval reasons"),
      reasons.length ? " — applying from this local GUI counts as your owner approval:" : " — this plan does not add capabilities or grants."),
    reasons.length ? h("ul", null, reasons.map((r) => h("li", null, r))) : null));
  panel.append(extras({ ...plan, ...staged }));
  panel.append(h("h4", null, "Files"),
    h("ul", { class: "files" }, (plan.files || []).map((f) => h("li", null,
      h("span", { class: `op op-${f.op}` }, f.op), " ", h("code", null, shortPath(f.path, atlasRoot)),
      f.note ? h("span", { class: "muted" }, ` — ${f.note}`) : null))));
  if (plan.reload && plan.reload.length) {
    panel.append(h("h4", null, "Reload notes"), h("ul", null, plan.reload.map((r) => h("li", null, typeof r === "string" ? r : JSON.stringify(r)))));
  }
  panel.append(h("h4", null, "Diff"), diffView(plan.diff));
  if (plan.diff_truncated) {
    panel.append(h("p", { class: "notice notice-warn", role: "alert" }, "Atlas returned only part of the diff. This plan needs a complete review before it can be approved here."));
  }
  panel.append(h("p", { class: "muted small" }, `Staged ${fmtTime(plan.created_at)} · expires ${fmtExpiry(plan)}`));

  const out = h("div", { class: "review-result" });
  if (plan.status === "pending") {
    const cbId = `confirm-${plan.id}`;
    const approvalBlocked = plan.stale || plan.expires_in_s === 0 || plan.diff_truncated;
    const cb = h("input", { type: "checkbox", id: cbId, disabled: approvalBlocked });
    const applyBtn = h("button", { type: "button", class: "btn btn-primary", disabled: true }, icon("check"), opts.applyLabel || "Apply");
    const discardBtn = h("button", { type: "button", class: "btn" }, "Discard");
    cb.addEventListener("change", () => { applyBtn.disabled = cb.disabled || !cb.checked; });
    applyBtn.addEventListener("click", async () => {
      applyBtn.disabled = true; discardBtn.disabled = true; cb.disabled = true;
      clear(out).append(h("p", { class: "muted" }, "Applying…"));
      try {
        const res = await post(`/api/changes/${plan.id}/apply`, { confirm: true, reviewed_id: plan.id });
        clear(out).append(h("div", { class: "notice notice-ok", role: "status" },
          h("p", null, h("strong", null, "Applied. "), res.title || plan.title, res.backup ? ` · backup ${res.backup}` : "")));
        announce(`Applied: ${plan.title}`);
        if (opts.onApplied) opts.onApplied(res);
      } catch (e) {
        clear(out).append(errorBox(e, "Apply failed"));
        announce(`Apply failed: ${e.message}`);
        cb.checked = false;
        cb.disabled = e.code === "stale" || e.code === "forbidden";
        discardBtn.disabled = false;
      }
    });
    discardBtn.addEventListener("click", async () => {
      const previous = { blocked: cb.disabled, checked: cb.checked };
      discardBtn.disabled = true; cb.disabled = true; applyBtn.disabled = true;
      try {
        await post(`/api/changes/${plan.id}/discard`, {});
        clear(out).append(h("p", { class: "notice", role: "status" }, "Plan discarded. Nothing was changed."));
        announce("Plan discarded");
        applyBtn.disabled = true; discardBtn.disabled = true; cb.disabled = true;
        if (opts.onDiscarded) opts.onDiscarded();
      } catch (e) {
        clear(out).append(errorBox(e, "Discard failed"));
        discardBtn.disabled = false;
        cb.disabled = previous.blocked;
        applyBtn.disabled = cb.disabled || !previous.checked;
      }
    });
    panel.append(h("div", { class: "confirm" },
      approvalBlocked ? h("p", null, plan.diff_truncated ? "Reduce the size of the staged change and review it again." : "Stage and review a new plan to apply this change.")
        : h("div", { class: "check" }, cb, h("label", { for: cbId }, "I have reviewed these exact changes")),
      h("div", { class: "actions" }, approvalBlocked ? null : applyBtn, discardBtn)));
  } else {
    panel.append(h("p", { class: "notice" }, `This plan is ${plan.status}; it can no longer be applied.`));
  }
  panel.append(out);
  host.append(panel);
  const heading = panel.querySelector("h3");
  heading.setAttribute("tabindex", "-1");
  heading.focus();
  return plan;
}

function extras(staged) {
  const box = h("div");
  if (staged.conflicts && staged.conflicts.length) {
    box.append(h("div", { class: "notice notice-bad" }, h("p", null, h("strong", null, "Conflicts (left untouched):")),
      h("ul", { class: "plain mono" }, staged.conflicts.map((c) => h("li", null, typeof c === "string" ? c : JSON.stringify(c))))));
  }
  if (staged.warnings && staged.warnings.length) {
    box.append(h("div", { class: "notice notice-warn" }, h("p", null, h("strong", null, "Warnings:")),
      h("ul", null, staged.warnings.map((w) => h("li", null, typeof w === "string" ? w : JSON.stringify(w))))));
  }
  if (staged.meta && staged.meta.conflicts && staged.meta.conflicts.length) {
    box.append(h("div", { class: "notice notice-bad" }, h("p", null, h("strong", null, "Restore conflicts (skipped):")),
      h("ul", { class: "plain mono" }, staged.meta.conflicts.map((c) => h("li", null, String(c))))));
  }
  return box;
}

// ---------------------------------------------------------------- dialogs
export function openDialog(title, build, { wide = false, onClose } = {}) {
  const titleId = "dlg-" + Math.random().toString(36).slice(2);
  const body = h("div", { class: "dialog-body" });
  const closeBtn = h("button", { type: "button", class: "btn btn-icon", "aria-label": "Close dialog" }, icon("x"));
  const dlg = h("dialog", { class: wide ? "dialog dialog-wide" : "dialog", "aria-labelledby": titleId },
    h("div", { class: "dialog-head" }, h("h2", { id: titleId }, title), closeBtn), body);
  closeBtn.addEventListener("click", () => dlg.close());
  dlg.addEventListener("close", () => { dlg.remove(); if (onClose) onClose(); });
  document.body.append(dlg);
  dlg.showModal();
  build(body, dlg);
  return dlg;
}

/** Stage via `stageFn` then show the shared review panel in a dialog. */
export async function stageAndReview(title, stageFn, { onApplied } = {}) {
  let applied = false;
  openDialog(title, async (body) => {
    body.append(h("p", { class: "muted" }, "Staging plan…"));
    let staged;
    try {
      staged = await stageFn();
    } catch (e) {
      clear(body).append(errorBox(e, "Could not stage"));
      announce(`Could not stage: ${e.message}`);
      return;
    }
    announce(`Plan staged: ${staged.title || title}. Review it before applying.`);
    await renderReview(body, staged, { onApplied: (r) => { applied = true; announce("Applied"); } });
  }, { wide: true, onClose: () => { if (applied && onApplied) onApplied(); } });
}

/** Open an already-staged plan by id. */
export function reviewById(id, { onDone } = {}) {
  let changed = false;
  openDialog("Review change", (body) => renderReview(body, { id }, {
    onApplied: () => { changed = true; }, onDiscarded: () => { changed = true; },
  }), { wide: true, onClose: () => { if (changed && onDone) onDone(); } });
}
