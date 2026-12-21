// Manual browser E2E (Playwright + Chrome): the XML connector. Run via e2e/xml_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s); const clean = (s) => s.replace(/\s+/g, " ");
const page = await (await b.newContext({ viewport: { width: 1600, height: 1200 } })).newPage();
page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept()); await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill(CFG.pw); await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("heading", { name: "Dashboard" }).waitFor();
const tok = await page.evaluate(() => sessionStorage.getItem(Object.keys(sessionStorage)[0]));
const call = async (m, p, body) => { const r = await fetch("http://127.0.0.1:8026/api/v1" + p, { method: m, headers: { "Content-Type": "application/json", Authorization: "Bearer " + tok }, body: body ? JSON.stringify(body) : undefined }); return [r.status, await r.json().catch(() => ({}))]; };

// 1. configure the XML connection in the UI
await page.getByRole("link", { name: "Connections" }).click();
const sec = page.locator("section.card", { hasText: "XML files" });
await sec.getByRole("button", { name: "Configure environments" }).click();
const dev = sec.locator("form.card", { has: page.getByRole("heading", { name: "DEV" }) });
step("XML is offered as a connector type: " + (await call("GET", "/connector-types"))[1].items.some((t) => t.connector_type === "xml"));
const opts = await dev.locator("datalist").first().locator("option").evaluateAll((o) => o.map((x) => x.value));
step("setting-name suggestions for an XML connection: " + opts.join(", "));
const fs_ = dev.locator("fieldset:not(.plain)", { hasText: "Settings" });
await fs_.getByRole("button", { name: "+ Add" }).click(); await fs_.getByLabel("Settings name").last().fill("base_dir"); await fs_.getByLabel("Settings value").last().fill(CFG.dir);
await dev.getByRole("button", { name: "Save" }).click(); await dev.getByRole("status").waitFor();
await dev.getByRole("button", { name: "Test connection" }).click();
await dev.getByRole("status").filter({ hasText: /succeeded|failed|error/i }).waitFor({ timeout: 20000 }).catch(() => {});
step("connection test: " + clean(await dev.getByRole("status").innerText()));
for (const code of ["csv2xml", "bomb"]) { await call("POST", `/flows/${code}/publish`); await call("POST", `/flows/${code}/versions/1/deployments`, { environment: "DEV" }); }

// 2. design xml -> csv: pick the record element from the option examples, discover the schema, preview, publish, run
await page.goto("http://localhost:5173/integrations/staff2csv");
await page.locator('.react-flow__node[data-id="s"]').click();
const props = page.getByRole("complementary", { name: "Properties" });
await props.getByRole("button", { name: /Choose the record element/ }).click();
step("options after choosing the example: " + clean(await props.getByLabel(/Connector options/).inputValue()));
await props.getByRole("button", { name: /Discover schema in DEV/ }).click();
await page.getByText("address.city").first().waitFor({ timeout: 20000 });
step("discovered columns: " + clean(await page.locator("aside table").first().innerText()));
await page.locator('.react-flow__node[data-id="m"]').click();
await page.getByRole("button", { name: /Preview this node/ }).click(); await page.locator(".pv-table").first().waitFor({ timeout: 30000 });
step("preview of the mapped records: " + clean(await page.locator(".pv-table").first().innerText()).slice(0, 220));
await page.getByRole("button", { name: "Save draft" }).click(); await page.getByText(/Draft v1 saved/).waitFor();
await page.getByRole("button", { name: "Publish" }).click(); await page.getByText(/Published v1/).waitFor();
await page.getByRole("button", { name: "Deploy", exact: true }).click(); await page.getByText("v1 deployed to DEV.").waitFor();
await page.getByRole("button", { name: "Run", exact: true }).click(); await page.waitForURL(/executions\//);
await page.getByText(/SUCCEEDED|FAILED/).first().waitFor({ timeout: 60000 });
step("xml -> csv run: " + clean(await page.locator("table").first().innerText()).slice(0, 110));

// 3. csv -> xml, run from the UI
await page.goto("http://localhost:5173/integrations/csv2xml");
await page.locator('.react-flow__node[data-id="t"]').click();
step("target option examples offered: " + (await props.getByRole("button").evaluateAll((bs) => bs.map((x) => x.textContent).filter((t) => /document|existing/.test(t)))).join(" | "));
await page.getByRole("button", { name: "Run", exact: true }).click(); await page.waitForURL(/executions\//);
await page.getByText(/SUCCEEDED|FAILED/).first().waitFor({ timeout: 60000 });
step("csv -> xml run: " + clean(await page.locator("table").first().innerText()).slice(0, 110));

// 4. a hostile XML file is refused, with the reason on screen
await page.goto("http://localhost:5173/integrations/bomb");
await page.getByRole("button", { name: "Run", exact: true }).click(); await page.waitForURL(/executions\//);
await page.getByText(/FAILED/).first().waitFor({ timeout: 60000 });
step("entity-bomb document: " + clean(await page.locator("table").first().innerText()).slice(0, 220));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
