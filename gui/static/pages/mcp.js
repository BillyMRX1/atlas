import { h, get, post, pill, yesNo, table, errorBox, emptyState, clear, kv } from "../lib.js";
import { openDialog, stageAndReview } from "../review.js";

const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,40}$/;
const TEMPLATE = {
  description: "What this server provides",
  enabled: true,
  transport: "stdio",
  command: "/absolute/path/to/server",
  args: [],
  env_refs: {},
  exposure: "gateway",
  data_locality: "local",
  provenance: "where this server came from",
  tools: { example_tool: { effect: "read", default_access: "deny", description: "what it does" } },
};

export async function render(view, _p, ctx) {
  const [servers, st] = await Promise.all([get("/api/mcp"), get("/api/status")]);
  const cm = (st.policy || {}).code_mode || {};
  view.append(h("div", { class: "page-head" },
    h("div", null, h("h1", null, "MCP Servers"),
      h("p", { class: "lede" }, "Central registry (mcp/registry.yaml). Secrets are stored as references (keychain:/file:/env:) and shown masked.")),
    h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-primary", onclick: () => editDialog(null, ctx) }, "Add server…"))));

  view.append(h("section", { class: "card", "aria-labelledby": "cm-h" },
    h("h2", { id: "cm-h" }, "Code Mode and tool search"),
    h("p", null, "Registry servers with exposure ", h("code", null, "gateway"), " are reachable only through the Atlas MCP gateway (", h("code", null, "bin/atlas-mcp"),
      "), where one policy layer checks every call. The gateway runs in one of three modes chosen when a harness launches it:"),
    h("ul", null,
      h("li", null, h("strong", null, "codemode"), " — search, get_schema and execute (batched calls in a sandbox, each inner call still policy-checked). Limits from policy: ",
        `${cm.max_tool_calls ?? "—"} calls, ${cm.timeout_seconds ?? "—"} s, ${cm.max_parallel ?? "—"} parallel, ${cm.max_output_bytes ?? "—"} output bytes.`),
      h("li", null, h("strong", null, "search"), " — BM25 tool search (search_tools / call_tool)."),
      h("li", null, h("strong", null, "direct"), " — every permitted tool listed individually.")),
    h("p", null, "Policy: Code Mode is ", cm.enabled ? pill("enabled", "enabled") : pill("disabled", "disabled"),
      cm.enabled ? "." : " — a gateway started in codemode falls back to search."),
    h("p", { class: "muted small" }, "This page cannot see which mode a running harness uses, and it does not test connectivity: the GUI never launches MCP servers. Denied tools (default deny) are hidden from listings and search.")));

  if (!servers.length) {
    view.append(h("section", { class: "card" }, emptyState("No MCP servers registered yet",
      "Add one to make its tools grantable to agents through the Atlas gateway. Nothing is installed or launched when you add it.",
      h("button", { type: "button", class: "btn btn-primary", onclick: () => editDialog(null, ctx) }, "Add server…"))));
    return;
  }
  view.append(h("section", { class: "card" }, table([
    { label: "Server", render: (s) => h("span", null, h("strong", null, s.name), s.description ? h("span", { class: "muted small block" }, s.description) : null) },
    { label: "Transport", key: "transport" },
    { label: "Exposure", render: (s) => s.exposure || "—" },
    { label: "Locality", render: (s) => s.data_locality || "unknown" },
    { label: "Enabled", render: (s) => yesNo(s.enabled !== false) },
    { label: "Connectivity", render: (s) => pill(s.enabled === false ? "disabled" : "unverified") },
    { label: "Env refs (masked)", render: (s) => Object.keys(s.env_refs || {}).length ? h("ul", { class: "plain small" }, Object.entries(s.env_refs).map(([k, v]) => h("li", null, h("code", null, `${k} → ${v}`)))) : h("span", { class: "muted" }, "none") },
    { label: "Tools", render: (s) => String(Object.keys(s.tools || {}).length) },
    { label: "Actions", render: (s) => h("div", { class: "actions" },
      h("button", { type: "button", class: "btn btn-small", onclick: () => detail(s), "aria-label": `Details for ${s.name}` }, "Details"),
      h("button", { type: "button", class: "btn btn-small", onclick: () => editDialog(s, ctx), "aria-label": `Edit ${s.name}` }, "Edit…"),
      h("button", { type: "button", class: "btn btn-small", "aria-label": `${s.enabled === false ? "Enable" : "Disable"} ${s.name}`,
        onclick: () => stageAndReview(`${s.enabled === false ? "Enable" : "Disable"} MCP server ${s.name}`,
          () => post(`/api/mcp/${encodeURIComponent(s.name)}/enabled`, { enabled: s.enabled === false }), { onApplied: ctx.refresh }) },
      s.enabled === false ? "Enable…" : "Disable…"),
      h("button", { type: "button", class: "btn btn-small btn-danger", "aria-label": `Remove ${s.name}`,
        onclick: () => stageAndReview(`Remove MCP server ${s.name}`, () => post(`/api/mcp/${encodeURIComponent(s.name)}/remove`, {}), { onApplied: ctx.refresh }) }, "Remove…")) },
  ], servers, { caption: "MCP servers" })));
}

function detail(s) {
  openDialog(`MCP server: ${s.name}`, (body) => {
    body.append(kv([
      ["Transport", s.transport], ["Command", s.command || "—"], ["URL", s.url || "—"], ["Exposure", s.exposure || "—"],
      ["Data locality", s.data_locality || "unknown"], ["Project binding", s.project || "—"], ["Provenance", s.provenance || "—"],
    ]));
    const tools = Object.entries(s.tools || {});
    const toolSearch = h("input", { id: "mcp-tool-search", type: "search" });
    const results = h("div");
    const refresh = () => {
      const term = toolSearch.value.trim().toLowerCase();
      const matches = tools.filter(([name, meta]) => `${s.name}.${name} ${meta.description || ""}`.toLowerCase().includes(term));
      results.replaceChildren(h("p", { class: "muted small", role: "status" }, `${matches.length} of ${tools.length} declared tools`), matches.length ? table([
      { label: "Tool", render: ([n]) => h("code", null, `${s.name}.${n}`) },
      { label: "Effect", render: ([, t]) => t.effect || "—" },
      { label: "Default access", render: ([, t]) => pill(t.default_access || "deny") },
      { label: "Description", render: ([, t]) => t.description || "—" },
      ], matches, { caption: "Declared MCP tools" }) : null);
    };
    toolSearch.addEventListener("input", refresh);
    refresh();
    body.append(h("h3", null, "Tool registry"),
      tools.length ? [h("div", { class: "field" }, h("label", { for: toolSearch.id }, "Search declared tools"), toolSearch), results]
        : h("p", { class: "muted" }, "No per-tool metadata declared. The default access is deny."),
      h("h3", null, "Registry entry (masked)"), h("pre", { class: "code", tabindex: "0" }, JSON.stringify(s, null, 2)));
  }, { wide: true });
}

function editDialog(existing, ctx) {
  openDialog(existing ? `Edit MCP server ${existing.name}` : "Add MCP server", (body, dlg) => {
    const nameIn = h("input", { id: "mcp-name", type: "text", required: true, value: existing ? existing.name : "", readOnly: Boolean(existing), "aria-describedby": "mcp-name-hint" });
    const spec = existing ? Object.fromEntries(Object.entries(existing).filter(([k]) => k !== "name" && k !== "env_refs")) : TEMPLATE;
    const ta = h("textarea", { id: "mcp-spec", rows: "18", class: "mono", spellcheck: "false", "aria-describedby": "mcp-spec-hint" });
    ta.value = JSON.stringify(spec, null, 2);
    const err = h("div");
    body.append(h("form", { onsubmit: (ev) => {
      ev.preventDefault();
      clear(err);
      const name = nameIn.value.trim();
      if (!NAME_RE.test(name)) { err.append(errorBox({ message: "Name must match ^[a-z0-9][a-z0-9_-]{0,40}$", code: "client_validation" })); return; }
      let parsed;
      try { parsed = JSON.parse(ta.value); } catch (e) { err.append(errorBox({ message: `Spec is not valid JSON: ${e.message}`, code: "bad_json" })); return; }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) { err.append(errorBox({ message: "Spec must be a JSON object", code: "bad_json" })); return; }
      if (JSON.stringify(parsed).includes("***") || JSON.stringify(parsed).includes("[REDACTED]")) {
        err.append(errorBox({ message: "Spec contains masked values (*** or [REDACTED]). Re-enter the real reference or remove the field; masked values would overwrite the stored ones.", code: "client_validation" }));
        return;
      }
      stageAndReview(`Review MCP server ${name}`, () => post(`/api/mcp/${encodeURIComponent(name)}/upsert`, { spec: parsed }), {
        onApplied: () => { dlg.close(); ctx.refresh(); },
      });
    } },
    h("div", { class: "field" }, h("label", { for: "mcp-name" }, "Server name"), nameIn,
      h("p", { id: "mcp-name-hint", class: "hint" }, "Lowercase letters, digits, '-' and '_'. Tools are granted as ", h("code", null, "<name>.<tool>"), " or ", h("code", null, "<name>.*"), ".")),
    h("div", { class: "field" }, h("label", { for: "mcp-spec" }, "Server definition (JSON, validated against schemas/mcp-registry.schema.json)"), ta,
      h("div", { id: "mcp-spec-hint", class: "hint" },
        h("p", null, h("code", null, "transport"), ": stdio | http (required) · ", h("code", null, "command"), "/", h("code", null, "args"), " for stdio · ", h("code", null, "url"), " for http"),
        h("p", null, h("code", null, "env_refs"), ": ENV_NAME → keychain:<service> | file:<path> | env:<NAME> (never a secret value)"),
        h("p", null, h("code", null, "exposure"), ": gateway (only via Atlas MCP, recommended) | native | none · ", h("code", null, "data_locality"), ": local | remote | unknown"),
        h("p", null, "Hosted servers need a ", h("code", null, "project"), " ID and a gateway launched with ", h("code", null, "--project"), "."),
        h("p", null, h("code", null, "tools.<tool>"), ": effect read|write|destructive|external, default_access allow|read_only|ask|deny"),
        existing ? h("p", { class: "hint" }, "Omit env_refs to keep the stored references. Supply an object to replace them, or {} to clear them.") : null)),
    err,
    h("div", { class: "actions" }, h("button", { type: "submit", class: "btn btn-primary" }, "Stage change"),
      h("button", { type: "button", class: "btn", onclick: () => dlg.close() }, "Cancel"))));
  }, { wide: true });
}
