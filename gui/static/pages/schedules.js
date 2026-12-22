// Schedules page: status, approvals, schedule table and details, run details,
// YAML editor and inbox. All text goes through the safe helpers.
import { h, append, clear, get, post, pill, table, errorBox, emptyState, announce, fmtTime, kv, command } from "../lib.js";
import { openDialog, renderReview } from "../review.js";
import { toYaml } from "../yaml.js";
import { scheduleForm, requestForm, quotaTable } from "./schedule_form.js";

// State words are shown plainly; completed_unverified is never green.
function stateWord(s) {
  if (s === null || s === undefined || s === "") return "—";
  return s === "completed_unverified" ? "finished, not checked" : String(s).replace(/_/g, " ");
}
const statePill = (s) => pill(s === "completed_unverified" ? "unverified" : s, stateWord(s));

// Inline yes/no confirmation, same pattern as the agents page.
function confirmAction(message, label, onYes) {
  const out = h("div");
  const yes = h("button", { type: "button", class: "btn btn-danger btn-small" }, label);
  const no = h("button", { type: "button", class: "btn btn-small" }, "Cancel");
  const box = h("div", { class: "notice notice-warn", role: "alert" }, h("p", null, message),
    h("div", { class: "actions" }, yes, no));
  no.addEventListener("click", () => { clear(out); no.focus(); });
  yes.addEventListener("click", async () => {
    yes.disabled = true;
    try { await onYes(); } catch (e) { clear(box).append(errorBox(e)); yes.disabled = false; }
  });
  out.append(box);
  return out;
}

// Run an immediate POST (pause, resume, disable), show errors, then refresh.
async function quick(promise, out, refresh) {
  try { await promise; announce("Done"); await refresh(); }
  catch (e) { clear(out).append(errorBox(e, "Request failed")); }
}

// Show a plan (already staged, or staged by fn) in the shared review dialog.
function reviewPlan(title, planFn, ctx) {
  let changed = false;
  openDialog(title, async (body) => {
    body.append(h("p", { class: "muted" }, "Loading plan…"));
    let staged;
    try { staged = await planFn(); } catch (e) { clear(body).append(errorBox(e, "Could not load plan")); return; }
    announce(`Plan staged: ${staged.title || title}. Review it before applying.`);
    await renderReview(body, staged, { onApplied: () => { changed = true; } });
  }, { wide: true, onClose: () => { if (changed && ctx) ctx.refresh(); } });
}

export async function render(view, params, ctx) {
  const [st, approvals, schedules, options, inbox] = await Promise.all([
    get("/api/scheduler/status"), get("/api/approvals"), get("/api/schedules"),
    get("/api/schedules/options"), get("/api/inbox?unread=1"),
  ]);
  const quota = await get("/api/quota");
  view.append(h("div", { class: "page-head" },
    h("div", null, h("h1", null, "Schedules"),
      h("p", { class: "lede" }, "Timed runs. Nothing starts on its own unless the scheduler is running and the schedule is active.")),
    h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-primary", onclick: () => openEditor("", options, ctx) }, "New schedule"))));

  view.append(h("section", { class: "card", "aria-labelledby": "sched-status-h" },
    h("h2", { id: "sched-status-h" }, "Scheduler"),
    (st.daemon || {}).running ? h("p", null, statePill("running"), " The scheduler is running", st.daemon.pid ? ` (pid ${st.daemon.pid})` : "", ".")
      : h("p", { class: "notice notice-warn", role: "alert" }, "The scheduler is not running. Schedules do not start."),
    h("div", null, kv([["Running now", String(st.active ?? "—")], ["Waiting", String(st.waiting ?? "—")], ["Queued", String(st.queued ?? "—")],
      ["Unread messages", String(st.unread ?? "—")], ["Schedules", String(st.schedules ?? "—")]]))));

  if (approvals.length) {
    const sec = h("section", { class: "card", "aria-labelledby": "appr-h" }, h("h2", { id: "appr-h" }, `Approvals waiting (${approvals.length})`));
    for (const a of approvals) {
      const out = h("div");
      const route = a.route ? `${a.route.harness || "—"} / ${a.route.provider || "—"} / ${a.route.model || "—"}` : "—";
      sec.append(h("div", { class: "notice notice-warn" },
        h("p", null, h("strong", null, a.name), " — ", a.message || "(no message)"),
        h("p", { class: "small muted" }, `execution ${a.execution} · route ${route} · waiting since ${fmtTime(a.waiting_since)}`),
        h("div", { class: "actions" },
          h("button", { type: "button", class: "btn btn-primary btn-small", onclick: () => {
            reviewPlan("Review approval plan", () => post(`/api/executions/${encodeURIComponent(a.execution)}/approve`, a.route_index === null ? {} : { route: a.route_index }), ctx);
          } }, "Approve"),
          h("button", { type: "button", class: "btn btn-danger btn-small", onclick: () => {
            out.append(confirmAction(`Reject this approval? The run ${a.execution} will be cancelled.`, "Reject", async () => {
              await post(`/api/executions/${encodeURIComponent(a.execution)}/reject`, {});
              announce("Approval rejected");
              await ctx.refresh();
            }));
          } }, "Reject")),
        out));
    }
    view.append(sec);
  }

  const schedSec = h("section", { class: "card", "aria-labelledby": "sched-h" }, h("h2", { id: "sched-h" }, "Schedules"));
  if (!schedules.length) schedSec.append(emptyState("No schedules yet",
    ["Create one with “New schedule”, the CLI (", command("schedule …"), ") or by staging a YAML definition here."],
    h("button", { type: "button", class: "btn btn-primary", onclick: () => openEditor("", options, ctx) }, "New schedule")));
  else schedSec.append(table([
    { label: "Name", render: (s) => s.error ? h("code", null, s.id)
      : h("button", { type: "button", class: "btn btn-small", "aria-label": `Open details for ${s.id}`, onclick: () => scheduleDetail(s, ctx) }, s.name || s.id) },
    { label: "When", render: (s) => s.when || "—" },
    { label: "Next run", render: (s) => s.next_fire_at ? h("time", { datetime: s.next_fire_at }, fmtTime(s.next_fire_at)) : "—" },
    { label: "Last state", render: (s) => s.last_state ? h("span", null, statePill(s.last_state),
      h("span", { class: "muted small block" }, s.last_run_at ? fmtTime(s.last_run_at) : "")) : "—" },
    { label: "Status", render: (s) => s.error ? h("span", { class: "muted" }, `broken: ${s.error}`)
      : s.active ? h("span", null, pill("active"), s.paused ? h("span", { class: "muted small block" }, `paused${s.pause_reason ? `: ${s.pause_reason}` : ""}`) : null)
        : h("span", null, pill("disabled", "inactive"), s.why ? h("span", { class: "muted small block" }, s.why) : null) },
  ], schedules, { caption: "Schedules" }));
  view.append(schedSec);

  const quotaOut = h("div", null, quotaTable(quota.readings));
  view.append(inboxSection(inbox, ctx), h("section", { class: "card", "aria-labelledby": "quota-h" }, h("h2", { id: "quota-h" }, "Subscription quota"),
    h("p", { class: "muted" }, "As OpenUsage last saw it. Stale and unknown readings never count as available."), quotaOut,
    h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-small", onclick: async () => {
      try { const r = await post("/api/quota/refresh", {}); clear(quotaOut).append(quotaTable(r.readings)); announce("Quota read again"); }
      catch (e) { clear(quotaOut).append(errorBox(e, "Could not read the quota")); }
    } }, "Read again"))));
}

function inboxSection(inbox, ctx) {
  const sec = h("section", { class: "card", "aria-labelledby": "inbox-h" }, h("h2", { id: "inbox-h" }, "Inbox"));
  const out = h("div");
  sec.append(out, h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-small",
    onclick: async () => {
      try { const r = await post("/api/inbox/read", {}); announce(`Marked ${r.changed ?? 0} message(s) read`); await ctx.refresh(); }
      catch (e) { clear(out).append(errorBox(e, "Could not mark read")); }
    } }, "Mark all read")));
  if (!inbox.length) { out.append(emptyState("Inbox is empty", "Failed runs and decisions for you appear here.")); return sec; }
  out.append(h("ul", { class: "plain" }, inbox.map((m) => h("li", null,
    h("strong", null, m.title || m.kind || "message"), m.count > 1 ? ` (${m.count} times)` : null,
    m.execution_id ? h("span", { class: "muted" }, ` (run ${m.execution_id})`) : null,
    h("span", { class: "muted small block" }, fmtTime(m.created_at))))));
  return sec;
}

function helpPanel(o) {
  return h("div", { class: "notice" }, h("h3", null, "Help: valid values"),
    h("p", null, "Projects: ", (o.projects || []).map((p) => `${p.id}${p.access ? ` (${p.access})` : ""}`).join(", ") || "none"),
    h("p", null, "Agents: ", (o.agents || []).map((a) => `${a.id}${a.name ? ` — ${a.name}` : ""}${a.writes ? " (writes)" : ""}`).join(", ") || "none"),
    h("p", null, "Harness / provider / models: ", (o.combinations || []).map((c) => `${c.harness || "—"} / ${c.provider} / ${(c.models || []).join(", ") || "none"}`).join("; ") || "none"),
    h("p", null, "Commands: ", (o.commands || []).map((c) => `${c.id}${c.description ? ` — ${c.description}` : ""}`).join("; ") || "none"),
    h("p", null, "Timezones: ", (o.timezones || []).join(", ") || "—"),
    h("p", null, "Verify profiles: ", (o.verify_profiles || []).join(", ") || "—"));
}

function openEditor(yamlText, options, ctx) {
  openDialog(yamlText ? "Edit schedule" : "New schedule", (body) => {
    const ta = h("textarea", { rows: "18", spellcheck: "false", "aria-label": "Schedule definition (YAML)" });
    ta.value = yamlText;
    const out = h("div");
    const form = h("details", { open: yamlText ? undefined : true }, h("summary", null, "Fill in a form"),
      scheduleForm(options, (def) => { ta.value = toYaml(def); clear(out); announce("The definition below was filled from the form"); ta.focus(); }));
    body.append(form, h("h3", null, "Definition"), ta, h("div", { class: "actions" },
      h("button", { type: "button", class: "btn", onclick: async () => {
        clear(out).append(h("p", { class: "muted" }, "Checking…"));
        try {
          const r = await post("/api/schedules/validate", { text: ta.value });
          clear(out);
          if ((r.problems || []).length) out.append(h("div", { class: "notice notice-bad", role: "alert" },
            h("p", null, "Problems:"), h("ul", null, r.problems.map((p) => h("li", null, p)))));
          else {
            out.append(h("div", { class: "notice notice-ok", role: "status" },
              h("p", null, `No problems. When: ${r.when || "—"}. Next five times: ${(r.next || []).map((t) => fmtTime(t)).join(", ") || "none"}`)));
            if ((r.approval_reasons || []).length) out.append(h("div", { class: "notice notice-warn" },
              h("p", null, "Needs approval:"), h("ul", null, r.approval_reasons.map((x) => h("li", null, x)))));
          }
        } catch (e) { clear(out).append(errorBox(e, "Check failed")); }
      } }, "Check"),
      h("button", { type: "button", class: "btn", onclick: () => reviewPlan("Save schedule", () => post("/api/schedules/stage", { text: ta.value, activate: false }), ctx) }, "Save as inactive"),
      h("button", { type: "button", class: "btn btn-primary", onclick: () => reviewPlan("Save and ask for activation", () => post("/api/schedules/stage", { text: ta.value, activate: true }), ctx) }, "Save and ask for activation")),
      out, helpPanel(options || {}));
  }, { wide: true });
}

async function scheduleDetail(sch, ctx) {
  openDialog(`Schedule ${sch.id}`, async (body) => {
    let d;
    try { d = await get(`/api/schedules/${encodeURIComponent(sch.id)}`); }
    catch (e) { clear(body).append(errorBox(e, "Could not load schedule")); return; }
    const out = h("div");
    const refresh = () => ctx.refresh();
    const def = d.definition || {}, manual = (def.trigger || {}).type === "manual";
    append(body, [
      kv([["When", d.when || "—"], ["Project", (d.definition || {}).project || "—"], ["Next times", (d.next || []).length ? (d.next || []).map((t) => fmtTime(t)).join(", ") : "—"],
        ["State", h("span", null, d.active ? pill("active") : pill("disabled", "inactive"), d.why ? ` — ${d.why}` : "")]]),
      (d.problems || []).length ? h("div", { class: "notice notice-bad", role: "alert" },
        h("p", null, "Problems:"), h("ul", null, d.problems.map((p) => h("li", null, p)))) : null,
      (d.approval_reasons || []).length ? h("div", { class: "notice notice-warn" },
        h("p", null, "Approval reasons:"), h("ul", null, d.approval_reasons.map((p) => h("li", null, p)))) : null,
      h("h3", null, "Steps"), h("ul", null, ((d.definition || {}).work || []).map((s) => h("li", null,
        h("code", null, s.id), ` — ${s.kind.replace(/_/g, " ")}${s.agent || s.command ? `: ${s.agent || s.command}` : ""}`,
        s.task ? h("span", { class: "muted block" }, s.task) : null,
        (s.execution?.routes || []).length ? h("span", { class: "muted small block" }, "routes: " + s.execution.routes.map((r) => `${r.harness || "—"} / ${r.provider || "—"} / ${r.model || "—"}`).join("; ")) : null,
        s.params ? h("span", { class: "muted small block" }, "params: " + JSON.stringify(s.params)) : null))),
      h("h3", null, "YAML"), h("pre", { class: "code", tabindex: "0" }, toYaml(d.definition || {})),
      h("h3", null, "Last 20 runs"), h("div", { id: "sched-runs" }),
      manual ? h("section", null, h("h3", null, "Request a run"),
        (def.outputs || []).length ? h("p", { class: "muted" }, "Produces: ", def.outputs.map((o) => `${o.file} (${o.type})`).join(", ")) : null,
        d.active ? requestForm(def, async (inputs) => {
          clear(out);
          try {
            const r = await post(`/api/schedules/${encodeURIComponent(sch.id)}/run`, { confirm: true, inputs });
            out.append(h("p", { class: "notice notice-ok", role: "status" }, `Requested. Run ${r.execution}.${r.scheduler_running ? "" : " The scheduler is not running, so it waits."}`));
            runDetail(r.execution, refresh);
          } catch (e) { out.append(errorBox(e, "Atlas did not accept this request")); }
        }) : h("p", { class: "muted" }, "It can be requested when it is active.")) : null,
      h("h3", null, "Actions"), out, h("div", { class: "actions" },
        manual ? null : h("button", { type: "button", class: "btn btn-primary", onclick: () => {
          clear(out).append(confirmAction(`Run schedule “${sch.id}” now?`, "Run now", async () => {
            const r = await post(`/api/schedules/${encodeURIComponent(sch.id)}/run`, { confirm: true });
            clear(out).append(h("p", { class: "notice notice-ok" }, `Queued. Execution ${r.execution}.`));
            runDetail(r.execution, refresh);
          }));
        } }, "Run now"),
        d.state?.paused
          ? h("button", { type: "button", class: "btn", onclick: () => quick(post(`/api/schedules/${encodeURIComponent(sch.id)}/resume`, {}), out, refresh) }, "Resume")
          : h("button", { type: "button", class: "btn", onclick: () => quick(post(`/api/schedules/${encodeURIComponent(sch.id)}/pause`, {}), out, refresh) }, "Pause"),
        d.active ? h("button", { type: "button", class: "btn", onclick: () => quick(post(`/api/schedules/${encodeURIComponent(sch.id)}/disable`, {}), out, refresh) }, "Disable") : null,
        d.active ? null : h("button", { type: "button", class: "btn", onclick: () => reviewPlan("Enable schedule", () => post(`/api/schedules/${encodeURIComponent(sch.id)}/enable`, {}), ctx) }, "Enable"),
        h("button", { type: "button", class: "btn btn-danger", onclick: () => reviewPlan("Delete schedule", () => post(`/api/schedules/${encodeURIComponent(sch.id)}/delete`, {}), ctx) }, "Delete"),
        h("button", { type: "button", class: "btn", onclick: async () => {
          try { openEditor(toYaml(d.definition || {}), await get("/api/schedules/options"), ctx); }
          catch (e) { clear(out).append(errorBox(e, "Could not load options")); }
        } }, "Edit"),
        h("button", { type: "button", class: "btn", onclick: async () => {
          const d2 = { ...(d.definition || {}), id: `${sch.id}-copy`.slice(0, 63), name: `${sch.name || sch.id} (copy)` };
          try { openEditor(toYaml(d2), await get("/api/schedules/options"), ctx); }
          catch (e) { clear(out).append(errorBox(e, "Could not load options")); }
        } }, "Duplicate"))]);
    try {
      const runs = await get(`/api/executions?sid=${encodeURIComponent(sch.id)}&limit=20`);
      const host = body.querySelector("#sched-runs");
      clear(host).append(runs.length ? table([
        { label: "Run", render: (e) => h("button", { type: "button", class: "btn btn-small", "aria-label": `Open run ${e.id}`, onclick: () => runDetail(e.id, refresh) }, e.id) },
        { label: "State", render: (e) => statePill(e.state) },
        { label: "Scheduled for", render: (e) => fmtTime(e.scheduled_for) },
        { label: "Started", render: (e) => fmtTime(e.started_at) },
        { label: "Reason", render: (e) => e.reason || "—" },
      ], runs, { caption: "Last 20 runs" }) : emptyState("No runs yet", "This schedule has not run."));
    } catch (e) { body.querySelector("#sched-runs").append(errorBox(e, "Could not load runs")); }
  }, { wide: true });
}

async function runDetail(xid, onDone) {
  openDialog(`Run ${xid}`, async (body) => {
    const draw = async () => {
      let e;
      try { e = await get(`/api/executions/${encodeURIComponent(xid)}`); }
      catch (err) { clear(body).append(errorBox(err, "Could not load run")); return; }
      clear(body);
      body.append(kv([["State", statePill(e.state)], ["Reason", e.reason || "—"], ["Scheduled for", fmtTime(e.scheduled_for)], ["Started", fmtTime(e.started_at)], ["Ended", fmtTime(e.ended_at)]]));
      if ((e.timeline || []).length) body.append(h("h3", null, "Timeline"), h("ul", null, e.timeline.map((t) => h("li", null,
        `${fmtTime(t.at)}: ${stateWord(t.from)} → ${stateWord(t.to)}${t.reason ? ` — ${t.reason}` : ""}`))));
      for (const a of e.attempts || []) {
        const r = a.route;
        body.append(h("div", { class: "notice" },
          h("p", null, h("strong", null, `Attempt ${a.n} · step ${a.step} · ${a.phase}`), " ", statePill(a.outcome)),
          h("p", { class: "small" }, "Route: ", r ? `${r.harness || "—"} / ${r.provider || "—"} / ${r.model || "—"}` : "—", r ? ` · model that answered: ${a.observed_model || "not reported"}` : ""),
          (a.routing_reason || []).length ? h("p", { class: "small muted" }, "Routes considered: ", a.routing_reason.map((c) => `${c.provider}/${c.model}: ${stateWord(c.result)}${c.detail ? ` (${c.detail})` : ""}`).join("; ")) : null,
          a.error ? h("p", { class: "small" }, h("strong", null, "Error: "), `${a.error_category || "error"}: ${a.error}`) : null,
          (a.artifacts || []).length ? h("div", { class: "actions" }, a.artifacts.map((art) => h("button", { type: "button", class: "btn btn-small",
            onclick: () => showArtifact(xid, a.id, art) }, `Artifact: ${art.name}`))) : null));
      }
      if (!e.ended_at) body.append(h("h3", null, "Cancel"), confirmAction(`Ask run ${xid} to stop?`, "Cancel run", async () => {
        await post(`/api/executions/${encodeURIComponent(xid)}/cancel`, {});
        announce("Cancellation requested");
        await draw();
        if (onDone) onDone();
      }));
    };
    await draw();
  }, { wide: true });
}

const TEXT_FILE = /\.(txt|md|json|jsonl|csv|tsv|log|ya?ml|xml|html?|srt|vtt|diff|patch|py|js|ts|css|toml|ini)$/i;

function showArtifact(xid, attemptId, art) {
  const name = art.name;
  openDialog(`Artifact ${name}`, async (body) => {
    if (!TEXT_FILE.test(name)) {
      body.append(h("p", null, `This file (${art.bytes} bytes) is not shown here. To copy it out of Atlas:`), h("p", null, command(`schedule logs ${xid} --attempt ${attemptId} --artifact "${name}" --save <new file>`)));
      return;
    }
    const pre = h("pre", { class: "code", tabindex: "0" });
    const out = h("div"); body.append(out, pre);
    let offset = 0;
    const load = async () => {
      try {
        const a = await get(`/api/executions/${encodeURIComponent(xid)}/artifacts/${encodeURIComponent(attemptId)}?name=${encodeURIComponent(name)}&offset=${offset}`);
        pre.textContent += a.content;
        offset = a.next_offset;
        clear(out);
        if (offset !== null) {
          out.append(h("button", { type: "button", class: "btn btn-small", onclick: load }, "Load more"));
        }
      } catch (e) { clear(out).append(errorBox(e, "Could not load artifact")); }
    };
    await load();
  }, { wide: true });
}
