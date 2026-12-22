// Manual browser E2E (Playwright + Chrome): REST + SFTP connections and flows. Run via e2e/connectors_orchestrator.py <scratch> <backend-dir> <frontend-dir> (uses backend/tests/api_fake.py + sftp_fake.py).
import { chromium } from "playwright-core";
import fs from "node:fs";
const SP = process.argv[2];
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
const errs = []; page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept());
const step = (s) => console.log("•", s);
await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill("mp-zebra-orbit-pass-1");
await page.getByRole("button", { name: "Sign in" }).click();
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
  await fs_.getByLabel(`${legend} name`).nth(n - 1).fill(k);
  await fs_.getByLabel(`${legend} value`).nth(n - 1).fill(v);
}
// ---------------- REST connection
const rest = await newConn("crm", "rest");
const opts = await rest.locator("datalist").first().locator("option").evaluateAll((o) => o.map((x) => x.value));
step("setting-name suggestions offered for a REST connection: " + opts.slice(0, 5).join(", ") + ", … (" + opts.length + ")");
await addRow(rest, "Settings", "base_url", CFG.restBase); await addRow(rest, "Settings", "auth_type", "bearer"); await addRow(rest, "Settings", "max_retries", "0");
await addRow(rest, "Secrets (write-only)", "token", CFG.token);
await rest.getByRole("button", { name: "Save" }).click(); await rest.getByRole("status").waitFor();
await rest.getByRole("button", { name: "Test connection" }).click();
await page.waitForFunction(() => document.body.innerText.includes("Connection test succeeded")); step("REST connection test succeeded (bearer token sent from the secret store)");
step("token not visible anywhere on the page: " + !(await page.content()).includes(CFG.token));
// wrong token -> clear, non-leaking error
const bad = rest.locator("fieldset:not(.plain)", { hasText: "Secrets" });
step("after saving, the secret field is empty again (write-only): " + (await bad.getByLabel("Secrets (write-only) name").count() === 0));
await addRow(rest, "Secrets (write-only)", "token", "WRONG-TOKEN-zzz"); await rest.getByRole("button", { name: "Save" }).click(); await page.waitForTimeout(700);
await rest.getByRole("button", { name: "Test connection" }).click();
await page.waitForFunction(() => document.body.innerText.includes("AUTH_FAILED")); step("wrong token => " + (await rest.getByRole("status").innerText()).slice(0, 110) + " (secret not echoed: " + !(await rest.getByRole("status").innerText()).includes("WRONG-TOKEN-zzz") + ")");
await addRow(rest, "Secrets (write-only)", "token", CFG.token); await rest.getByRole("button", { name: "Save" }).click(); await page.waitForTimeout(700);
// ---------------- files connection (target)
const files = await newConn("files", "csv");
await addRow(files, "Settings", "base_dir", CFG.filesDir); await files.getByRole("button", { name: "Save" }).click(); await files.getByRole("status").waitFor();
// ---------------- SFTP connection: wrong pinned key first
const sf = await newConn("sftp1", "sftp");
for (const [k, v] of [["host", "127.0.0.1"], ["port", String(CFG.sftpPort)], ["username", "svc"], ["base_dir", "/"], ["host_key_sha256", "SHA256:" + "A".repeat(43)]]) await addRow(sf, "Settings", k, v);
await addRow(sf, "Secrets (write-only)", "password", "pw-123");
await sf.getByRole("button", { name: "Save" }).click(); await sf.getByRole("status").waitFor();
await sf.getByRole("button", { name: "Test connection" }).click();
await page.waitForFunction(() => document.body.innerText.includes("HOST_KEY_MISMATCH")); step("SFTP with a wrong pinned key is refused: " + (await sf.getByRole("status").innerText()).replace(/\s+/g, " ").slice(0, 120));
await sf.locator("fieldset:not(.plain)", { hasText: "Settings" }).locator("input[aria-label='Settings value']").nth(4).fill(CFG.fingerprint);
await sf.getByRole("button", { name: "Save" }).click(); await page.waitForTimeout(500);
await sf.getByRole("button", { name: "Test connection" }).click();
await page.waitForFunction(() => document.body.innerText.includes("Connection test succeeded") && !document.body.innerText.includes("HOST_KEY_MISMATCH")).catch(() => {});
step("SFTP with the correct pinned key connects: " + (await sf.getByRole("status").innerText()));
await page.screenshot({ path: `${SP}/12-connections.png` });

// ---------------- Designer: REST -> map -> CSV
async function designer(code, build) {
  await page.getByRole("link", { name: "Integrations" }).click();
  await page.getByRole("button", { name: "New integration" }).click();
  await page.getByLabel("Code").fill(code); await page.getByLabel("Name").fill(code);
  await page.getByRole("button", { name: /Create and open/ }).click(); await page.waitForURL(new RegExp(`/integrations/${code}`));
  await page.goto(`http://localhost:5173/integrations/${code}`); await page.locator(".react-flow").waitFor();  // "Create and open" opens the mapping sheet; this script uses the canvas
  await build();
}
async function drop(type, x, y) { await page.getByRole("button", { name: type, exact: true }).dragTo(page.locator(".canvas"), { targetPosition: { x, y } }); }
const props = page.getByRole("complementary", { name: "Properties" });
async function pick(id) { await page.locator(`.react-flow__node[data-id="${id}"]`).click(); }
async function connect(from, to) {
  const s = await page.locator(`.react-flow__node[data-id="${from}"] .react-flow__handle.source`).boundingBox();
  const d = await page.locator(`.react-flow__node[data-id="${to}"] .react-flow__handle.target`).boundingBox();
  await page.mouse.move(s.x + s.width / 2, s.y + s.height / 2); await page.mouse.down();
  await page.mouse.move(d.x + d.width / 2, d.y + d.height / 2, { steps: 12 }); await page.mouse.up();
}
async function publishRun() {
  await page.getByRole("button", { name: "Validate" }).click();
  await page.waitForFunction(() => document.body.innerText.includes("Flow is valid"), null, { timeout: 20000 });
  await page.getByRole("button", { name: "Publish", exact: true }).click(); await page.waitForFunction(() => document.body.innerText.includes("now immutable"));
  await page.getByRole("button", { name: "Deploy", exact: true }).click(); await page.waitForFunction(() => document.body.innerText.includes("deployed to DEV"));
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await page.waitForFunction(() => /SUCCEEDED|FAILED/.test(document.querySelector("h1")?.parentElement?.innerText ?? ""), null, { timeout: 40000 });
  return (await page.locator("h1").locator("xpath=..").innerText()).replace(/\s+/g, " ");
}
await designer("crm_sync", async () => {
  await drop("Source", 80, 120); await drop("Field mapping", 380, 120); await drop("Target", 680, 120);
  await pick("source_1");
  await props.locator("select").first().selectOption("crm"); await props.getByLabel("File / table").fill("/employees");
  await props.getByRole("button", { name: "Offset pagination" }).click();
  const ta = props.locator("textarea"); const t = JSON.parse(await ta.inputValue());
  step("clicked the 'Offset pagination' example; options now: " + JSON.stringify(t).slice(0, 110));
  t.page_size = 3; await ta.fill(JSON.stringify(t, null, 2)); await ta.blur();
  await ta.fill('{"records_path": '); await ta.blur(); await props.getByText(/Not valid JSON/).waitFor(); step("broken JSON is rejected inline (not silently saved)");
  await ta.fill(JSON.stringify(t, null, 2)); await ta.blur();
  await props.getByRole("button", { name: /Discover schema/ }).click(); await props.getByRole("cell", { name: "dept_code" }).waitFor();
  step("schema discovered from the REST API using these options: " + (await props.locator("table.small tbody").innerText()).replace(/\s+/g, " "));
  await props.getByRole("button", { name: "Preview this node" }).click();
  await page.locator(".pv-sum").waitFor(); step("preview of the REST source: " + (await page.locator(".pv-sum").innerText()).replace(/\s+/g, " ") + " | " + (await page.locator(".pv-table tbody tr").count()) + " rows shown");
  await pick("map_1");
  const rows = props.locator(".rowcard");
  const add = async (target, kind, value) => { await props.getByRole("button", { name: "+ Add" }).click(); const r = props.locator(".rowcard").last(); await r.getByLabel("Target field").fill(target); await r.getByLabel("Type").selectOption(kind); await r.getByLabel("Value").fill(value); };
  await add("id", "source", "id"); await add("who", "expr", "upper(name)"); await add("dept", "source", "dept_code");
  await pick("target_1"); await props.locator("select").first().selectOption("files"); await props.getByLabel("File / table").fill("crm_out.csv");
  await connect("source_1", "map_1"); await connect("map_1", "target_1");
  await page.waitForFunction(() => document.querySelectorAll(".react-flow__edge").length === 2);
});
step("REST -> CSV execution: " + await publishRun());
const csv = fs.readFileSync(`${CFG.filesDir}/crm_out.csv`, "utf8").trim().split(/\r?\n/);
step(`crm_out.csv has ${csv.length - 1} rows; header=${csv[0]}; first=${csv[1]}; last=${csv[csv.length - 1]}`);

// ---------------- Designer: SFTP -> SFTP
await designer("sftp_sync", async () => {
  await drop("Source", 80, 120); await drop("Target", 520, 120);
  await pick("source_1"); await props.locator("select").first().selectOption("sftp1"); await props.getByLabel("File / table").fill("in/emp_*.csv");
  await props.getByRole("button", { name: "Several files by pattern" }).click();
  await pick("target_1"); await props.locator("select").first().selectOption("sftp1"); await props.getByLabel("File / table").fill("out/emp_out.csv");
  await props.getByRole("button", { name: "Atomic publish (default)" }).click();
  await connect("source_1", "target_1"); await page.waitForFunction(() => document.querySelectorAll(".react-flow__edge").length === 1);
});
step("SFTP -> SFTP execution: " + await publishRun());
const out = fs.readFileSync(`${CFG.sftpRoot}/out/emp_out.csv`, "utf8").trim().split(/\r?\n/);
step(`published file out/emp_out.csv: ${out.length - 1} rows from 2 input files; header=${out[0]}; leftovers in out/: ${JSON.stringify(fs.readdirSync(`${CFG.sftpRoot}/out`))}`);
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
