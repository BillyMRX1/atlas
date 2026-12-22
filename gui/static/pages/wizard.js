// Drafts persist on step transitions and when the user chooses Save draft.
import { h, get, post, pill, errorBox, clear, announce, icon, copyButton, slugify, SLUG_RE, agentHref } from "../lib.js";
import { toYaml } from "../yaml.js";
import { renderReview } from "../review.js";
import { checksView, usage } from "./agents.js";

const STEPS = ["Identity", "Instructions & Skills", "Tools & Permissions", "Execution", "Validate", "Review & Create"];
const TAG_RE = /^[a-z0-9][a-z0-9-]{0,30}$/;
const GRANT_RE = /^[a-z0-9][a-z0-9_-]*\.(?:[A-Za-z0-9_.-]+|\*)$/;
const REQUIREMENTS = ["vision", "tool_calling", "long_context", "structured_output", "filesystem_read", "filesystem_write", "browser", "code_mode", "local_only"];
const ACCESS = ["allow", "read_only", "ask", "deny"];
const AI_PROMPT = "Create a reusable UI/UX designer specialist in Atlas that can review screenshots and produce accessible designs. "
  + "Draft its name, slug, description and AGENT.md instructions, suggest relevant existing shared skills, don't install new tools "
  + "or grant MCP access, and stage it as an Atlas draft for my review.";

let S = null; // wizard state survives re-renders (Refresh button) of the same route
let renderNumber = 0;

function freshForm() {
  return {
    method: "blank", dupFrom: "", name: "", slug: "", description: "", category: "general", tags: "", availability: "global",
    instructions: "", skills: [], extraSkills: "", filesystem: "read_only", network: "none", grants: {}, toolGrants: {}, destinations: "",
    provider: "inherit", model: "inherit", allowProv: true, allowModel: true, sandbox: true,
    timeout: "600", depth: "1", concurrency: "1", requirements: [], activate: true,
  };
}

const asList = (value) => Array.isArray(value) ? value : [];
const asRecord = (value) => value && typeof value === "object" && !Array.isArray(value) ? value : {};
const asText = (value, fallback = "") => typeof value === "string" ? value : fallback;

function formFromProfile(p, f = freshForm()) {
  const ex = asRecord(p.execution);
  const perm = asRecord(p.permissions);
  const grants = (value) => Object.fromEntries(asList(value).filter((g) => typeof g?.tool === "string" && ACCESS.includes(g.access))
    .map((g) => [g.tool, g.access]));
  return {
    ...f, name: asText(p.name), slug: asText(p.id, f.slug), description: asText(p.description), category: asText(p.category),
    tags: asList(p.tags).join(", "), availability: asText(p.scope?.availability, "global"),
    skills: asList(p.skills).filter((id) => typeof id === "string"), extraSkills: "", filesystem: asText(perm.filesystem, "read_only"), network: asText(perm.network, "none"),
    grants: grants(perm.mcp_tools), toolGrants: grants(perm.tools),
    destinations: asList(perm.external_destinations).join(", "), provider: asText(ex.provider, "inherit"), model: asText(ex.model, "inherit"),
    allowProv: ex.allow_provider_override !== false, allowModel: ex.allow_model_override !== false,
    sandbox: ex.sandbox_required !== false, timeout: ex.timeout_seconds != null ? String(ex.timeout_seconds) : "",
    depth: ex.max_delegation_depth != null ? String(ex.max_delegation_depth) : "",
    concurrency: ex.max_concurrency != null ? String(ex.max_concurrency) : "", requirements: asList(p.requirements),
  };
}

function splitList(s) { return String(s || "").split(",").map((x) => x.trim()).filter(Boolean); }
function intOrUndef(s) { const n = Number.parseInt(s, 10); return Number.isFinite(n) && String(n) === String(s).trim() ? n : undefined; }

export function buildProfile(form, base = {}) {
  const ex = asRecord(base.execution);
  const perm = asRecord(base.permissions);
  const skills = [...new Set([...form.skills, ...splitList(form.extraSkills)])];
  const grants = (values) => Object.entries(values).filter(([, access]) => access).map(([tool, access]) => ({ tool, access }));
  const prof = {
    schema_version: 1,
    id: form.slug,
    name: form.name,
    description: form.description,
    category: form.category || undefined,
    tags: splitList(form.tags),
    scope: { ...asRecord(base.scope), availability: form.availability },
    instructions: /^[A-Za-z0-9_.-]+\.md$/.test(base.instructions || "") ? base.instructions : "AGENT.md",
    skills,
    private_skills: asList(base.private_skills),
    requirements: [...form.requirements],
    execution: {
      ...ex,
      provider: form.provider || "inherit",
      model: form.model || "inherit",
      allow_provider_override: form.allowProv,
      allow_model_override: form.allowModel,
      allowed_providers: ex.allowed_providers || [],
      automatic_fallback: false,
      sandbox_required: form.sandbox,
      timeout_seconds: intOrUndef(form.timeout),
      max_delegation_depth: intOrUndef(form.depth),
      max_concurrency: intOrUndef(form.concurrency),
    },
    permissions: {
      ...perm,
      project_scope: "invocation_authorized",
      filesystem: form.filesystem,
      network: form.network,
      mcp_tools: grants(form.grants),
      tools: grants(form.toolGrants),
      external_destinations: splitList(form.destinations),
    },
  };
  return prof;
}

function files() {
  const prof = buildProfile(S.form, S.base);
  return { "profile.yaml": toYaml(prof), [prof.instructions]: S.form.instructions };
}

// --------------------------------------------------------------- entry
export async function render(view, params, ctx) {
  const request = ++renderNumber;
  const key = `${params.mode}:${params.slug || ""}:${params.from || ""}`;
  if (!S || S.key !== key || !ctx.soft) {
    const next = { key, mode: params.mode, step: 1, maxStep: 1, form: freshForm(), base: {}, draftSaved: false,
      validation: null, staged: null, done: null, busy: false, draftFiles: [] };
    if (params.mode === "duplicate" && params.from) {
      const src = await get(`/api/agents/${encodeURIComponent(params.from)}`);
      next.base = src.profile || {};
      next.form = formFromProfile(src.profile || {});
      next.form.method = "duplicate"; next.form.dupFrom = params.from;
      next.form.name = `${asText(src.name, params.from).slice(0, 73)} (copy)`; next.form.slug = `${params.from.slice(0, 43).replace(/-+$/, "")}-copy`; next.slugTouched = true;
      next.form.instructions = src.instructions_text || "";
      next.draftFiles = src.files || [];
    }
    if (params.mode === "resume") await loadDraft(next, params.slug);
    if (request !== renderNumber) return;
    S = next;
  }
  const current = S;
  const [skills, mcp, tools, models, st, agents] = await Promise.all([get("/api/skills"), get("/api/mcp"), get("/api/tools"), get("/api/models"), get("/api/status"), get("/api/agents")]);
  if (request !== renderNumber || S !== current) return;
  S.data = { skills, mcp, tools, models, policy: st.policy || {}, agents };
  draw(view);
}

async function loadDraft(next, slug) {
  const [all, draft] = await Promise.all([get("/api/agents"), get(`/api/agents/drafts/${encodeURIComponent(slug)}`)]);
  const registered = all.find((x) => x.slug === slug && x.status !== "draft");
  next.base = draft.profile || {};
  next.form = formFromProfile(draft.profile || {});
  next.form.slug = slug;
  next.form.activate = !registered || registered.status === "active";
  next.slugTouched = true;
  next.draftSaved = true;
  next.mode = registered ? "edit" : "resume";
  next.form.instructions = draft.instructions_text || "";
  next.draftFiles = draft.files || [];
  next.maxStep = 5;
}

// ---------------------------------------------------------------- frame
function draw(view) {
  clear(view);
  const title = S.mode === "edit" ? `Edit agent ${S.form.slug}` : S.mode === "resume" ? `Resume draft ${S.form.slug}` : "Create agent";
  view.append(h("p", { class: "crumbs" }, h("a", { href: "#/agents" }, "Agents"), " / ", title),
    h("div", { class: "page-head" }, h("div", null, h("h1", null, title),
      h("p", { class: "lede" }, "Drafts are saved in the Atlas folder as you go and only take effect after validation, review and your explicit apply."))));
  if (S.done) { view.append(success()); return; }

  const stepNav = h("ol", { class: "steps", "aria-label": "Wizard steps" }, STEPS.map((label, i) => {
    const n = i + 1;
    const cur = n === S.step;
    const reachable = n === 1 || (S.draftSaved && n <= S.maxStep && (n < 6 || (S.step === 5 && S.validation?.ok)));
    return h("li", { class: cur ? "current" : n < S.step ? "done" : "" },
      reachable && !cur ? h("button", { type: "button", class: "step-btn", onclick: () => go(view, n) }, h("span", { class: "step-n" }, String(n)), label)
        : h("span", { class: "step-btn", "aria-current": cur ? "step" : null }, h("span", { class: "step-n" }, String(n)), label));
  }));
  const body = h("div", { class: "wizard-body" });
  const side = h("aside", { class: "wizard-side card", "aria-label": "Live preview" });
  view.append(stepNav, h("div", { class: "wizard" }, h("section", { class: "card wizard-main", "aria-labelledby": "step-h" }, body), side));
  const renderSide = () => drawSide(side);
  [null, step1, step2, step3, step4, step5, step6][S.step](body, view, renderSide);
  renderSide();
  body.addEventListener("input", renderSide);
  body.addEventListener("change", renderSide);
}

function drawSide(side) {
  clear(side);
  let yaml;
  try { yaml = toYaml(buildProfile(S.form, S.base)); } catch (e) { yaml = `# cannot render: ${e.message}`; }
  side.append(h("h2", null, "Preview"),
    h("p", { class: "muted small" }, "Folder after apply: ", h("code", null, `agents/${S.form.slug || "<slug>"}/`)),
    h("ul", { class: "plain mono small" }, [...new Set(["profile.yaml", S.base.instructions || "AGENT.md", ...S.draftFiles])].map((file) => h("li", null, file))),
    h("p", { class: "muted small" }, S.draftSaved ? "Save your changes before leaving the wizard." : "The draft is saved when you continue from Identity."),
    h("h3", null, "profile.yaml"), h("pre", { class: "code small", tabindex: "0", "aria-label": "Generated profile.yaml" }, yaml));
}

async function go(view, n) {
  if (!validNumbers(view)) return;
  await whileSaving(view, async (state) => {
    if (state.draftSaved && state.step <= 4 && !(await save(view))) return;
    if (S !== state || !view.isConnected) return;
    changeStep(view, n);
  });
}

function validNumbers(view) {
  const invalid = [...view.querySelectorAll("input[type=number]")].find((input) => !input.validity.valid);
  if (!invalid) return true;
  invalid.reportValidity();
  return false;
}

function changeStep(view, n) {
  S.step = n;
  S.maxStep = Math.max(S.maxStep, n);
  draw(view);
  const hd = view.querySelector("#step-h");
  if (hd) hd.focus();
}

async function whileSaving(view, work) {
  const state = S;
  if (state.busy) return;
  state.busy = true;
  const focus = document.activeElement;
  const controls = [...view.querySelectorAll("button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled)")];
  controls.forEach((control) => { control.disabled = true; });
  try { await work(state); }
  finally {
    state.busy = false;
    controls.forEach((control) => { control.disabled = false; });
    if (focus?.isConnected && document.activeElement === document.body) focus.focus();
  }
}

async function save(view) {
  const state = S;
  try {
    await post(`/api/agents/drafts/${encodeURIComponent(state.form.slug)}/files`, { files: files() });
    state.validation = null;
    return true;
  } catch (e) {
    showErr(view, e, "Could not save the draft");
    return false;
  }
}

function showErr(view, e, prefix) {
  const host = view.querySelector(".step-error");
  if (host) {
    const alert = errorBox(e, prefix);
    alert.setAttribute("tabindex", "-1");
    clear(host).append(alert);
    alert.focus();
  }
  announce(`${prefix}: ${e.message}`);
}

function stepHead(n, extra) {
  return [h("h2", { id: "step-h", tabindex: "-1" }, `Step ${n} of ${STEPS.length}: ${STEPS[n - 1]}`), extra ? h("p", { class: "muted" }, extra) : null];
}

function navButtons(view, { back = true, nextLabel = "Next", onNext, nextDisabled = false } = {}) {
  return h("div", { class: "wizard-nav" },
    h("div", { class: "step-error" }),
    h("div", { class: "actions" },
      back && S.step > 1 ? h("button", { type: "button", class: "btn", onclick: () => go(view, S.step - 1) }, "Back") : null,
      S.draftSaved && S.step > 1 && S.step < 5 ? h("button", { type: "button", class: "btn", onclick: () => {
        if (validNumbers(view)) whileSaving(view, async (state) => {
          if (await save(view)) announce(`Draft ${state.form.slug} saved`);
        });
      } }, "Save draft") : null,
      onNext ? h("button", { type: "button", class: "btn btn-primary", disabled: nextDisabled, onclick: onNext }, nextLabel) : null,
      h("a", { class: "btn btn-ghost", href: "#/agents" }, S.draftSaved ? "Leave (draft is kept)" : "Cancel")));
}

// Small labelled-field helpers (every input has a <label>).
function field(id, label, input, hint) {
  if (hint) input.setAttribute("aria-describedby", `${id}-hint`);
  return h("div", { class: "field" }, h("label", { for: id }, label), input, hint ? h("p", { id: `${id}-hint`, class: "hint" }, hint) : null);
}
function radios(name, legend, options, value, onChange, hint, disabled = false) {
  return h("fieldset", { class: "radios" }, h("legend", null, legend),
    options.map(([v, l, d]) => {
      const id = `${name}-${v}`;
      return h("div", { class: "check" },
        h("input", { type: "radio", name, id, value: v, checked: v === value, disabled, onchange: () => onChange(v) }),
        h("label", { for: id }, l, d ? h("span", { class: "muted small block" }, d) : null));
    }), hint ? h("p", { class: "hint" }, hint) : null);
}
function checkbox(id, label, checked, onChange, desc) {
  return h("div", { class: "check" }, h("input", { type: "checkbox", id, checked, onchange: (e) => onChange(e.target.checked) }),
    h("label", { for: id }, label, desc ? h("span", { class: "muted small block" }, desc) : null));
}

// ---------------------------------------------------------------- step 1
function step1(body, view, renderSide) {
  const f = S.form;
  const locked = S.draftSaved;
  const slugMsg = h("p", { id: "w-slug-hint", class: "hint", "aria-live": "polite" });
  const slugIn = h("input", { id: "w-slug", type: "text", value: f.slug, readOnly: locked, required: true, autocomplete: "off", spellcheck: "false", "aria-describedby": "w-slug-hint", "aria-invalid": "false" });
  const nameIn = h("input", { id: "w-name", type: "text", value: f.name, required: true, maxlength: "80", autocomplete: "off" });
  const checkSlug = () => {
    const s = slugIn.value;
    let m = "Folder name: lowercase letters, digits and hyphens, 1–48 chars, starting and ending with a letter or digit.";
    let bad = false;
    if (!s) { bad = true; m = "Slug is required. " + m; }
    else if (!SLUG_RE.test(s)) { bad = true; m = `“${s}” is not a valid slug. ` + m; }
    else if (!locked && S.data.agents.some((a) => a.slug === s)) {
      bad = true; m = `An agent or draft named “${s}” already exists — choose another slug${S.data.agents.some((a) => a.slug === s && a.status === "draft") ? " or resume that draft from the Agents list" : ""}.`;
    } else if (locked) m = "The slug is fixed once the draft is saved (discard the draft to choose another).";
    else m = `OK — will be created as agents/${s}/`;
    slugMsg.textContent = m;
    slugMsg.className = bad ? "hint hint-bad" : "hint";
    slugIn.setAttribute("aria-invalid", String(bad));
    return !bad;
  };
  nameIn.addEventListener("input", () => {
    f.name = nameIn.value;
    if (!S.slugTouched && !locked) { slugIn.value = slugify(nameIn.value); f.slug = slugIn.value; }
    checkSlug();
  });
  slugIn.addEventListener("input", () => { S.slugTouched = true; f.slug = slugIn.value; checkSlug(); });
  const desc = h("textarea", { id: "w-desc", rows: "3", maxlength: "600", required: true, oninput: (e) => { f.description = e.target.value; } });
  desc.value = f.description;
  const cat = h("input", { id: "w-cat", type: "text", value: f.category, maxlength: "40", oninput: (e) => { f.category = e.target.value; } });
  const tags = h("input", { id: "w-tags", type: "text", value: f.tags, placeholder: "design, accessibility", oninput: (e) => { f.tags = e.target.value; } });
  const registered = S.data.agents.filter((a) => a.status !== "draft");
  const methodHost = h("div");
  const importIn = h("input", { id: "w-import", type: "file", accept: "application/json,.json" });
  const drawMethod = () => {
    clear(methodHost);
    if (f.method === "duplicate") {
      if (!registered.length) { methodHost.append(h("p", { class: "notice" }, "There are no registered agents to duplicate yet.")); return; }
      const sel = h("select", { id: "w-dup", disabled: locked, onchange: (e) => { location.hash = `#/agents/new?from=${encodeURIComponent(e.target.value)}`; } },
        h("option", { value: "" }, "Choose an agent…"), registered.map((a) => h("option", { value: a.slug, selected: a.slug === f.dupFrom }, `${a.name} (${a.slug})`)));
      methodHost.append(field("w-dup", "Agent to duplicate", sel, "Copies its files into a new draft with a new slug; its grants are re-reviewed before apply."));
    } else if (f.method === "import") {
      methodHost.append(field("w-import", "Draft JSON file", importIn,
        ["Use the same format as ", h("code", null, "atlas agents create <slug> --spec draft.json"), ". The files object can include profile.yaml, Markdown instructions, and agent-local files. The slug becomes the package id when you save in the wizard."]));
    } else if (f.method === "ai") {
      methodHost.append(h("div", { class: "notice notice-info" },
        h("p", null, h("strong", null, "AI-assisted drafting happens in your harness, not here. "),
          "The GUI never calls a model. Ask any Atlas-aware session (Claude Code, Codex, Antigravity, Pi…) to draft the agent; it stages a draft through Atlas, which then appears in the Agents list for you to resume, validate and review."),
        h("p", null, "Example prompt:"),
        h("pre", { class: "code wrap-pre" }, AI_PROMPT), copyButton(AI_PROMPT, "Copy prompt"),
        h("p", { class: "muted small" }, "You can also continue here with a blank draft.")));
    }
  };
  body.append(...stepHead(1, "Who the agent is and where it can be used."),
    radios("w-method", "Creation method", [
      ["blank", "Blank", "Start from the Atlas template."],
      ["duplicate", "Duplicate existing", "Start from a registered agent."],
      ["import", "Import a draft", "Use a structured JSON package."],
      ["ai", "AI-assisted", "Ask a harness to draft it (explained below)."],
    ], f.method, (v) => { f.method = v; drawMethod(); }, locked ? "The draft already exists." : null, locked),
    methodHost,
    field("w-name", "Agent name", nameIn),
    h("div", { class: "field" }, h("label", { for: "w-slug" }, "Slug / folder name"), slugIn, slugMsg),
    field("w-desc", "Description / purpose", desc, "What it is for and what it produces (max 600 characters)."),
    h("div", { class: "grid-2" }, field("w-cat", "Category", cat, "Free text, e.g. design, engineering, research."),
      field("w-tags", "Tags", tags, "Comma-separated; lowercase letters, digits and hyphens.")),
    radios("w-scope", "Scope", [["global", "Global", "Available in any project it is invoked from."], ["project", "Project", "Only for projects that authorize it in config/projects.yaml."]],
      f.availability, (v) => { f.availability = v; renderSide(); }),
    navButtons(view, { onNext: () => whileSaving(view, async (state) => {
      if (f.method === "ai" && !f.name) { showErr(view, { message: "Continue with a blank draft by filling in name and description, or create it from a harness.", code: "client_validation" }, "AI-assisted"); return; }
      const problems = [];
      if (!checkSlug()) problems.push("slug is invalid");
      if (f.method !== "import" && !f.name.trim()) problems.push("name is required");
      if (f.method !== "import" && !f.description.trim()) problems.push("description is required");
      const badTags = splitList(f.tags).filter((t) => !TAG_RE.test(t));
      if (badTags.length) problems.push(`invalid tag(s): ${badTags.join(", ")}`);
      if (f.method === "duplicate" && !f.dupFrom) problems.push("choose an agent to duplicate");
      if (f.method === "import" && !importIn.files.length) problems.push("choose a draft JSON file");
      if (problems.length) { showErr(view, { message: problems.join("; "), code: "client_validation" }, "Fix these first"); return; }
      if (!state.draftSaved) {
        try {
          const body = { slug: f.slug, name: f.name, description: f.description };
          if (f.method === "duplicate") body.from_agent = f.dupFrom;
          if (f.method === "import") {
            const file = importIn.files[0];
            if (file.size > 1_000_000) throw new Error("This draft JSON exceeds the Atlas GUI request limit of 1 MB.");
            const spec = JSON.parse(await file.text());
            if (!spec || typeof spec !== "object" || Array.isArray(spec) || !spec.files || typeof spec.files !== "object" || Array.isArray(spec.files)) {
              throw new Error("The draft JSON file must contain a files object mapping paths to file contents.");
            }
            await post("/api/agents/drafts", { slug: f.slug, name: spec.name || f.name, description: spec.description || f.description, files: spec.files });
            if (S === state && view.isConnected) location.hash = `#/agents/draft/${encodeURIComponent(f.slug)}`;
            return;
          }
          const draft = await post("/api/agents/drafts", body);
          state.draftSaved = true;
          state.draftFiles = draft.files || [];
          if (f.method !== "duplicate") {
            const d = await get(`/api/agents/drafts/${encodeURIComponent(f.slug)}`);
            if (!f.instructions) f.instructions = d.instructions_text || "";
            state.base = d.profile || {};
          }
        } catch (e) {
          showErr(view, e, "Could not create the draft");
          if (e.code === "agent_error" && /already exists/.test(e.message)) {
            view.querySelector(".step-error").append(h("p", null, h("a", { href: `#/agents/draft/${encodeURIComponent(f.slug)}` }, `Resume the existing draft '${f.slug}'`)));
          }
          return;
        }
      }
      if (S !== state || !view.isConnected || !(await save(view))) return;
      announce(`Draft ${f.slug} saved`);
      if (S === state && view.isConnected) changeStep(view, 2);
    }) }));
  drawMethod();
  checkSlug();
}

// ---------------------------------------------------------------- step 2
function step2(body, view) {
  const f = S.form;
  const ta = h("textarea", { id: "w-instr", rows: "18", class: "mono", spellcheck: "true", "aria-describedby": "w-instr-hint",
    oninput: (e) => { f.instructions = e.target.value; } });
  ta.value = f.instructions;
  const skills = S.data.skills;
  const known = new Set(skills.map((s) => s.id));
  const extra = h("input", { id: "w-extra-skills", type: "text", value: f.extraSkills, placeholder: "skill-id, another-skill", oninput: (e) => { f.extraSkills = e.target.value; } });
  const missing = f.skills.filter((s) => !known.has(s));
  body.append(...stepHead(2, "The agent's instructions and the shared skills it references."),
    h("div", { class: "field" }, h("label", { for: "w-instr" }, `Instructions (${S.base.instructions || "AGENT.md"}, Markdown)`), ta,
      h("p", { id: "w-instr-hint", class: "hint" }, "Plain Markdown. Validation flags prompt-injection phrases and secret values.")),
    h("fieldset", null, h("legend", null, "Shared skills (referenced, never copied)"),
      skills.length ? skills.map((s) => checkbox(`w-sk-${s.id}`, s.id, f.skills.includes(s.id), (on) => {
        f.skills = on ? [...new Set([...f.skills, s.id])] : f.skills.filter((x) => x !== s.id);
      }, `${s.valid ? "" : "INVALID · "}${s.enabled ? "" : "disabled · "}${s.description}`)) : h("p", { class: "muted" }, "No shared skills yet."),
      missing.map((id) => checkbox(`w-sk-${id}`, `${id} (not found in skills)`, true, (on) => {
        f.skills = on ? [...new Set([...f.skills, id])] : f.skills.filter((x) => x !== id);
      }))),
    field("w-extra-skills", "Additional skill ids", extra, "Reference skills by id that are not imported yet. Validation reports any that cannot be resolved."),
    h("h3", null, "Agent-local skills"),
    asList(S.base.private_skills).length ? h("ul", null, S.base.private_skills.map((id) => h("li", null, h("code", null, id))))
      : h("p", { class: "muted small" }, "Private skills can be included in an imported draft package."),
    navButtons(view, { onNext: () => go(view, 3) }));
}

// ---------------------------------------------------------------- step 3
function step3(body, view) {
  const f = S.form;
  const reg = S.data.mcp;
  const rows = [];
  for (const s of reg) {
    rows.push({ tool: `${s.name}.*`, label: `${s.name}.* (all tools of ${s.name})`, meta: `${s.transport}, ${s.exposure || "—"}, ${s.data_locality || "unknown"} data` });
    for (const [t, m] of Object.entries(s.tools || {})) rows.push({ tool: `${s.name}.${t}`, label: `${s.name}.${t}`, meta: `effect ${m.effect || "?"}, registry default ${m.default_access || "deny"}` });
  }
  for (const t of Object.keys(f.grants)) if (!rows.some((r) => r.tool === t)) rows.push({ tool: t, label: `${t} (not in registry)`, meta: "validation will fail until the server is registered" });
  const grantSel = (r, i, grants, prefix) => {
    const id = `w-${prefix}-${i}`;
    return h("div", { class: "grant-row" },
      h("label", { for: id }, h("code", null, r.label), h("span", { class: "muted small block" }, r.meta)),
      h("select", { id, onchange: (e) => { if (e.target.value) grants[r.tool] = e.target.value; else delete grants[r.tool]; } },
        h("option", { value: "" }, "not granted (default deny)"), ACCESS.map((a) => h("option", { value: a, selected: grants[r.tool] === a }, a))));
  };
  const deterministic = S.data.tools.map((tool) => ({ tool: tool.id, label: tool.id,
    meta: `${tool.effect || "unknown effect"} · ${tool.enabled === false ? "disabled" : tool.description || ""}` }));
  for (const tool of Object.keys(f.toolGrants)) if (!deterministic.some((row) => row.tool === tool)) deterministic.push({ tool, label: tool, meta: "Not found in the tool registry" });
  const manualIn = h("input", { id: "w-grant-manual", type: "text", placeholder: "server.tool or server.*", autocomplete: "off" });
  const manualAccess = h("select", { id: "w-grant-manual-access" }, h("option", { value: "" }, "Select access…"), ACCESS.map((a) => h("option", { value: a }, a)));
  const destinations = h("input", { id: "w-destinations", type: "text", value: f.destinations, oninput: (event) => { f.destinations = event.target.value; } });
  body.append(...stepHead(3, "What the agent may touch. Everything not granted is denied."),
    radios("w-fs", "Filesystem", [["none", "None"], ["read_only", "Read only", "Read files in the authorized workspace."], ["workspace_write", "Workspace write", "Write inside the authorized workspace only."]], f.filesystem, (v) => { f.filesystem = v; }),
    radios("w-net", "Network", [["none", "None"], ["local_only", "Local only"], ["declared", "Declared destinations", "Only external destinations listed in the profile."]], f.network, (v) => { f.network = v; }),
    field("w-destinations", "External destinations", destinations, "Comma-separated destinations used by the declared network scope. Atlas still applies the project and runtime policy."),
    h("fieldset", null, h("legend", null, "MCP tool grants"),
      h("p", { class: "notice notice-warn" }, "Grants are requests: adding or widening any grant requires your owner approval in the review step. 'ask' is denied for non-interactive calls."),
      rows.length ? rows.map((row, i) => grantSel(row, i, f.grants, "mcp-grant")) : h("p", { class: "muted" }, "No MCP servers are registered. Register servers on the MCP Servers page first."),
      h("div", { class: "form-row" },
        field("w-grant-manual", "Add a grant by id", manualIn),
        field("w-grant-manual-access", "Access", manualAccess),
        h("div", { class: "field field-actions" }, h("button", { type: "button", class: "btn", onclick: () => {
          const t = manualIn.value.trim();
          if (!GRANT_RE.test(t) || !manualAccess.value) { showErr(view, { message: "Enter a tool id like server.tool or server.* and select access.", code: "client_validation" }, "Invalid grant"); return; }
          f.grants[t] = manualAccess.value; go(view, 3);
        } }, "Add grant")))),
    h("fieldset", null, h("legend", null, "Deterministic tool grants"),
      deterministic.length ? deterministic.map((row, i) => grantSel(row, i, f.toolGrants, "tool-grant"))
        : h("p", { class: "muted" }, "No deterministic tools are registered.")),
    navButtons(view, { onNext: () => go(view, 4) }));
}

// ---------------------------------------------------------------- step 4
function step4(body, view) {
  const f = S.form;
  const pol = S.data.policy;
  const models = S.data.models;
  const providers = [...new Set(models.map((m) => m.provider))];
  const modelSel = h("select", { id: "w-model", onchange: (e) => { f.model = e.target.value; } });
  const fillModels = () => {
    const opts = f.provider === "inherit" ? [] : models.filter((m) => m.provider === f.provider && m.model !== "inherit");
    clear(modelSel).append(h("option", { value: "inherit", selected: f.model === "inherit" }, "inherit (provider's configured model)"),
      opts.map((m) => h("option", { value: m.model, selected: m.model === f.model }, `${m.model} — ${m.status}${(m.capabilities || []).length ? ", " + m.capabilities.join("/") : ""}`)));
    if (f.model !== "inherit" && !opts.some((m) => m.model === f.model)) {
      modelSel.append(h("option", { value: f.model, selected: true }, `${f.model} (saved model; verify compatibility)`));
    }
  };
  const provSel = h("select", { id: "w-provider", onchange: (e) => { f.provider = e.target.value; fillModels(); } },
    h("option", { value: "inherit", selected: f.provider === "inherit" }, "inherit (calling harness) — default"),
    providers.map((p) => { const m = models.find((x) => x.provider === p); return h("option", { value: p, selected: p === f.provider }, `${p} — ${m.locality}, ${m.account_mode}${m.delegation_authorized ? "" : ", delegation not authorized"}`); }));
  if (f.provider !== "inherit" && !providers.includes(f.provider)) provSel.append(h("option", { value: f.provider, selected: true }, `${f.provider} (unknown provider)`));
  fillModels();
  const num = (id, key, min, schemaMax, ceiling) => h("input", { id, type: "number", min: String(min), max: String(Math.min(schemaMax, ceiling ?? schemaMax)), step: "1", value: f[key], inputmode: "numeric", oninput: (e) => { f[key] = e.target.value; } });
  body.append(...stepHead(4, "How the agent runs when delegated. It never picks a model on its own."),
    h("p", { class: "notice notice-info" }, h("strong", null, "No global default model; no silent fallback. "), "With inherit, a run uses the calling harness's provider and its configured model. An explicit choice that is unavailable fails with an error instead of falling back."),
    h("div", { class: "grid-2" }, field("w-provider", "Provider", provSel), field("w-model", "Model", modelSel, "Choose a provider to see its listed models. Existing profile choices are preserved.")),
    h("fieldset", null, h("legend", null, "Overrides and isolation"),
      checkbox("w-allow-prov", "Allow provider override at invocation", f.allowProv, (v) => { f.allowProv = v; }),
      checkbox("w-allow-model", "Allow model override at invocation", f.allowModel, (v) => { f.allowModel = v; }),
      checkbox("w-sandbox", "Sandbox required", f.sandbox, (v) => { f.sandbox = v; }, "Runs are refused on providers without verified isolation.")),
    h("div", { class: "grid-3" },
      field("w-timeout", "Timeout (seconds)", num("w-timeout", "timeout", 5, 3600, pol.max_timeout_seconds), `5–3600; policy ceiling ${pol.max_timeout_seconds ?? "—"} s`),
      field("w-depth", "Max delegation depth", num("w-depth", "depth", 0, 3, pol.max_delegation_depth), `0–3; policy ceiling ${pol.max_delegation_depth ?? "—"}`),
      field("w-conc", "Max concurrency", num("w-conc", "concurrency", 1, 8, pol.max_concurrency), `1–8; policy ceiling ${pol.max_concurrency ?? "—"}`)),
    h("fieldset", null, h("legend", null, "Capability requirements (checked against the resolved model at invocation)"),
      h("div", { class: "grid-3" }, REQUIREMENTS.map((r) => checkbox(`w-req-${r}`, r.replace(/_/g, " "), f.requirements.includes(r), (on) => {
        f.requirements = on ? [...new Set([...f.requirements, r])] : f.requirements.filter((x) => x !== r);
      })))),
    navButtons(view, { onNext: () => go(view, 5), nextLabel: "Next: validate" }));
}

// ---------------------------------------------------------------- step 5
const STEP_FOR = (id) => id.startsWith("permissions") ? 3 : id.startsWith("execution") ? 4
  : (id.startsWith("skills") || id.startsWith("instructions") || id === "secrets") ? 2 : 1;

function step5(body, view) {
  const out = h("div", { class: "validation-out" });
  const run = () => whileSaving(view, async (state) => {
    clear(out).append(h("p", { class: "muted", role: "status" }, "Saving draft and validating…"));
    if (!(await save(view))) { clear(out); return; }
    try {
      state.validation = await post(`/api/agents/drafts/${encodeURIComponent(state.form.slug)}/validate`, {});
    } catch (e) { clear(out).append(errorBox(e, "Validation request failed")); return; }
    if (S !== state || !view.isConnected) return;
    announce(state.validation.ok ? "Validation passed" : `Validation failed with ${state.validation.errors} error(s)`);
    draw(view);
    const hd = view.querySelector(".validation-out [role]");
    if (hd) { hd.setAttribute("tabindex", "-1"); hd.focus(); }
  });
  body.append(...stepHead(5, "Deterministic checks: schema, paths, skill and grant references, policy ceilings, secrets and injection phrases. Nothing is executed."),
    h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-primary", onclick: run }, S.validation ? "Save and re-validate" : "Save and validate")),
    out);
  if (S.validation) {
    const v = S.validation;
    out.append(checksView(v));
    const fails = (v.checks || []).filter((c) => c.status === "fail");
    if (fails.length) {
      const steps = [...new Set(fails.map((c) => STEP_FOR(c.id)))].sort();
      out.append(h("div", { class: "actions" }, h("span", null, "Fix in: "), steps.map((n) => h("button", { type: "button", class: "btn btn-small", onclick: () => go(view, n) }, `Step ${n}: ${STEPS[n - 1]}`))),
        h("p", { class: "muted small" }, "The draft is preserved; activation is blocked until validation passes."));
    }
  }
  body.append(navButtons(view, { onNext: () => go(view, 6), nextLabel: "Next: review", nextDisabled: !(S.validation && S.validation.ok) }));
}

// ---------------------------------------------------------------- step 6
function step6(body, view) {
  const state = S;
  const f = state.form;
  const host = h("div");
  const stageBtn = h("button", { type: "button", class: "btn btn-primary" }, "Stage for review");
  const activation = checkbox("w-activate", "Activate on apply", f.activate, (v) => { f.activate = v; }, "Otherwise Atlas saves the agent as validated. You can enable it later.");
  const activationInput = activation.querySelector("input");
  const reset = () => {
    state.staged = null;
    stageBtn.disabled = false;
    activationInput.disabled = false;
  };
  const reviewStaged = async () => {
    stageBtn.disabled = true;
    activationInput.disabled = true;
    const plan = await renderReview(host, state.staged, {
      applyLabel: state.mode === "edit" ? "Apply update" : "Apply & create",
      onApplied: async () => {
        try { state.done = await get(`/api/agents/${encodeURIComponent(f.slug)}`); } catch { state.done = { slug: f.slug, status: f.activate ? "active" : "validated" }; }
        if (S !== state || !view.isConnected) return;
        draw(view);
        view.querySelector("#done-h")?.focus();
      },
      onDiscarded: reset,
    });
    if (plan?.status !== "pending") reset();
  };
  stageBtn.addEventListener("click", async () => {
    stageBtn.disabled = true;
    activationInput.disabled = true;
    clear(host).append(h("p", { class: "muted", role: "status" }, "Staging…"));
    try {
      state.staged = await post(`/api/agents/${encodeURIComponent(f.slug)}/stage`, { activate: f.activate });
      if (S !== state || !view.isConnected) return;
      announce("Plan staged. Review the changes, tick the confirmation and apply.");
      await reviewStaged();
    } catch (e) {
      clear(host).append(errorBox(e, "Could not stage"));
      reset();
    }
  });
  body.append(...stepHead(6, "Stage the change, review the exact diff, then apply. The draft is copied into agents/ atomically with a version snapshot."),
    activation,
    h("div", { class: "actions" }, stageBtn), host,
    navButtons(view, {}));
  if (state.staged) reviewStaged();
}

// ---------------------------------------------------------------- success
function success() {
  const a = S.done;
  const p = a.profile || {};
  return h("section", { class: "card success", "aria-labelledby": "done-h" },
    h("h2", { id: "done-h", tabindex: "-1" }, icon("check"), ` Agent ${a.slug} ${S.mode === "edit" ? "updated" : "created"}`),
    h("dl", { class: "kv" },
      h("dt", null, "Slug"), h("dd", null, h("code", null, a.slug)),
      h("dt", null, "Folder"), h("dd", null, h("code", { class: "wrap" }, a.path || `agents/${a.slug}`)),
      h("dt", null, "Status"), h("dd", null, pill(a.status)),
      h("dt", null, "Version"), h("dd", null, a.version ? `v${a.version}` : "—"),
      h("dt", null, "Skills"), h("dd", null, (p.skills || []).join(", ") || "none"),
      h("dt", null, "Scope"), h("dd", null, (p.scope || {}).availability || "global"),
      h("dt", null, "Validation"), h("dd", null, S.validation && S.validation.ok ? "passed" : "—")),
      h("p", { class: "notice notice-info" }, "Atlas makes active agents available through the harness integration when installed. Check ", h("a", { href: "#/harnesses" }, "Harnesses"), " for setup and reload requirements."),
    usage(a.slug),
    h("div", { class: "actions" }, h("a", { class: "btn btn-primary", href: agentHref(a.slug) }, "Open agent details"),
      h("a", { class: "btn", href: "#/agents" }, "Back to agents")));
}
