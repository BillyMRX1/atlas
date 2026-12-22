import { h, get, table, emptyState, pill, kv } from "../lib.js";
import { openDialog } from "../review.js";

export async function render(view) {
  const tools = await get("/api/tools");
  view.append(h("div", { class: "page-head" }, h("div", null, h("h1", null, "Tools"),
    h("p", { class: "lede" }, "Deterministic tools from tools/registry.yaml: executed with argv arrays (no shell), scoped to the authorized workspace."))));
  if (!tools.length) {
    view.append(h("section", { class: "card" }, emptyState("No tools registered",
      [ "Deterministic tools are declared by the owner in ", h("code", null, "tools/registry.yaml"),
        " (scripts in tools/scripts). Agents can be granted registered tools; until then there is nothing to grant." ])));
    return;
  }
  view.append(h("section", { class: "card" }, table([
    { label: "Tool", render: (t) => h("code", null, t.id) },
    { label: "Description", render: (t) => t.description || "—" },
    { label: "State", render: (t) => pill(t.enabled === false ? "disabled" : "enabled") },
    { label: "Effect", render: (t) => t.effect || "—" },
    { label: "Allowed paths", render: (t) => (t.allowed_paths || []).join(", ") || "—" },
    { label: "Version", render: (t) => t.version || "—" },
    { label: "Details", render: (t) => h("button", { type: "button", class: "btn btn-small", onclick: () => detail(t), "aria-label": `Details for ${t.id}` }, "Details") },
  ], tools, { caption: "Tools" })));
}

function detail(tool) {
  openDialog(`Tool ${tool.id}`, (body) => {
    body.append(h("p", null, tool.description || ""), kv([
      ["Entry", h("code", null, tool.entry || "—")], ["Registry", h("code", null, "tools/registry.yaml")],
      ["Network scope", tool.network || "—"], ["Timeout", tool.timeout_seconds ? `${tool.timeout_seconds} s` : "—"],
      ["Interpreter", tool.interpreter || "—"],
    ]), h("h3", null, "Argument schema"), tool.args_schema
      ? h("pre", { class: "code", tabindex: "0", "aria-label": "Argument schema" }, JSON.stringify(tool.args_schema, null, 2))
      : h("p", { class: "muted" }, "No argument schema declared."));
  });
}
