const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.ATLAS_PLAYWRIGHT_MODULE || "playwright-core");
const fixture = process.argv[2];
const shots = process.argv[3];
const start = fs.readFileSync(path.join(fixture, "gui.log"), "utf8").match(/http:\/\/127\.0\.0\.1:\d+\/login\?token=[^\s]+/)[0];
const base = new URL(start).origin;
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.ATLAS_CHROMIUM_BINARY, chromiumSandbox: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    page.on("console", e => { if (e.type() === "error") errors.push(e.text()); });
    const slug = "browser-fixture-" + Date.now().toString().slice(-6);
    const b = (name) => page.getByRole("button", {name, exact: true});
    const wait = (label) => page.getByRole("heading", {name: label}).first().waitFor();
    const key = async (el, key = "Enter") => { await el.focus(); await el.press(key); };
    const shot = name => page.screenshot({path: path.join(shots, name + ".png")});
    assert.equal((await page.request.get(base + "/api/status")).status(), 401);
    await page.goto(start);
    await page.locator("#view h1").waitFor();
    await shot("overview");
    await key(page.getByRole("link", { name: "Agents", exact: true }).first());
    await wait("Agents");
    if (process.env.ATLAS_BROWSER_EXPECT_AGENT) {
      await page.getByText(process.env.ATLAS_BROWSER_EXPECT_AGENT, { exact: true }).waitFor();
    } else {
      await page.locator(".empty-title").first().waitFor();
    }
    await page.goto(base + "/#/agents/new");
    await page.locator("#w-name").waitFor();
    await key(b("Next"));
    await page.getByRole("alert").filter({hasText: "Fix these first"}).waitFor();
    assert.equal(await page.locator("#w-name").inputValue(), "");
    await page.locator("#w-name").pressSequentially("Browser fixture");
    await page.locator("#w-slug").fill(slug);
    await page.locator("#w-desc").pressSequentially("Reviews synthetic examples.");
    await key(b("Next"));
    await page.locator("#w-instr").waitFor();
    await shot("wizard");
    await page.locator("#w-instr").fill("# Browser fixture\nReview synthetic examples only.\n");
    await key(page.locator("#w-sk-atlas"), "Space");
    await key(b("Next"));
    await page.locator("#step-h").filter({hasText: /permission/i}).waitFor();
    await key(b("Next"));
    await key(b("Next: validate"));
    await key(b("Save and validate"));
    await b("Next: review").and(page.locator("button:enabled")).waitFor();
    await key(b("Next: review"));
    await key(b("Stage for review"));
    const confirm = page.locator("input[id^=confirm-]").first();
    await confirm.waitFor();
    assert.equal(await b("Apply & create").isEnabled(), false);
    await shot("review");
    await key(confirm, "Space");
    await key(b("Apply & create"));
    await page.getByText(slug, {exact:true}).first().waitFor();
    const get = async () => (await page.request.get(base + "/api/agents/" + slug)).json();
    const created = await get();
    assert.equal(created.status, "active");
    assert.deepEqual(created.profile.skills, ["atlas"]);
    await page.goto(base + "/#/agents/detail/" + slug);
    await b("Edit").waitFor();
    await shot("agent");
    for (const [button, status] of [["Disable…","disabled"],["Archive…","archived"],["Enable…","active"]]) {
      await key(b(button));
      const dialog = page.getByRole("dialog");
      const box = dialog.locator("input[id^=confirm-]");
      await box.waitFor();
      await key(box, "Space");
      await key(dialog.getByRole("button", {name:"Apply", exact:true}));
      for (let tries = 0; (await get()).status !== status; tries++) {
        assert.ok(tries < 40, "expected state " + status);
        await new Promise(r => setTimeout(r, 100));
      }
      await dialog.locator(".review-result .notice-ok").waitFor();
      await key(dialog.getByRole("button", {name:"Close dialog"}));
      await page.locator("#view[aria-busy=true]").waitFor({state:"hidden"});
    }
    await key(b("Edit"));
    await page.locator("#w-desc").waitFor();
    await page.locator("#w-desc").fill("Updated fixture description.");
    await key(b("Next"));
    await page.locator("#w-instr").waitFor();
    assert.match(await page.locator("#w-instr").inputValue(), /Review synthetic examples only/);
    await key(b("Next"));
    await page.locator("#step-h").filter({ hasText: /permission/i }).waitFor();
    await key(b("Next"));
    await key(b("Next: validate"));
    await key(b("Save and validate"));
    await key(b("Next: review").and(page.locator("button:enabled")));
    await key(b("Stage for review"));
    await key(page.locator("input[id^=confirm-]").first(), "Space");
    await key(b("Apply update"));
    await page.getByText(slug, { exact: true }).first().waitFor();
    assert.equal((await get()).description, "Updated fixture description.");

    await page.goto(base + "/#/agents/detail/" + slug + "/versions");
    await key(b("Restore v1 as draft…"));
    await key(b("Create draft"));
    await page.locator("#w-desc").waitFor();
    assert.equal(await page.locator("#w-desc").inputValue(), "Reviews synthetic examples.");
    await key(b("Next"));
    await page.locator("#w-instr").waitFor();
    await key(b("Next"));
    await page.locator("#step-h").filter({ hasText: /permission/i }).waitFor();
    await key(b("Next"));
    await key(b("Next: validate"));
    await key(b("Save and validate"));
    await key(b("Next: review").and(page.locator("button:enabled")));
    await key(b("Stage for review"));
    await key(page.locator("input[id^=confirm-]").first(), "Space");
    await key(b("Apply update"));
    await page.getByText(slug, { exact: true }).first().waitFor();
    assert.equal((await get()).description, "Reviews synthetic examples.");

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(base + "/#/agents");
    await wait("Agents");
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
    await key(b("Menu"));
    await key(page.getByRole("link", {name:"Overview", exact:true}));
    await wait("Your AI environment");
    await shot("narrow");
    assert.deepEqual(errors, []);
    console.log("Chromium " + browser.version() + ": keyboard-driven wizard, invalid input recovery, review/activation, edit, version restore, disable/archive/enable and narrow layout passed");
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e.message); process.exitCode = 1; });
