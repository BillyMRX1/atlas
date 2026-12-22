// Atlas GUI shell: hash router, navigation, refresh indicator.
// No framework, no build step, DOM is built with lib.h().
import { h, clear, icon, getSession, errorBox, announce, get } from "./lib.js";
import { setAtlasRoot } from "./review.js";
import * as overview from "./pages/overview.js";
import * as harnesses from "./pages/harnesses.js";
import * as skills from "./pages/skills.js";
import * as mcp from "./pages/mcp.js";
import * as agents from "./pages/agents.js";
import * as wizard from "./pages/wizard.js";
import * as models from "./pages/models.js";
import * as tools from "./pages/tools.js";
import * as activity from "./pages/activity.js";
import * as schedules from "./pages/schedules.js";
import * as settings from "./pages/settings.js";

const NAV = [
  ["overview", "Overview", "overview"],
  ["harnesses", "Harnesses", "harness"],
  ["skills", "Skills", "skills"],
  ["mcp", "MCP Servers", "mcp"],
  ["agents", "Agents", "agents"],
  ["models", "Models", "models"],
  ["tools", "Tools", "tools"],
  ["activity", "Activity", "activity"],
  ["schedules", "Schedules", "file"],
  ["settings", "Settings", "settings"],
];

function parseRoute() {
  const raw = (location.hash || "#/overview").replace(/^#\/?/, "");
  const [path, query = ""] = raw.split("?");
  let parts;
  try { parts = path.split("/").filter(Boolean).map(decodeURIComponent); }
  catch { parts = ["invalid-route"]; }
  return { parts: parts.length ? parts : ["overview"], query: new URLSearchParams(query) };
}

function pick(route) {
  const [top, a, b] = route.parts;
  switch (top) {
    case "overview": return [overview, {}];
    case "harnesses": return [harnesses, {}];
    case "skills": return [skills, {}];
    case "mcp": return [mcp, {}];
    case "models": return [models, {}];
    case "tools": return [tools, {}];
    case "activity": return [activity, { agent: route.query.get("agent") }];
    case "schedules": return [schedules, {}];
    case "settings": return [settings, { section: route.query.get("section") }];
    case "agents":
      if (a === "detail" && b) return [agents, { slug: b, tab: route.parts[3] || "overview" }];
      if (a === "new") return [wizard, { mode: route.query.get("from") ? "duplicate" : "new", from: route.query.get("from") }];
      if (a === "draft" && b) return [wizard, { mode: "resume", slug: b }];
      if (a) return [agents, { slug: a, tab: b || "overview" }];
      return [agents, { status: route.query.get("status") || "" }];
    default: return [null, {}];
  }
}

let renderSeq = 0;

async function render({ focus = true } = {}) {
  const route = parseRoute();
  const seq = ++renderSeq;
  const top = route.parts[0];
  for (const a of document.querySelectorAll("#nav-list a")) {
    if (a.dataset.route === top) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  closeMenu();
  const view = document.getElementById("view");
  const [mod, params] = pick(route);
  const info = document.getElementById("refresh-info");
  document.getElementById("refresh-btn").disabled = true;
  view.setAttribute("aria-busy", "true");
  info.textContent = "Loading…";
  const fresh = h("div", { class: "view-inner" });
  try {
    if (!mod) {
      fresh.append(h("h1", { tabindex: "-1" }, "Not found"), h("p", null, "This page does not exist. ", h("a", { href: "#/overview" }, "Go to Overview")));
    } else {
      await mod.render(fresh, params, { refresh: () => render({ focus: false }), navigate, soft: !focus });
    }
  } catch (e) {
    clear(fresh).append(h("h1", { tabindex: "-1" }, "Could not load this page"), errorBox(e));
    if (e && e.code === "unauthenticated") {
      fresh.append(h("p", null, "Your session is not authenticated. Open the URL printed by ", h("code", null, "atlas gui"), " again."));
    }
  }
  if (seq !== renderSeq) return; // a newer navigation won
  clear(view).append(fresh);
  view.removeAttribute("aria-busy");
  document.getElementById("refresh-btn").disabled = false;
  const now = new Date();
  info.textContent = "";
  info.append(h("span", null, "Last refreshed ", h("time", { datetime: now.toISOString() }, now.toLocaleTimeString())),
    h("span", { class: "muted" }, " · Source: filesystem via Atlas backend"));
  const h1 = fresh.querySelector("h1");
  const section = params.section && fresh.querySelector(`[data-section="${CSS.escape(params.section)}"] h2`);
  const heading = section || h1;
  if (focus && heading) { heading.setAttribute("tabindex", "-1"); heading.focus(); }
  document.title = (h1 ? h1.textContent + " · " : "") + "Atlas";
}

export function navigate(hash) {
  if (location.hash === hash) render();
  else location.hash = hash;
}

function closeMenu() {
  const btn = document.getElementById("menu-toggle");
  if (btn) btn.setAttribute("aria-expanded", "false");
  document.body.classList.remove("menu-open");
}

function buildShell() {
  document.querySelector(".skip-link").addEventListener("click", (event) => {
    event.preventDefault();
    document.getElementById("main").focus();
  });
  const list = document.getElementById("nav-list");
  for (const [route, label, ic] of NAV) {
    list.append(h("li", null, h("a", { href: `#/${route}`, dataset: { route } }, icon(ic), h("span", null, label))));
  }
  document.getElementById("menu-icon").append(icon("menu"));
  document.getElementById("foot-icon").append(icon("lock"));
  const toggle = document.getElementById("menu-toggle");
  toggle.addEventListener("click", () => {
    const open = toggle.getAttribute("aria-expanded") !== "true";
    toggle.setAttribute("aria-expanded", String(open));
    document.body.classList.toggle("menu-open", open);
    if (open) { const first = document.querySelector("#nav-list a"); if (first) first.focus(); }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && document.body.classList.contains("menu-open")) { closeMenu(); toggle.focus(); }
  });
  document.getElementById("refresh-btn").addEventListener("click", async () => {
    await render({ focus: false });
    announce("Page refreshed from the Atlas backend");
  });
}

async function main() {
  buildShell();
  try {
    await getSession();
    const st = await get("/api/status");
    setAtlasRoot(st.atlas_root);
  } catch (e) {
    clear(document.getElementById("view")).append(h("h1", null, "Atlas GUI"), errorBox(e, "Session"));
    return;
  }
  window.addEventListener("hashchange", () => render());
  render({ focus: false });
}

main();
