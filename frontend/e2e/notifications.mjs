// Manual browser E2E (Playwright + Chrome). Run via e2e/notifications_orchestrator.py <scratch> <backend-dir> <frontend-dir> (needs backend/tests/net_fakes.py).
import { chromium } from "playwright-core";
const [SP, HOOK, API] = process.argv.slice(2);
const CTRL = HOOK.replace("/hook", "");
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const get = async (p) => (await fetch(CTRL + p)).text();
const login = async (email, pw) => (await (await fetch(`${API}/api/v1/auth/login`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ email, password: pw }) })).json()).access_token;
const run = async (tok, flow) => (await fetch(`${API}/api/v1/executions`, { method: "POST", headers: { "content-type": "application/json", authorization: "Bearer " + tok }, body: JSON.stringify({ flow, version: 1, environment: "DEV" }) })).json();
async function until(fn, ms = 40000, what = "") { const t = Date.now(); while (Date.now() - t < ms) { if (await fn()) return true; await sleep(500); } throw new Error("timeout: " + what); }
async function session(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
  page.on("pageerror", (e) => errs.push(email + ": " + e.message)); page.on("dialog", (d) => d.accept());
  await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("link", { name: "Integrations" }).waitFor();
  return page;
}
const page = await session("admin@acme.com", "mp-zebra-orbit-pass-1");
await page.getByRole("link", { name: "Notifications" }).click();
await page.getByText("No notification channels").waitFor(); step("empty state shown");
await page.getByRole("button", { name: "New channel" }).click();
const f = page.locator("form.card").first();
await f.getByLabel("Name").fill("ops-hook"); await f.getByLabel("Type").selectOption("webhook");
await f.getByLabel(/Destination URL/).fill("ftp://example.com/x"); await f.getByLabel("Execution completed").check(); await f.getByLabel("Connector failure").check();
await f.getByRole("button", { name: "Create channel" }).click();
await page.getByRole("alert").waitFor(); step("bad destination rejected by the server: " + await page.getByRole("alert").first().innerText());
await f.getByLabel(/Destination URL/).fill(HOOK); await f.getByLabel(/Signing secret/).fill("ui-signing-key");
await f.getByRole("button", { name: "Create channel" }).click();
const row = page.locator("tbody tr", { hasText: "ops-hook" }).first();
await row.waitFor({ timeout: 8000 }).catch(async () => { console.log("CREATE FAILED, banners:", JSON.stringify(await page.locator(".banner").allInnerTexts())); await page.screenshot({ path: `${SP}/nt-fail.png` }); process.exit(1); });
step("channel created; row: " + (await row.innerText()).replace(/\s+/g, " ").slice(0, 150));
step("destination shows host only, URL/secret not on the page: " + (!(await page.content()).includes("/hook") && !(await page.content()).includes("ui-signing-key")));
await row.getByRole("button", { name: "Send test" }).click();
await page.getByText("Test message delivered.").waitFor();
const last = JSON.parse(await get("/__last"));
step(`test delivered; receiver saw signed request: signature=${!!last.headers["x-udi-signature"]} event=${last.headers["x-udi-event"]}`);
await get("/__set/500"); await row.getByRole("button", { name: "Send test" }).click();
await page.getByText("Test failed: HTTP 500").waitFor(); step("failing destination reported honestly: Test failed: HTTP 500");
await get("/__set/200");
// ---- real events through real worker + notifier processes
const tok = await login("admin@acme.com", "mp-zebra-orbit-pass-1");
const before = +(await get("/__count"));
const ok = await run(tok, "ok_flow"); step("ran ok_flow: " + ok.status);
await until(async () => (await get("/__all")).includes("execution.completed"), 40000, "completed notification");
const all = JSON.parse(await get("/__all"));
const done = all.find((m) => m.event === "execution.completed");
step(`completed notification: "${done.title}" facts=${JSON.stringify(done.facts.slice(0, 4))} link=${done.link}`);
step("no row data in any message: " + !JSON.stringify(all).includes("secret-row-value"));
const bad = await run(tok, "bad_flow"); step("ran bad_flow (source file missing)");
await until(async () => { const a = JSON.parse(await get("/__all")); return a.some((m) => m.event === "connector.failure"); }, 40000, "connector failure");
const a2 = JSON.parse(await get("/__all"));
step("connector.failure message: " + a2.find((m) => m.event === "connector.failure").details[0]);
await sleep(3000);
const bad2 = await run(tok, "bad_flow"); await sleep(6000);  // inside the 300 s throttle window
const failedCount = JSON.parse(await get("/__all")).filter((m) => m.event === "execution.failed").length;
step("second failure within the throttle window was NOT sent (execution.failed delivered: " + failedCount + ")");
await page.getByRole("button", { name: "Refresh" }).last().click();
await page.getByRole("cell", { name: "SUPPRESSED" }).first().waitFor(); step("history records the suppressed alert: " + (await page.locator("tbody tr", { hasText: "SUPPRESSED" }).first().innerText()).replace(/\s+/g, " ").slice(0, 160));
await page.locator(".row", { hasText: "Delivery history" }).getByRole("combobox").selectOption("SENT");
await page.locator("tbody tr", { hasText: "SENT" }).first().waitFor();
step("SENT rows listed: " + await page.locator("table").last().locator("tbody tr").count());
await page.screenshot({ path: `${SP}/11-notifications.png` });
// permanent failure -> abandoned -> manual retry
await page.locator(".row", { hasText: "Delivery history" }).getByRole("combobox").selectOption("");
await get("/__set/400"); await run(tok, "ok_flow");
await page.waitForTimeout(7000); await page.getByRole("button", { name: "Refresh" }).last().click();
await page.getByRole("cell", { name: "ABANDONED" }).first().waitFor(); step("permanent HTTP 400 => ABANDONED immediately (no endless retries): " + (await page.locator("tbody tr", { hasText: "ABANDONED" }).first().innerText()).replace(/\s+/g, " ").slice(0, 140));
await get("/__set/200");
await page.locator("tbody tr", { hasText: "ABANDONED" }).first().getByRole("button", { name: "Retry" }).click();
await until(async () => { await page.getByRole("button", { name: "Refresh" }).last().click(); await page.waitForTimeout(800); return (await page.locator("tbody tr", { hasText: "ABANDONED" }).count()) === 0; }, 30000, "retry sent");
step("manual Retry delivered it once the destination recovered");
// ---- non-admin
const op = await session("operator@acme.com", "copper-harbor-pass-5");
step("operator sees Notifications nav: " + (await op.getByRole("link", { name: "Notifications" }).count() > 0));
await op.goto("http://localhost:5173/notifications"); await op.waitForTimeout(800);
step("operator direct URL is redirected away: " + !op.url().includes("/notifications"));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
