import { h, get, post, pill, fmtTime, fmtDuration, table, emptyState, errorBox, announce, clear, command } from "../lib.js";
import { openDialog } from "../review.js";

// One readable line per event; every value is rendered as text (already redacted server-side).
export function eventSummary(e) {
  const bits = [e.kind];
  if (e.title) bits.push(e.title);
  else if (e.agent) bits.push(`agent ${e.agent}`);
  if (e.job) bits.push(`job ${e.job}`);
  if (e.harness) bits.push(String(e.harness));
  if (e.tool) bits.push(`tool ${e.tool}`);
  return bits.join(" — ");
}

const SKIP = new Set(["ts", "kind", "status", "title"]);
function details(e) {
  const rest = Object.entries(e).filter(([k]) => !SKIP.has(k));
  if (!rest.length) return h("span", { class: "muted" }, "—");
  return h("span", { class: "small" }, rest.map(([k, v], i) => [i ? " · " : "", h("span", { class: "muted" }, `${k}: `),
    typeof v === "object" && v !== null ? JSON.stringify(v) : String(v)]));
}

export async function render(view, params, ctx) {
  const st = new URLSearchParams(location.hash.split("?")[1] || "");
  const kind = st.get("kind") || "";
  const status = st.get("status") || "";
  const agent = params.agent || "";
  const qs = new URLSearchParams({ limit: "200" });
  if (kind) qs.set("kind", kind);
  if (status) qs.set("status", status);
  const [events, jobs] = await Promise.all([get(`/api/events?${qs}`), get("/api/jobs?limit=50")]);
  const shown = agent ? events.filter((e) => e.agent === agent || e.meta?.agent === agent || (e.title || "").includes(`'${agent}'`)) : events;
  const shownJobs = jobs.filter((job) => (!agent || job.agent === agent) && (!status || job.status === status));

  view.append(h("div", { class: "page-head" }, h("div", null, h("h1", null, "Activity"),
    h("p", { class: "lede" }, "Redacted event log and delegated jobs. Values are redacted by the backend before they reach this page."))));

  const kindIn = h("input", { id: "f-kind", type: "text", value: kind, placeholder: "e.g. change.applied", list: "kinds" });
  const statusSel = h("select", { id: "f-status" },
    [...new Set(["", "succeeded", "failed", "pass", "refused", "denied", "cancelled", "running", "lost", "draft", "loaded", status])].map((s) =>
      h("option", { value: s, selected: s === status }, s || "any")));
  const agentIn = h("input", { id: "f-agent", type: "text", value: agent, placeholder: "agent slug" });
  const kinds = [...new Set(events.map((e) => e.kind))].sort();
  const form = h("form", { class: "filters", "aria-label": "Filter activity", onsubmit: (ev) => {
    ev.preventDefault();
    const q = new URLSearchParams();
    if (kindIn.value.trim()) q.set("kind", kindIn.value.trim());
    if (statusSel.value) q.set("status", statusSel.value);
    if (agentIn.value.trim()) q.set("agent", agentIn.value.trim());
    location.hash = `#/activity${q.toString() ? "?" + q : ""}`;
  } },
  h("div", { class: "field" }, h("label", { for: "f-kind" }, "Event kind (exact)"), kindIn, h("datalist", { id: "kinds" }, kinds.map((k) => h("option", { value: k })))),
  h("div", { class: "field" }, h("label", { for: "f-status" }, "Status"), statusSel),
  h("div", { class: "field" }, h("label", { for: "f-agent" }, "Agent"), agentIn),
  h("div", { class: "field field-actions" }, h("button", { type: "submit", class: "btn btn-primary" }, "Apply filters"),
    h("a", { class: "btn", href: "#/activity" }, "Clear")));

  // ------------------------------------------------------------------ jobs
  const jobsSection = h("section", { class: "card", "aria-labelledby": "jobs-h" }, h("h2", { id: "jobs-h" }, "Jobs (delegated runs)"));
  if (!jobs.length) {
    jobsSection.append(emptyState("No jobs yet", ["Jobs appear when a harness or the CLI delegates a run to a provider (", command("run …"), "). The GUI never starts runs on its own."]));
  } else if (!shownJobs.length) {
    jobsSection.append(emptyState("No matching jobs", "Clear the status or agent filter to see other recorded jobs."));
  } else {
    const out = h("div");
    jobsSection.append(table([
      { label: "Job", render: (j) => h("code", null, j.job_id) },
      { label: "Status", render: (j) => pill(j.status) },
      { label: "Agent", render: (j) => j.agent || "—" },
      { label: "Provider / model", render: (j) => h("div", null,
        `${j.provider || "—"} / ${j.observed_model || "unverified"}`,
        j.requested_model ? h("span", { class: "muted small block" }, `Requested ${j.requested_model}`) : null) },
      { label: "Started", render: (j) => fmtTime(j.started_at || j.created_at) },
      { label: "Duration", render: (j) => fmtDuration(j.duration_s) },
      { label: "Error", render: (j) => j.error_category || "—" },
      { label: "Actions", render: (j) => h("div", { class: "actions" },
        h("button", { type: "button", class: "btn btn-small", onclick: () => showJob(j.job_id), "aria-label": `Details for job ${j.job_id}` }, "Details"),
        ["running", "starting"].includes(j.status) ? h("button", { type: "button", class: "btn btn-small btn-danger", "aria-label": `Cancel job ${j.job_id}`, onclick: async (event) => {
          const button = event.currentTarget;
          button.disabled = true;
          try {
            const r = await post(`/api/jobs/${j.job_id}/cancel`, {});
            const result = r.status === "cancelled" ? `Job ${j.job_id} cancelled` : r.cancelled ? `Cancellation requested for ${j.job_id}`
              : `Cancellation refused: ${r.reason || r.not_cancelled?.[0]?.reason || r.status}`;
            announce(result);
            clear(out).append(h("p", { class: "notice" }, result));
            if (r.cancelled) await ctx.refresh();
          } catch (e) { clear(out).append(errorBox(e, "Cancel failed")); }
          finally { button.disabled = false; }
        } }, "Cancel") : null) },
    ], shownJobs, { caption: "Jobs" }), out);
  }

  const evSection = h("section", { class: "card", "aria-labelledby": "ev-h" },
    h("h2", { id: "ev-h" }, `Events (${shown.length}${events.length >= 200 ? ", most recent 200" : ""})`));
  evSection.append(shown.length ? table([
    { label: "Time", render: (e) => h("time", { datetime: e.ts }, fmtTime(e.ts)) },
    { label: "Kind", render: (e) => h("code", null, e.kind) },
    { label: "Status", render: (e) => e.status ? pill(e.status) : h("span", { class: "muted" }, "—") },
    { label: "Summary", render: (e) => e.title || (e.agent ? `agent ${e.agent}` : "—") },
    { label: "Details", render: details },
  ], shown, { caption: "Events" }) : emptyState("No matching events", kind || status || agent ? "Try clearing the filters." : "Nothing has been recorded yet."));

  view.append(form, jobsSection, evSection);
}

function showJob(id) {
  openDialog(`Job ${id}`, async (body) => {
    try {
      const j = await get(`/api/jobs/${id}`);
      if (j.result?.compact) {
        body.append(h("h3", null, "Result"), h("pre", { class: "code prose", tabindex: "0" }, j.result.compact),
          j.result.truncated ? h("p", { class: "muted small" }, "This is the compact result. The full result uses the retrieval handle below.") : null);
      }
      body.append(h("h3", null, "Redacted job record"), h("pre", { class: "code", tabindex: "0" }, JSON.stringify(j, null, 2)));
    } catch (e) { body.append(errorBox(e)); }
  }, { wide: true });
}
