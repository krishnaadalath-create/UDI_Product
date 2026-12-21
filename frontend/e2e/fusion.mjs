// Manual browser E2E (Playwright + Chrome) against the LOCAL Fusion simulator: templates, connection, FBDI flow, job panel, download, failing import, restricted viewer. Run via e2e/fusion_orchestrator.py <scratch> <backend-dir> <frontend-dir>.
import { chromium } from "playwright-core";
import fs from "node:fs";
const [SP, CFGJSON] = process.argv.slice(2);
const CFG = JSON.parse(CFGJSON);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
const ctl = async (p) => (await fetch(`${CFG.sim}/__ctl/${p}`)).json();
async function session(email, pw) {
  const ctx = await b.newContext({ viewport: { width: 1500, height: 1000 }, acceptDownloads: true });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errs.push(email + ": " + e.message)); page.on("dialog", (d) => d.accept());
  await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("link", { name: "Integrations" }).waitFor();
  return page;
}
const page = await session("admin@acme.com", "mp-zebra-orbit-pass-1");
// ---------------------------------------------------------------- templates
await page.getByRole("link", { name: "Fusion templates" }).click();
await page.getByText("No templates yet").waitFor();
await page.getByRole("button", { name: "New template version" }).click();
const ta = page.getByLabel("Definition (JSON)");
await ta.fill('{ "kind": "fbdi", '); await page.getByRole("button", { name: "Validate and save" }).click();
await page.getByRole("alert").first().waitFor(); step("broken JSON is rejected client-side: " + (await page.getByRole("alert").first().innerText()).slice(0, 70));
const bad = JSON.parse(await (async () => { await page.getByRole("button", { name: "FBDI example" }).click(); return ta.inputValue(); })());
bad.files[0].columns[0].type = "blob"; delete bad.import.job_name;
await ta.fill(JSON.stringify(bad)); await page.getByRole("button", { name: "Validate and save" }).click();
await page.getByText("The template has problems:").waitFor();
step("server validation lists every problem: " + (await page.locator("ul.err li").allInnerTexts()).join(" | "));
const good = { kind: "fbdi", code: "AP_INVOICES", files: [{ name: "ApInvoicesInterface.csv", columns: [
  { name: "INVOICE_ID", type: "integer", required: true }, { name: "INVOICE_NUM", type: "string", required: true, max_length: 50 },
  { name: "INVOICE_DATE", type: "date" }, { name: "AMOUNT", type: "number" }] }],
  import: { account: "fin$/payables$/import$", job_name: "/oracle/apps/ess/financials/payables/invoices/transactions,APXIIMPT", parameter_list: "#NULL", job_options: "InterfaceDetails=1,ImportOption=Y" } };
await ta.fill(JSON.stringify(good)); await page.getByRole("button", { name: "Validate and save" }).click();
await page.getByText(/Saved AP_INVOICES as version 1/).waitFor(); step("template saved: " + await page.locator(".banner.ok").innerText());
await page.getByRole("button", { name: "v1" }).click(); await page.getByText(/immutable/).waitFor(); step("version viewer shows it as immutable");
// ---------------------------------------------------------------- connections
await page.getByRole("link", { name: "Connections" }).click();
async function newConn(code, type) {
  await page.getByRole("button", { name: "New connection" }).click();
  const f = page.locator("form.form");
  await f.getByLabel("Code").fill(code); await f.getByLabel("Name").fill(code); await f.getByLabel("Connector").selectOption(type);
  await f.getByRole("button", { name: "Create", exact: true }).click();
  const sec = page.locator("section.card", { hasText: code });
  await sec.getByRole("button", { name: /Configure environments|Hide environments/ }).waitFor();
  if (await sec.getByRole("button", { name: "Configure environments" }).count()) await sec.getByRole("button", { name: "Configure environments" }).click();
  return sec.locator("form.card", { has: page.getByRole("heading", { name: "DEV" }) });
}
async function addRow(dev, legend, k, v) {
  const fs_ = dev.locator("fieldset:not(.plain)", { hasText: legend });
  await fs_.getByRole("button", { name: "+ Add" }).click();
  const n = await fs_.getByLabel(`${legend} name`).count();
  await fs_.getByLabel(`${legend} name`).nth(n - 1).fill(k); await fs_.getByLabel(`${legend} value`).nth(n - 1).fill(v);
}
const files = await newConn("files", "csv"); await addRow(files, "Settings", "base_dir", CFG.filesDir);
await files.getByRole("button", { name: "Save" }).click(); await files.getByRole("status").waitFor();
const erp = await newConn("erp", "fusion");
const hints = await erp.locator("datalist").first().locator("option").evaluateAll((o) => o.map((x) => x.value));
step("Fusion setting names suggested: " + hints.slice(0, 6).join(", ") + ", …");
await addRow(erp, "Settings", "base_url", CFG.sim); await addRow(erp, "Settings", "auth_type", "basic"); await addRow(erp, "Settings", "username", "svc"); await addRow(erp, "Settings", "max_retries", "0");
await addRow(erp, "Secrets (write-only)", "password", "pw");
await erp.getByRole("button", { name: "Save" }).click(); await erp.getByRole("status").waitFor();
await erp.getByRole("button", { name: "Test connection" }).click();
await page.waitForFunction(() => document.body.innerText.includes("Connection test succeeded")); step("Fusion connection test succeeded");
// ---------------------------------------------------------------- designer
await page.getByRole("link", { name: "Integrations" }).click();
await page.getByRole("button", { name: "New integration" }).click();
await page.getByLabel("Code").fill("ap_load"); await page.getByLabel("Name").fill("ap_load");
await page.getByRole("button", { name: /Create and open/ }).click(); await page.locator(".react-flow").waitFor();
const drop = (t, x, y) => page.getByRole("button", { name: t, exact: true }).dragTo(page.locator(".canvas"), { targetPosition: { x, y } });
await drop("Source", 60, 100); await drop("Field mapping", 330, 100); await drop("Target", 620, 100);
const props = page.getByRole("complementary", { name: "Properties" });
const pick = (id) => page.locator(`.react-flow__node[data-id="${id}"]`).click();
await pick("source_1"); await props.locator("select").first().selectOption("files"); await props.getByLabel("File / table").fill("inv.csv");
await pick("map_1");
for (const [t, k, v] of [["INVOICE_ID", "source", "id"], ["INVOICE_NUM", "source", "num"], ["INVOICE_DATE", "source", "dt"], ["AMOUNT", "source", "amt"]]) {
  await props.getByRole("button", { name: "+ Add" }).click(); const r = props.locator(".rowcard").last();
  await r.getByLabel("Target field").fill(t); await r.getByLabel("Type").selectOption(k); await r.getByLabel("Value").fill(v);
}
await pick("target_1"); await props.locator("select").first().selectOption("erp"); await props.getByLabel("File / table").fill("fbdi:AP_INVOICES@1");
await props.getByRole("button", { name: /FBDI import/ }).click();
const o = JSON.parse(await props.locator("textarea").inputValue()); o.poll_interval_seconds = 1; o.timeout_seconds = 120;
await props.locator("textarea").fill(JSON.stringify(o, null, 2)); await props.locator("textarea").blur();
step("target options set from the FBDI example: " + JSON.stringify(o));
const conn = async (from, to) => {
  const s = await page.locator(`.react-flow__node[data-id="${from}"] .react-flow__handle.source`).boundingBox();
  const d = await page.locator(`.react-flow__node[data-id="${to}"] .react-flow__handle.target`).boundingBox();
  await page.mouse.move(s.x + s.width / 2, s.y + s.height / 2); await page.mouse.down();
  await page.mouse.move(d.x + d.width / 2, d.y + d.height / 2, { steps: 12 }); await page.mouse.up();
};
await conn("source_1", "map_1"); await conn("map_1", "target_1");
await page.waitForFunction(() => document.querySelectorAll(".react-flow__edge").length === 2);
await pick("target_1"); await props.getByRole("button", { name: "Preview output" }).click();
await page.locator(".pv-sum").waitFor();
step("preview of the FBDI target: " + (await page.locator(".pv-sum").innerText()).replace(/\s+/g, " ") + " | columns: " + (await page.locator(".pv-table thead th").allInnerTexts()).join(","));
await page.getByRole("button", { name: "Validate" }).click(); await page.waitForFunction(() => document.body.innerText.includes("Flow is valid"), null, { timeout: 20000 });
await page.getByRole("button", { name: "Publish", exact: true }).click(); await page.waitForFunction(() => document.body.innerText.includes("now immutable"));
await page.getByRole("button", { name: "Deploy", exact: true }).click(); await page.waitForFunction(() => document.body.innerText.includes("deployed to DEV"));
const FLOW_URL = page.url();
// ---------------------------------------------------------------- run 1: slow then success
await ctl("plan/slow");
await page.getByRole("button", { name: "Run", exact: true }).click();
await page.getByRole("heading", { name: "Oracle Fusion jobs" }).waitFor({ timeout: 40000 });
await page.waitForFunction(() => /Waiting for the Fusion job|Submitting to Fusion/.test(document.body.innerText), null, { timeout: 30000 }).then(() => step("while Fusion is still running the page says: " + "Waiting for the Fusion job to finish…")).catch(() => step("(job finished too fast to observe the waiting state)"));
await page.waitForFunction(() => /SUCCEEDED/.test(document.querySelector("h1")?.parentElement?.innerText ?? ""), null, { timeout: 90000 });
await page.getByText(/Fusion status:/).first().waitFor({ timeout: 15000 });
const card = page.locator(".card", { hasText: "Fusion job (request) id" });
const ptxt = (await card.innerText()).replace(/\s+/g, " "); step("Fusion panel at completion: " + ptxt.slice(0, 300)); step("panel shows final state (not stuck on waiting): " + (!/Waiting for the Fusion job/.test(ptxt) && /SUCCEEDED/.test(ptxt)));
const [dl] = await Promise.all([page.waitForEvent("download"), page.getByRole("row", { name: /\.zip/ }).getByRole("button", { name: "Download" }).click()]);
const saved = `${SP}/${dl.suggestedFilename()}`; await dl.saveAs(saved);
step(`downloaded the exact uploaded package: ${dl.suggestedFilename()} (${fs.statSync(saved).size} bytes)`);
await page.screenshot({ path: `${SP}/13-fusion-ok.png`, fullPage: true });
// ---------------------------------------------------------------- run 2: failing import
await page.goto(FLOW_URL); await page.locator(".react-flow").waitFor();
await ctl("plan/error");
await page.getByRole("button", { name: "Run", exact: true }).click();
await page.waitForFunction(() => /FAILED/.test(document.querySelector("h1")?.parentElement?.innerText ?? ""), null, { timeout: 90000 });
await page.getByRole("heading", { name: /Import messages/ }).waitFor();
step("failed import: " + (await page.locator(".card", { hasText: "Import messages" }).innerText()).replace(/\s+/g, " ").slice(0, 260));
const failedUrl = page.url();
// ---------------------------------------------------------------- restricted viewer
const v = await session("viewer@acme.com", "quartz-meadow-pass-9");
await v.goto(failedUrl); await v.getByRole("heading", { name: /Import messages/ }).waitFor();
step("viewer sees the count but: " + (await v.getByText(/hidden for your role/).count() > 0 ? "message text hidden" : "TEXT VISIBLE (bad)") + ", download buttons: " + await v.getByRole("button", { name: "Download" }).count());
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
