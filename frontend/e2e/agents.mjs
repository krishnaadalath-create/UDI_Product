// Manual browser E2E (Playwright + Chrome): Secure Agents. Run via e2e/agents_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
const errs = []; page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept());
const step = (s) => console.log("•", s);
const env = { ...process.env, PYTHONPATH: CFG.backend, UDI_AGENT_SECRET_CRM_TOKEN: CFG.token };
await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill("mp-zebra-orbit-pass-1");
await page.getByRole("button", { name: "Sign in" }).click();

async function openEnvs(sec) {
  await sec.getByRole("button", { name: /Configure environments|Hide environments/ }).waitFor();
  if (await sec.getByRole("button", { name: "Configure environments" }).count()) await sec.getByRole("button", { name: "Configure environments" }).click();
}
// 1. a REST connection that is NOT bound to an agent: loopback is denied by the control plane
await page.getByRole("link", { name: "Connections" }).click();
await page.getByRole("button", { name: "New connection" }).click();
let f = page.locator("form.form");
await f.getByLabel("Code").fill("crm"); await f.getByLabel("Name").fill("crm"); await f.getByLabel("Connector").selectOption("rest");
await f.getByRole("button", { name: "Create", exact: true }).click();
const sec = page.locator("section.card", { hasText: "crm" });
await openEnvs(sec);
const dev = () => sec.locator("form.card", { has: page.getByRole("heading", { name: "DEV" }) });
async function addRow(legend, k, v) {
  const fs_ = dev().locator("fieldset:not(.plain)", { hasText: legend });
  await fs_.getByRole("button", { name: "+ Add" }).click();
  const n = await fs_.getByLabel(`${legend} name`).count();
  await fs_.getByLabel(`${legend} name`).nth(n - 1).fill(k); await fs_.getByLabel(`${legend} value`).nth(n - 1).fill(v);
}
step("no agent exists yet, so the Connections form offers no agent selector: " + ((await dev().getByLabel("Run through a Secure Agent").count()) === 0));
await addRow("Settings", "base_url", CFG.restBase); await addRow("Settings", "max_retries", "0");
await dev().getByRole("button", { name: "Save" }).click(); await dev().getByRole("status").waitFor();
await dev().getByRole("button", { name: "Test connection" }).click();
await dev().getByRole("status").filter({ hasText: /EGRESS_DENIED|failed|error/i }).waitFor({ timeout: 15000 }).catch(() => {});
step("direct from the control plane: " + (await dev().getByRole("status").innerText()).replace(/\s+/g, " ").slice(0, 140));

// 2. add an agent through the UI
await page.getByRole("link", { name: "Agents" }).click();
step("empty state shown: " + await page.getByText("No agents yet").waitFor({ timeout: 10000 }).then(() => true, () => false));
await page.getByRole("button", { name: "Add agent" }).click();
await page.getByLabel("Name").fill("plant-1"); await page.getByRole("button", { name: "Create enrolment token" }).click();
const banner = page.locator(".banner.ok"); await banner.waitFor();
const cmd = (await banner.locator("pre").innerText()).trim();
step("UI shows the one-time enrolment command: " + cmd.replace(/--token \S+/, "--token <redacted>"));
const parts = cmd.split(/\s+/); // python -m udi.agent enroll ...
const en = spawnSync(CFG.py, parts.slice(1), { cwd: CFG.agentDir, env, encoding: "utf-8" });
step("agent enrol exit code " + en.status + ": " + (en.stdout || en.stderr).split("\n")[0].slice(0, 80));
await page.getByRole("button", { name: "I have saved it" }).click();
await page.getByText("Waiting to be enrolled").waitFor({ state: "detached" }).catch(() => {});
await page.waitForFunction(() => document.body.innerText.includes("plant-1"), null, { timeout: 15000 });
step("the same token cannot be used twice: " + (spawnSync(CFG.py, [...parts.slice(1), "--config", "x.json", "--key-file", "x.key"], { cwd: CFG.agentDir, env, encoding: "utf-8" }).status !== 0));

// 3. agent starts with deny-all policy => the UI shows it, and work is refused
const cfgPath = CFG.agentDir + "/agent.json";
const c = JSON.parse(fs.readFileSync(cfgPath, "utf-8"));
const agent = spawn(CFG.py, ["-m", "udi.agent", "run"], { cwd: CFG.agentDir, env, stdio: "ignore" });
await page.getByText("ONLINE").waitFor({ timeout: 30000 }).catch(async () => { await page.reload(); await page.getByText("ONLINE").waitFor({ timeout: 30000 }); });
step("agent ONLINE; policy column: " + (await page.locator("tbody tr", { hasText: "plant-1" }).locator("td").nth(5).innerText()).replace(/\s+/g, " "));
agent.kill();
// allow only REST to loopback, locally (the agent owner's decision, not the UI's)
Object.assign(c, { allowed_types: ["rest"], allowed_hosts: ["127.0.0.1"], require_https: false, allow_loopback: true });
fs.writeFileSync(cfgPath, JSON.stringify(c, null, 2));
const agent2 = spawn(CFG.py, ["-m", "udi.agent", "run"], { cwd: CFG.agentDir, env, stdio: "ignore" });
await page.waitForTimeout(3000);

// 4. bind the connection to the agent: secret REFERENCES only
await page.getByRole("link", { name: "Connections" }).click();
const sec2 = page.locator("section.card", { hasText: "crm" });
await openEnvs(sec2);
const dev2 = sec2.locator("form.card", { has: page.getByRole("heading", { name: "DEV" }) });
await dev2.getByLabel("Run through a Secure Agent").selectOption({ label: "plant-1" });
{ const st = dev2.locator("fieldset:not(.plain)", { hasText: "Settings" }); await st.getByRole("button", { name: "+ Add" }).click();
  await st.getByLabel("Settings name").last().fill("auth_type"); await st.getByLabel("Settings value").last().fill("bearer"); }
const rfs = dev2.locator("fieldset:not(.plain)", { hasText: "Secret references" });
await rfs.getByRole("button", { name: "+ Add" }).click();
await rfs.getByLabel("Secret references (names resolved on the agent) name").last().fill("token");
await rfs.getByLabel("Secret references (names resolved on the agent) value").last().fill("CRM_TOKEN");
step("secret field is a plain reference list, no password inputs: " + ((await dev2.locator("input[type=password]").count()) === 0));
await dev2.getByRole("button", { name: "Save" }).click(); await dev2.getByRole("status").waitFor();
await page.waitForTimeout(2000);  // let the save finish and the list reload settle: a click made while the form is still busy is ignored
let ok = false, last = "";
for (let i = 0; i < 6 && !ok; i++) {   // the agent process was only just restarted: allow it a few heartbeats to come online
  // Read the API's own answer (the page reloads its list right after a test, which clears the on-screen notice within a second).
  // A click made while the form is still re-rendering after Save never reaches the server; if no request was sent, simply click again.
  const sent = dev2.page().waitForResponse((r) => /connections\/crm\/test/.test(r.url()), { timeout: 15000 }).catch(() => null);
  await dev2.getByRole("button", { name: "Test connection" }).click({ timeout: 10000 }).catch(() => {});
  const resp = await sent;
  if (!resp) { step("attempt " + (i + 1) + ": click did not reach the server (form was re-rendering); clicking again"); continue; }
  const j = await resp.json();
  last = String(j.message); ok = j.ok === true;
  if (!ok) { step("attempt " + (i + 1) + ": " + last.slice(0, 120)); await page.waitForTimeout(4000); }
}
if (!ok) throw new Error("agent-bound test never succeeded: " + last);
step("through the agent the same loopback API works (bearer token resolved on the agent)");
step("token value anywhere in the page: " + (await page.content()).includes(CFG.token));
const db = spawnSync(CFG.py, ["-c", `import sqlite3,sys;d=sqlite3.connect(sys.argv[1]);print(any(sys.argv[2] in str(r) for t in [x[0] for x in d.execute("select name from sqlite_master where type='table'")] for r in d.execute('select * from '+t)))`, CFG.dbPath, CFG.token], { encoding: "utf-8" });
step("token anywhere in the control-plane database: " + db.stdout.trim());

// 5. activity (metadata only), then revoke
await page.getByRole("link", { name: "Agents" }).click();
await page.locator("tbody tr", { hasText: "plant-1" }).getByRole("button", { name: "Activity" }).click();
await page.getByText("Recent activity").waitFor();
const act = await page.locator("div.card", { hasText: "Recent activity" }).innerText();
step("activity lists ops and destinations: " + /test/.test(act) + "/" + /127\.0\.0\.1/.test(act) + "; contains token: " + act.includes(CFG.token));
await page.locator("div.card", { hasText: "Recent activity" }).getByRole("button", { name: "Close" }).click();
await page.locator("tbody tr", { hasText: "plant-1" }).getByRole("button", { name: "Revoke" }).click();
await page.getByText("REVOKED").waitFor();
step("agent shows REVOKED; revoke button gone: " + ((await page.locator("tbody tr", { hasText: "plant-1" }).getByRole("button", { name: "Revoke" }).count()) === 0));
await page.getByRole("link", { name: "Connections" }).click();
const sec3 = page.locator("section.card", { hasText: "crm" });
await openEnvs(sec3);
const dev3 = sec3.locator("form.card", { has: page.getByRole("heading", { name: "DEV" }) });
await dev3.getByRole("button", { name: "Test connection" }).click();
await page.waitForFunction(() => /AGENT_(REVOKED|NOT_FOUND)|revoked/i.test(document.body.innerText), null, { timeout: 30000 });
step("after revocation: " + (await dev3.getByRole("status").innerText()).replace(/\s+/g, " ").slice(0, 120));
agent2.kill();
console.log(errs.length ? "PAGE ERRORS: " + errs.join("; ") : "no page errors");
await b.close();
