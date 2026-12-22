// Manual browser E2E (Playwright + Chrome): database connections, SQL-query source, lookup + exists-check against database tables, upsert target.
// Run via e2e/database_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const page = await (await b.newContext({ viewport: { width: 1600, height: 1200 } })).newPage();
const errs = []; page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept());
const fails = []; const step = (s) => console.log("•", s); const clean = (s) => s.replace(/\s+/g, " ").trim();
const check = (label, ok) => { console.log(ok ? "  ✓" : "  ✗ FAILED:", label); if (!ok) fails.push(label); };
await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill(CFG.pw); await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("heading", { name: "Dashboard" }).waitFor();

// ---------------- connections: host/port (SQLite file), JDBC URL, ODBC connection string
await page.getByRole("link", { name: "Connections" }).click();
async function newDb(code) {
  await page.getByRole("button", { name: "New connection" }).click();
  const f = page.locator("form.form");
  await f.getByLabel("Code").fill(code); await f.getByLabel("Name").fill(code); await f.getByLabel("Connector").selectOption("database");
  await f.getByRole("button", { name: "Create", exact: true }).click();
  const sec = page.locator("section.card", { hasText: code });
  await sec.getByRole("button", { name: /Configure environments|Hide environments/ }).waitFor();
  if (await sec.getByRole("button", { name: "Configure environments" }).count()) await sec.getByRole("button", { name: "Configure environments" }).click();
  return sec.locator("form.card", { has: page.getByRole("heading", { name: "DEV" }) });
}
async function saveAndTest(form, label) {
  await form.getByRole("button", { name: "Save" }).click(); await form.getByRole("status").waitFor();
  const saved = clean(await form.getByRole("status").innerText());
  await form.getByRole("button", { name: "Test connection" }).click();
  const status = form.getByRole("status");
  for (let i = 0; i < 60 && clean(await status.innerText()) === saved; i++) await page.waitForTimeout(250);  // until the test's own message replaces "Saved…"
  const msg = clean(await status.innerText());
  check(`${label}: saved and tested (${msg})`, saved.startsWith("Saved") && msg.includes("succeeded"));
}
const erp = await newDb("erp");
const modes = await erp.getByLabel("Connect using").locator("option").allInnerTexts();
step("connection methods offered: " + modes.join(" | "));
await erp.getByLabel("Database type").selectOption("sqlite"); await erp.getByLabel("Database file").fill(CFG.erp);
await saveAndTest(erp, "erp (host/port form, SQLite file)");

const dw = await newDb("dw");
await dw.getByLabel("Connect using").selectOption("jdbc");
await dw.getByLabel("JDBC URL").fill("jdbc:postgresql://db.example.com/dw?user=etl&password=hunter2");  // a password inside the URL is refused
await dw.getByRole("button", { name: "Save" }).click(); await dw.getByRole("status").waitFor();
const refused = clean(await dw.getByRole("status").innerText());
check("a JDBC URL with an embedded password is refused at save time, without echoing it: " + refused.slice(0, 110), /password/i.test(refused) && !refused.includes("hunter2"));
await dw.getByLabel("JDBC URL").fill(`jdbc:sqlite:${CFG.dw}`);
await saveAndTest(dw, "dw (JDBC URL)");

const legacy = await newDb("legacy");
await legacy.getByLabel("Connect using").selectOption("odbc");
await legacy.getByLabel("…or a connection string").fill(`DRIVER={Microsoft Access Driver (*.mdb, *.accdb)};DBQ=${CFG.acc};`);
await saveAndTest(legacy, "legacy (ODBC connection string, Microsoft Access driver)");

// ---------------- the integration: every database setting made here
await page.goto("http://localhost:5173/integrations/ordersdb");
await page.locator(".react-flow__node").first().waitFor();
const props = page.getByRole("complementary", { name: "Properties" });
const node = async (id) => { await page.locator(`.react-flow__node[data-id="${id}"]`).click(); await props.getByLabel("Node id").waitFor(); };

await node("src");
await props.getByLabel(/^Connection/).selectOption("erp");
await props.getByLabel("Read from").selectOption("table");
await props.getByRole("combobox", { name: "Table", exact: true }).click();  // the searchable drop-down opens on click
const tables = await props.getByRole("option").evaluateAll((o) => o.map((x) => x.dataset.value));
await props.getByRole("combobox", { name: "Table", exact: true }).fill("cust");
const narrowed = await props.getByRole("option").evaluateAll((o) => o.map((x) => x.dataset.value));
check("typing in the drop-down narrows it to matching tables", narrowed.length >= 1 && narrowed.every((t) => t.toLowerCase().includes("cust")));
await props.getByRole("combobox", { name: "Table", exact: true }).press("Enter");
check("Enter picks the highlighted table", (await props.getByRole("combobox", { name: "Table", exact: true }).inputValue()) === narrowed[0]);
step("table picker offers: " + tables.join(", "));
check("the picker lists the database's tables (and not UDI's ledger)", tables.includes("orders") && tables.includes("customers") && !tables.some((t) => t.includes("udi_write_ledger")));
await props.getByLabel("Read from").selectOption("query");
await props.getByLabel("Name for this query").fill("orders_to_load");
await props.getByLabel("SQL (one read-only SELECT)").fill("DELETE FROM orders");
await props.getByRole("button", { name: /^Test in DEV/ }).click();
await props.getByRole("alert").waitFor();
check("a non-SELECT query is refused before it runs: " + clean(await props.getByRole("alert").innerText()).slice(0, 90), /SELECT/.test(await props.getByRole("alert").innerText()));
await props.getByLabel("SQL (one read-only SELECT)").fill("SELECT order_id, cust_code, dept_id, amount\nFROM orders\nWHERE amount >= :min_amount");
await props.getByRole("button", { name: "+ Parameter" }).click();
await props.getByLabel("Parameter name").fill("min_amount"); await props.getByLabel("Parameter value").fill("1");
await props.getByLabel("Order by").fill("order_id");
await props.getByRole("button", { name: /^Test in DEV/ }).click();
const sample = props.getByRole("table", { name: "Query result sample" }); await sample.waitFor();
const sampleText = clean(await sample.locator("tbody").innerText());
step("query sample: " + sampleText);
check("Test shows the query's rows (order 5 is filtered out by :min_amount)", (await sample.locator("tbody tr").count()) === 4 && !sampleText.includes("C005"));

await node("v");
await props.getByRole("button", { name: "+ Add rule" }).click();
const rule = props.getByLabel("Rule 1");
await rule.getByLabel("Field(s)").fill("cust_code");
await rule.getByLabel("Rule kind").selectOption("exists");
await rule.getByLabel("Reference connection").selectOption("erp");
await rule.getByLabel("Table or view").fill("customers");
await rule.getByLabel("Matched against reference column(s)").fill("code");
await rule.getByLabel("Error code (optional)").fill("UNKNOWN_CUSTOMER");

await node("l");
await props.getByLabel("Reference data comes from").selectOption("connection");
await props.getByLabel("Record field(s) to match").fill("dept_id");
await props.getByLabel("Reference connection").selectOption("erp");
await props.getByLabel("Table or view").fill("departments");
await props.getByLabel("Reference key column(s)").fill("dept_id");
await props.getByRole("group", { name: "Lookup" }).locator("fieldset", { hasText: "Fields to bring in" }).getByRole("button", { name: "+ Add" }).click();
await props.getByLabel("Reference field").fill("name"); await props.getByLabel("Output name").fill("dept_name");
await props.getByLabel("When no reference row matches").selectOption("reject");

await node("t");
await props.getByLabel(/^Connection/).selectOption("dw");
await props.getByLabel("Table", { exact: true }).fill("fact_orders");
await props.getByLabel("Write method").selectOption("upsert");
await props.getByLabel("Key columns").fill("order_id");
await props.getByLabel("Record key fields").fill("order_id"); await props.getByLabel("Record key fields").blur();

await page.getByRole("button", { name: "Save draft" }).click(); await page.waitForTimeout(800);
await page.getByRole("button", { name: "Validate" }).click();
await page.getByText(/Flow is valid\.|problem\(s\) found\./).first().waitFor();
const banner = clean(await page.getByText(/Flow is valid\.|problem\(s\) found\./).first().innerText());
step("validation: " + banner);
check("the integration validates", banner.includes("Flow is valid."));
// preview of the lookup step uses the live database references
await node("l");
const pvBtn = page.getByRole("button", { name: "Preview this node" });
if (await pvBtn.count()) {
  await pvBtn.click();
  await page.locator(".pv .pv-table table").first().waitFor({ timeout: 20000 });
  const pv = clean(await page.locator(".pv").first().innerText());
  step("preview of the lookup: " + pv.slice(0, 220));
  check("preview shows department names fetched from the database", pv.includes("Sales") && pv.includes("Ops"));
}
await page.getByRole("button", { name: "Publish" }).click(); await page.waitForTimeout(1500);
await page.getByRole("button", { name: "Deploy" }).click(); await page.waitForTimeout(1500);
await page.getByRole("button", { name: "Run" }).click(); await page.waitForTimeout(4000);
await page.getByRole("link", { name: "Executions", exact: true }).click();
await page.getByRole("table").first().waitFor();
const ex = clean(await page.getByRole("table").first().locator("tbody tr").first().innerText());
step("executions list: " + ex);
check("the run succeeded", ex.includes("SUCCEEDED"));
await page.getByRole("table").first().locator("tbody tr").first().getByRole("link").first().click();
await page.waitForTimeout(1500);
const detail = clean(await page.locator("main").innerText());
check("the run's errors name the rejected orders and why", detail.includes("UNKNOWN_CUSTOMER") && detail.includes("LOOKUP_MISS"));
console.log("page errors:", errs.length ? errs : "none");
await b.close();
if (fails.length) { console.log("FAILED CHECKS:", fails); process.exit(1); }
