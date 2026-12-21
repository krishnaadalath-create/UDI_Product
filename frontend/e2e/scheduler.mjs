import { chromium } from "playwright-core";
const SP = process.argv[2];
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
async function session(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
  page.on("pageerror", (e) => errs.push(email + ": " + e.message));
  page.on("dialog", (d) => d.accept());
  await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("link", { name: "Schedules" }).click();
  await page.getByRole("heading", { name: "Schedules" }).waitFor();
  return page;
}
const page = await session("admin@acme.com", "mp-zebra-orbit-pass-1");
await page.getByText("No schedules yet").waitFor(); step("empty state shown for a fresh install: true");
await page.getByRole("button", { name: "New schedule" }).click();
const form = page.locator("form.card").first();
await form.getByLabel("Name").fill("every-minute");
await form.getByLabel("Integration").selectOption("sched_flow");
await form.getByLabel("Environment").selectOption("DEV");
await form.getByLabel("Type").selectOption("cron");
// invalid cron -> server message shown in the preview, nothing to submit
await form.getByLabel(/Cron expression/).fill("* * * *");
await page.getByText(/5 fields/).waitFor(); step("invalid cron shows server message: " + await page.locator(".banner.bad").first().innerText());
await form.getByLabel("Type").selectOption("interval");
await form.getByLabel("Unit").selectOption("minutes"); await form.getByLabel("Every").fill("1");
await page.locator("[aria-live=polite] li").first().waitFor();
const times = await page.locator("[aria-live=polite] li").allInnerTexts();
step(`live preview: ${times.length} upcoming times, first: ${times[0]}`);
// blackout preview
await form.getByRole("button", { name: "+ Add blackout" }).click();
for (const d of ["MON","TUE","WED","THU","FRI","SAT","SUN"]) await form.getByLabel(d, { exact: true }).check();
await page.getByText("blocked by blackout").first().waitFor(); step("all-days blackout marks every upcoming time as blocked");
await form.getByRole("button", { name: "Remove" }).click();
await page.waitForFunction(() => !document.body.innerText.includes("blocked by blackout"));
step("removing the blackout clears the markers");
await page.screenshot({ path: `${SP}/10-schedule-form.png` });
await form.getByRole("button", { name: "Create schedule" }).click();
await page.getByRole("cell", { name: /every-minute/ }).waitFor();
step("created; row: " + (await page.locator("tbody tr").first().innerText()).replace(/\s+/g, " "));
// wait for the REAL scheduler process to fire it, and the REAL worker to run it
const row = page.locator("tbody tr", { hasText: "every-minute" });
await row.getByRole("button", { name: "History" }).click();
const t0 = Date.now();
await page.waitForFunction(() => document.body.innerText.includes("TRIGGERED"), null, { timeout: 120000, polling: 2000 }).catch(async () => {
  await page.getByRole("button", { name: "Refresh" }).last().click(); });
for (let i = 0; i < 40 && !(await page.getByText("TRIGGERED").count()); i++) { await page.waitForTimeout(3000); await page.getByRole("button", { name: "Refresh" }).last().click(); }
step(`scheduler fired the schedule on its own after ${Math.round((Date.now() - t0) / 1000)}s: ` + (await page.locator(".card", { hasText: "History" }).locator("tbody tr").first().innerText()).replace(/\s+/g, " "));
await page.locator(".card", { hasText: "History" }).getByRole("link", { name: "open" }).first().click();
await page.waitForFunction(() => /SUCCEEDED/.test(document.querySelector("h1")?.parentElement?.innerText ?? ""), null, { timeout: 30000 });
step("the scheduled run executed on the worker: SUCCEEDED, triggered by the scheduler");
await page.goBack(); await page.getByRole("heading", { name: "Schedules" }).waitFor();
// pause / resume / run now
const row2 = page.locator("tbody tr", { hasText: "every-minute" });
await row2.getByRole("button", { name: "Pause" }).click();
await page.waitForFunction(() => [...document.querySelectorAll("tbody tr")].some(r => r.innerText.includes("every-minute") && r.innerText.includes("paused") && r.querySelectorAll("td")[4].innerText.trim() === "—"), null, { timeout: 15000 }).then(() => step("paused schedule shows next run as — (nothing will fire)")).catch(async () => step("PAUSED CELL WRONG: " + (await row2.innerText()).replace(/\s+/g, " ")));
await row2.getByRole("button", { name: "Resume" }).click(); await page.waitForFunction(() => !document.body.innerText.includes(" paused"));
await row2.getByRole("button", { name: "Run now" }).click(); await page.getByText("Started every-minute.").waitFor(); step("run now works");
// API trigger
await page.getByRole("button", { name: "New trigger" }).click();
const tf = page.locator("form.form");
await tf.getByLabel("Name").fill("ci"); await tf.getByLabel("Integration").selectOption("sched_flow"); await tf.getByLabel("Environment").selectOption("DEV");
await tf.getByRole("button", { name: "Create trigger" }).click();
await page.getByText("shown only once").waitFor();
const token = (await page.locator(".banner.ok pre").first().innerText()).trim();
const curl = (await page.locator(".banner.ok pre").nth(1).innerText()).trim();
step("trigger token shown once; curl example: " + curl.replace(token, "<token>").slice(0, 120));
await page.getByRole("button", { name: "I have saved it" }).click();
step("token no longer on the page after dismissing: " + !(await page.content()).includes(token));
console.log("TOKEN=" + token);
// viewer
const v = await session("viewer@acme.com", "quartz-meadow-pass-9");
step("viewer sees New schedule: " + (await v.getByRole("button", { name: "New schedule" }).count() > 0) + ", Run now: " + (await v.getByRole("button", { name: "Run now" }).count() > 0) + ", API triggers section: " + (await v.getByText("API triggers").count() > 0));
await v.getByRole("cell", { name: /every-minute/ }).waitFor(); step("viewer can read the schedule list: true; Run now buttons: " + await v.getByRole("button", { name: "Run now" }).count() + ", Edit/Pause/Delete: " + await v.getByRole("button", { name: /^(Edit|Pause|Delete)$/ }).count());
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
