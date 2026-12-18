// Manual browser E2E (Playwright + Chrome): dashboard. Run via e2e/dashboard_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
const txt = async (l, id) => (await l.getByTestId(id).innerText()).replace(/\s+/g, " ");
async function open() {
  const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
  page.on("pageerror", (e) => errs.push(e.message)); await page.goto("http://localhost:5173/"); return page;
}
async function signIn(page, email, pw) {
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Sign in" }).click();
}
const a = await open(); await signIn(a, "admin@acme.com", CFG.pw);
await a.getByRole("heading", { name: "Dashboard" }).waitFor();
step("signing in lands on the dashboard: " + a.url());
await a.getByTestId("stat-runs").getByText("4", { exact: true }).waitFor();
step("runs tile: " + await txt(a, "stat-runs"));
step("success rate tile: " + await txt(a, "stat-rate"));
step("records tile: " + await txt(a, "stat-records"));
step("attention list: " + await txt(a, "attention"));
step("worst integrations: " + await txt(a, "worst"));
step("recent failure row: " + await txt(a, "recent"));
step("chart has bars for the runs: " + await a.locator("[data-testid=runs-chart] g[data-bucket] title").evaluateAll((ts) => ts.map((t) => t.textContent).filter((t) => !/: 0 succeeded, 0 failed or partial, 0 other/.test(t))));
step("platform table (admin): " + await txt(a, "platform"));
// filter by environment
await a.getByLabel("Environment").selectOption("TEST");
await a.getByTestId("stat-runs").getByText("1", { exact: true }).waitFor();
step("TEST only -> runs " + await txt(a, "stat-runs") + " | rate " + await txt(a, "stat-rate") + " | all clear shown: " + await a.getByTestId("all-clear").isVisible());
await a.getByLabel("Environment").selectOption("");
await a.getByLabel("Period").selectOption("1"); await a.getByTestId("stat-runs").getByText("4", { exact: true }).waitFor();
step("last hour still has all four: " + await txt(a, "stat-runs"));
// failing run link opens the real execution
await a.getByTestId("recent").getByRole("link").first().click(); await a.waitForURL(/executions\//);
step("recent-failure link opens the execution: " + a.url().replace(/[0-9a-f-]{36}/, "<id>") + " shows FAILED: " + await a.getByText("FAILED").first().waitFor({ timeout: 10000 }).then(() => true, () => false));

// an Operator scoped to TEST sees only TEST, and no admin-only rows
const o = await open(); await signIn(o, "ops@acme.com", CFG.pw2);
await o.getByRole("heading", { name: "Dashboard" }).waitFor(); await o.getByTestId("stat-runs").getByText("1", { exact: true }).waitFor();
step("operator sees only: " + (await o.locator(".muted.small").first().innerText()).replace(/\s+/g, " "));
step("operator runs/rate: " + await txt(o, "stat-runs") + " | " + await txt(o, "stat-rate"));
const plat = await txt(o, "platform");
step("operator platform rows hide admin areas: " + !/Workers|Agents|Notifications/.test(plat) + " (" + plat + ")");
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
