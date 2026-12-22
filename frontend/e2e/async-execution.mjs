// Manual browser E2E (Playwright + Chrome). Run via e2e/async_orchestrator.py <scratch> <backend-dir> <frontend-dir>.
import { chromium } from "playwright-core";
const SP = process.argv[2];
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const page = await (await b.newContext({ viewport: { width: 1500, height: 900 } })).newPage();
const errs = []; page.on("pageerror", (e) => errs.push(e.message));
page.on("dialog", (d) => { console.log("  dialog:", d.message()); d.accept(); });
const step = (s) => console.log("•", s);
await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill("mp-zebra-orbit-pass-1");
await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("link", { name: "Integrations", exact: true }).click();  // the landing page is the dashboard now
await page.getByRole("row", { name: /big/ }).getByRole("link", { name: "canvas" }).click();  // the name now opens the mapping sheet; this script uses the canvas
await page.locator(".react-flow__node").first().waitFor();
const t0 = Date.now();
await page.getByRole("button", { name: "Run", exact: true }).click();
await page.getByRole("heading", { level: 1 }).filter({ hasText: "big" }).waitFor();
step(`Run clicked -> detail page in ${Date.now() - t0} ms (not blocked until completion)`);
// live counter increases without any click
const counter = () => page.locator("[aria-live=polite]").innerText().catch(() => "");
await page.waitForFunction(() => /RUNNING/.test(document.body.innerText) && /records written/.test(document.body.innerText), null, { timeout: 30000 });
const a = await counter(); await page.waitForTimeout(3000); const c = await counter();
step(`live progress without refresh: "${a.trim()}" -> "${c.trim()}"`);
await page.screenshot({ path: `${SP}/5-running.png` });
await page.getByRole("button", { name: "Pause" }).click();
await page.waitForFunction(() => document.querySelector(".badge")?.textContent?.includes("PAUSED") || /PAUSED/.test(document.body.innerText), null, { timeout: 30000 });
const paused = await page.locator("tbody tr").first().innerText();
step("PAUSED: " + paused.replace(/\s+/g, " "));
await page.waitForTimeout(3000);
const paused2 = await page.locator("tbody tr").first().innerText();
step("no progress while paused: " + (paused === paused2));
await page.screenshot({ path: `${SP}/6-paused.png` });
await page.getByRole("button", { name: "Resume" }).click();
await page.waitForFunction(() => /RUNNING|QUEUED/.test(document.body.innerText)); step("resumed");
await page.getByRole("button", { name: "Cancel", exact: true }).click();
await page.waitForFunction(() => /CANCELLED/.test(document.querySelector("h1")?.parentElement?.innerText ?? ""), null, { timeout: 30000 });
step("CANCELLED: " + (await page.locator("tbody tr").first().innerText()).replace(/\s+/g, " "));
await page.getByRole("button", { name: "Retry unfinished targets" }).waitFor(); step("'Retry unfinished targets' offered for the cancelled run");
await page.getByRole("link", { name: "Workers" }).click();
await page.getByRole("heading", { name: /Workers/ }).waitFor(); const wt = page.locator("table").last(); await wt.locator("tbody tr").first().waitFor();  // the page also has the storage card's table
step("workers page: " + (await wt.locator("tbody").innerText()).replace(/\s+/g, " ").slice(0, 160));
await page.screenshot({ path: `${SP}/7-workers.png` });
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
