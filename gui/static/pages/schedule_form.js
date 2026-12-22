// Form that builds a schedule definition from /api/schedules/options. Nothing is
// sent to the server here: "Put this into the definition" hands the object to onBuild.
import { h, clear, slugify, fmtTime, table, emptyState, pill } from "../lib.js";

const FREQS = [["once", "Once"], ["interval", "Every N minutes"], ["daily", "Every day"],
  ["weekdays", "Weekdays"], ["weekly", "Every week"], ["cron", "Cron expression"]];
const DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const CONTEXTS = [["fresh", "Fresh session"], ["fresh_with_project_context", "Fresh session with project notes"],
  ["fresh_with_task_history", "Fresh session with earlier results"]];
const EVENTS = [["failed", "Failed"], ["succeeded", "Finished"], ["waiting_approval", "Needs my approval"], ["skipped", "Skipped"]];
const DEFAULT_EVENTS = ["failed", "waiting_approval", "skipped"];
const intOrUndef = (s) => { const n = Number.parseInt(s, 10); return String(s).trim() !== "" && Number.isFinite(n) ? n : undefined; };

// Small labelled-field helpers (every input has a <label>), same shape as the wizard.
function field(id, label, input, hint) {
  if (hint) input.setAttribute("aria-describedby", `${id}-hint`);
  return h("div", { class: "field" }, h("label", { for: id }, label), input,
    hint ? h("p", { id: `${id}-hint`, class: "hint" }, hint) : null);
}
function sel(id, entries, value) {
  return h("select", { id }, entries.map(([v, t]) => h("option", { value: v, selected: v === value }, t)));
}
const check = (input, label) => h("div", { class: "check" }, input, h("label", { for: input.id }, label));

const routeText = (r) => `${r.harness || "—"} / ${r.provider} / ${r.model}`;

// Work on request: one field per declared input. `ask(inputs)` gets only what was filled in; Atlas checks every value.
export function requestForm(definition, ask) {
  const inputs = Object.entries(definition.inputs || {});
  const fields = inputs.map(([name, spec]) => {
    const id = `rq-${name}`, start = spec.default === undefined ? "" : String(spec.default);
    const input = spec.type === "boolean" ? sel(id, [["", "not set"], ["true", "yes"], ["false", "no"]], start)
      : h("input", { id, type: spec.type === "integer" ? "number" : "text", value: start, required: Boolean(spec.required), min: spec.minimum, max: spec.maximum, autocomplete: "off" });
    const rule = [spec.description, spec.required ? "required" : null, spec.pattern ? `form: ${spec.pattern}` : null,
      spec.minimum !== undefined || spec.maximum !== undefined ? `from ${spec.minimum ?? "any"} to ${spec.maximum ?? "any"}` : null].filter(Boolean).join(" · ");
    return { name, spec, input, el: field(id, name, input, rule) };
  });
  const send = (e) => {
    e.preventDefault();
    const out = {};
    for (const { name, spec, input } of fields) {
      if (input.value === "") continue;
      out[name] = spec.type === "integer" ? Number(input.value) : spec.type === "boolean" ? input.value === "true" : input.value;
    }
    ask(out);
  };
  return h("form", { onsubmit: send, "aria-label": "Request a run" }, fields.map((f) => f.el),
    inputs.length ? null : h("p", { class: "muted" }, "This work takes no inputs."),
    h("div", { class: "actions" }, h("button", { type: "submit", class: "btn btn-primary" }, "Request a run")));
}

export function scheduleForm(options, onBuild) {
  const o = options || {};
  const routes = [];
  for (const c of o.combinations || []) for (const m of c.models || []) routes.push({ harness: c.harness, provider: c.provider, model: m });
  const routeOpts = routes.map((r, i) => [String(i), routeText(r)]);
  let idTouched = false;

  // 1. What
  const nameIn = h("input", { id: "sf-name", type: "text", autocomplete: "off" });
  const idIn = h("input", { id: "sf-id", type: "text", autocomplete: "off", spellcheck: "false" });
  nameIn.addEventListener("input", () => { if (!idTouched) idIn.value = slugify(nameIn.value); });
  idIn.addEventListener("input", () => { idTouched = true; });
  const projectSel = sel("sf-project", (o.projects || []).map((p) => [p.id, `${p.id}${p.access ? ` (${p.access})` : ""}`]));
  const kindSel = sel("sf-kind", [["agent", "Agent task"], ["command", "Registered command"]], "agent");

  // 2. Agent task
  const agentSel = sel("sf-agent", (o.agents || []).map((a) => [a.id, `${a.id}${a.writes ? " — may change files" : ""}`]));
  const taskIn = h("textarea", { id: "sf-task", rows: "6" });
  const writeBox = h("input", { type: "checkbox", id: "sf-write", "aria-describedby": "sf-write-hint" });
  const writeHint = h("p", { id: "sf-write-hint", class: "hint" });
  const routeSel = sel("sf-route", routeOpts);
  const approvalBox = h("input", { type: "checkbox", id: "sf-approval" });
  const quotaWeek = h("input", { id: "sf-quota-weekly", type: "number", min: "0", max: "100", step: "1", placeholder: "no limit" });
  const quotaSess = h("input", { id: "sf-quota-session", type: "number", min: "0", max: "100", step: "1", placeholder: "no limit" });
  const unknownSel = sel("sf-quota-unknown", [["wait", "Wait"], ["next_route", "Use the next route"], ["fail", "Fail"]], "wait");
  const fallbackSel = sel("sf-fallback", [["none", "none"], ...routeOpts]);
  const updateWrite = () => {
    const agent = (o.agents || []).find((a) => a.id === agentSel.value);
    const project = (o.projects || []).find((p) => p.id === projectSel.value);
    const ok = Boolean(agent && agent.writes) && Boolean(project && project.access === "write");
    writeBox.disabled = !ok;
    if (!ok) writeBox.checked = false;
    writeHint.textContent = ok ? "" : agent && agent.writes ? "the project does not allow changes" : "this agent only reads";
  };
  agentSel.addEventListener("change", updateWrite);
  projectSel.addEventListener("change", updateWrite);

  // 3. Command
  const cmdSel = sel("sf-command", (o.commands || []).map((c) => [c.id, `${c.id}${c.description ? ` — ${c.description}` : ""}`]));
  const paramHost = h("div", { class: "grid-2" });
  const drawParams = () => {
    clear(paramHost);
    const cmd = (o.commands || []).find((c) => c.id === cmdSel.value);
    for (const [name, spec] of Object.entries((cmd && cmd.params) || {})) {
      paramHost.append(field(`sf-param-${name}`, `${name}${spec && spec.required ? " (required)" : ""}`,
        h("input", { id: `sf-param-${name}`, type: "text" }), spec && spec.type ? `Type: ${spec.type}` : null));
    }
  };
  cmdSel.addEventListener("change", drawParams);

  // 4. When (only the inputs matching the chosen frequency exist)
  const freqSel = sel("sf-freq", FREQS, "daily");
  const whenHost = h("div");
  const drawWhen = () => {
    clear(whenHost);
    const f = freqSel.value;
    if (f === "once") whenHost.append(field("sf-when-at", "Date and time", h("input", { id: "sf-when-at", type: "datetime-local" })));
    else if (f === "interval") whenHost.append(field("sf-when-minutes", "Minutes", h("input", { id: "sf-when-minutes", type: "number", min: "1", step: "1" })));
    else if (f === "cron") whenHost.append(field("sf-when-cron", "Expression", h("input", { id: "sf-when-cron", type: "text", placeholder: "0 18 * * 1-5" })));
    else if (f === "weekly") whenHost.append(h("div", { class: "grid-2" },
      field("sf-when-time", "Time", h("input", { id: "sf-when-time", type: "time" })),
      field("sf-when-day", "Day of week", sel("sf-when-day", DAYS.map((d, i) => [String(i), d])))));
    else whenHost.append(field("sf-when-time", "Time", h("input", { id: "sf-when-time", type: "time" })));
  };
  freqSel.addEventListener("change", drawWhen);
  const tzSel = sel("sf-tz", (o.timezones || []).map((t) => [t, t]));

  // 5. Limits
  const timeoutIn = h("input", { id: "sf-timeout", type: "number", min: "1", max: "60", step: "1", value: "15" });
  const attemptsIn = h("input", { id: "sf-attempts", type: "number", min: "1", max: "5", step: "1", value: "1" });
  const harmlessBox = h("input", { type: "checkbox", id: "sf-harmless" });
  const priorityIn = h("input", { id: "sf-priority", type: "number", min: "0", max: "100", step: "1", value: "50" });
  const contextSel = sel("sf-context", CONTEXTS, "fresh");
  const overlapSel = sel("sf-overlap", [["skip", "Skip the new run"], ["queue_one", "Let one run wait"]], "skip");

  // 6. Messages
  const eventInputs = EVENTS.map(([v, label]) => ({ v, label, input: h("input", { type: "checkbox", id: `sf-event-${v}`, checked: DEFAULT_EVENTS.includes(v) }) }));
  const macosBox = h("input", { type: "checkbox", id: "sf-macos" });

  const alertEl = h("p", { class: "hint hint-bad", role: "alert" });
  const build = () => {
    const q = (id) => form.querySelector(`#${id}`);
    alertEl.textContent = "";
    const fail = (msg) => { alertEl.textContent = msg; return null; };
    const name = nameIn.value.trim();
    if (!name) return fail("Name is missing.");
    const id = idIn.value.trim();
    if (!id) return fail("Id is missing.");
    if (!projectSel.value) return fail("Choose a project.");
    const kind = kindSel.value;
    if (kind === "agent" && !agentSel.value) return fail("Choose an agent.");
    if (kind === "command" && !cmdSel.value) return fail("Choose a command.");
    let task = "";
    if (kind === "agent") {
      task = taskIn.value.trim();
      if (!task) return fail("Task is missing.");
    }
    const tz = tzSel.value || undefined;
    const f = freqSel.value;
    let trigger;
    if (f === "once") {
      const at = q("sf-when-at").value;
      if (!at) return fail("Date and time are missing.");
      trigger = { type: "once", at, timezone: tz };
    } else if (f === "interval") {
      const m = intOrUndef(q("sf-when-minutes").value);
      if (m === undefined || m < 1) return fail("Minutes are missing.");
      trigger = { type: "interval", every_seconds: m * 60, timezone: tz };
    } else if (f === "cron") {
      const expression = q("sf-when-cron").value.trim();
      if (!expression) return fail("Cron expression is missing.");
      trigger = { type: "cron", expression, timezone: tz };
    } else {
      const time = q("sf-when-time").value;
      if (!time) return fail("Time is missing.");
      const [H, M] = time.split(":").map((x) => Number.parseInt(x, 10));
      const expression = f === "daily" ? `${M} ${H} * * *` : f === "weekdays" ? `${M} ${H} * * 1-5`
        : `${M} ${H} * * ${Number.parseInt(q("sf-when-day").value, 10)}`;
      trigger = { type: "cron", expression, timezone: tz };
    }
    const step = { id: "main", kind, timeout_seconds: (intOrUndef(timeoutIn.value) || 15) * 60 };
    if (kind === "agent") {
      step.agent = agentSel.value;
      step.task = task;
      if (writeBox.checked) step.write = true;
      const r = routes[Number.parseInt(routeSel.value, 10)];
      if (!r) return fail("Choose a harness and model.");
      const weekly = intOrUndef(quotaWeek.value);
      const session = intOrUndef(quotaSess.value);
      const route = { harness: r.harness, provider: r.provider, model: r.model };
      if (weekly !== undefined || session !== undefined) {
        const min = {};
        if (weekly !== undefined) min.weekly = weekly;
        if (session !== undefined) min.session = session;
        route.quota = { min_remaining: min };
        if (unknownSel.value !== "wait") route.quota.on_unknown = unknownSel.value;
      }
      if (approvalBox.checked) route.requires_approval = true;
      const fb = routes[Number.parseInt(fallbackSel.value, 10)];
      step.execution = fb
        ? { mode: route.quota ? "quota_aware" : "ordered",
            routes: [route, { harness: fb.harness, provider: fb.provider, model: fb.model }] }
        : { mode: "fixed", routes: [route] };
    } else {
      step.command = cmdSel.value;
      const params = {};
      const specs = ((o.commands || []).find((c) => c.id === cmdSel.value) || {}).params || {};
      for (const input of form.querySelectorAll("input[id^='sf-param-']")) {
        const raw = input.value.trim();
        if (!raw) continue;
        const key = input.id.slice("sf-param-".length);
        const type = (specs[key] || {}).type;
        params[key] = type === "boolean" && /^(true|false)$/.test(raw) ? raw === "true" : type === "integer" && /^-?\d+$/.test(raw) ? Number.parseInt(raw, 10) : raw;
      }
      if (Object.keys(params).length) step.params = params;
    }
    const attempts = intOrUndef(attemptsIn.value) || 1;
    const harmless = harmlessBox.checked;
    if (attempts > 1 && !harmless) return fail("More than one attempt needs “Repeating this work is harmless”.");
    if (attempts > 1 || harmless) {
      step.retry = {};
      if (attempts > 1) step.retry.max_attempts = attempts;
      if (harmless) step.retry.idempotent = true;
    }
    const def = { schema_version: 1, id, name, project: projectSel.value, trigger, work: [step] };
    const priority = intOrUndef(priorityIn.value);
    if (priority !== undefined && priority !== 50) def.priority = priority;
    if (contextSel.value !== "fresh") def.session = { policy: contextSel.value };
    if (overlapSel.value !== "skip") def.overlap = overlapSel.value;
    const events = eventInputs.filter((e) => e.input.checked).flatMap((e) => e.v === "succeeded" ? ["succeeded", "completed_unverified"] : [e.v]);
    def.notify = { events, ...(macosBox.checked ? { channels: ["macos"] } : {}) };
    onBuild(def);
    return def;
  };

  const agentFs = h("fieldset", null, h("legend", null, "Agent task"),
    h("div", { class: "grid-2" }, field("sf-agent", "Agent", agentSel), field("sf-route", "Harness and model", routeSel)),
    field("sf-task", "Task", taskIn),
    check(writeBox, "Allow changes to project files"), writeHint,
    check(approvalBox, "Ask me each time before using this route"),
    h("div", { class: "grid-3" },
      field("sf-quota-weekly", "Minimum weekly quota left in %", quotaWeek),
      field("sf-quota-session", "Minimum session quota left in %", quotaSess),
      field("sf-quota-unknown", "If the quota is unknown", unknownSel)),
    field("sf-fallback", "Fallback route", fallbackSel));
  const cmdFs = h("fieldset", null, h("legend", null, "Command"), field("sf-command", "Command", cmdSel), paramHost);
  const applyKind = () => { agentFs.hidden = kindSel.value !== "agent"; cmdFs.hidden = kindSel.value !== "command"; };
  kindSel.addEventListener("change", applyKind);

  const form = h("form", { class: "card", novalidate: true },
    h("fieldset", null, h("legend", null, "What"),
      h("div", { class: "grid-2" }, field("sf-name", "Name", nameIn), field("sf-id", "Id", idIn, "Filled from the name until you edit it.")),
      h("div", { class: "grid-2" }, field("sf-project", "Project", projectSel), field("sf-kind", "Kind of work", kindSel))),
    agentFs, cmdFs,
    h("fieldset", null, h("legend", null, "When"),
      h("div", { class: "grid-2" }, field("sf-freq", "How often", freqSel), field("sf-tz", "Time zone", tzSel)), whenHost),
    h("fieldset", null, h("legend", null, "Limits"),
      h("div", { class: "grid-3" }, field("sf-timeout", "Time limit in minutes", timeoutIn),
        field("sf-attempts", "Attempts", attemptsIn), field("sf-priority", "Priority", priorityIn)),
      check(harmlessBox, "Repeating this work is harmless"),
      h("div", { class: "grid-2" }, field("sf-context", "Context", contextSel), field("sf-overlap", "If an earlier run is still going", overlapSel))),
    h("fieldset", null, h("legend", null, "Messages"),
      h("div", { class: "grid-2" }, eventInputs.map((e) => check(e.input, e.label))),
      check(macosBox, "Also show a macOS notification")),
    h("div", { class: "actions" },
      h("button", { type: "button", class: "btn btn-primary", onclick: build }, "Put this into the definition"), alertEl));
  updateWrite(); drawParams(); drawWhen(); applyKind();
  return form;
}

// Quota readings (from /api/schedules/quota) as a table; resets_at is unix seconds.
export function quotaTable(readings) {
  const rows = readings || [];
  if (!rows.length) return emptyState("No quota readings", "Unknown counts as unavailable for routing; read a quota first.");
  return table([
    { label: "Provider", render: (r) => r.provider || "—" },
    { label: "Pool", render: (r) => r.pool || "—" },
    { label: "Remaining", render: (r) => r.remaining == null ? "unknown" : `${Math.round(r.remaining * 10) / 10} %` },
    { label: "Resets", render: (r) => r.resets_at ? fmtTime(new Date(r.resets_at * 1000).toISOString()) : "—" },
    { label: "Status", render: (r) => pill(r.status) },
  ], rows, { caption: "Quota readings" });
}
