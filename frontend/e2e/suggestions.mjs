// Manual browser E2E (Playwright + Chrome): schema-aware mapping suggestions. Run via e2e/suggestions_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
const clean = (s) => s.replace(/\s+/g, " ");
async function open(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1600, height: 1100 } })).newPage();
  page.on("pageerror", (e) => errs.push(e.message)); await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw); await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("heading", { name: "Dashboard" }).waitFor(); return page;
}
const admin = await open("admin@acme.com", CFG.pw);
await admin.goto("http://localhost:5173/integrations/hr");
await admin.locator('.react-flow__node[data-id="m"]').click();
const panel = admin.getByRole("complementary", { name: "Properties" });
await panel.getByRole("button", { name: "Suggest mappings from schemas" }).click();
await admin.getByTestId("suggest-result").waitFor();
const res = admin.getByTestId("suggest-result");
step("read: " + clean(await res.locator("small").first().innerText()));
for (const t of ["EmployeeId", "first_name", "Department", "salary"]) step(`${t}: ` + clean(await admin.getByTestId("sug-" + t).innerText()));
step("unmatched: " + clean(await admin.getByTestId("sug-unmatched").innerText()));
step("unused source: " + clean(await res.getByText(/Source fields not used/).innerText()));

// untick one suggestion, add the rest
await admin.getByLabel("Use suggestion for Department").uncheck();
await res.getByRole("button", { name: /Add 3 selected/ }).click();
await admin.getByTestId("suggest-applied").waitFor();
step(clean(await admin.getByTestId("suggest-applied").innerText()));
step("mapping rows now in the step: " + await panel.getByLabel("Target field").evaluateAll((els) => els.map((e) => e.value)));
step("their values: " + await panel.getByLabel("Value").evaluateAll((els) => els.map((e) => e.value)));

// suggesting again leaves the mapped targets alone and offers only what is left
await panel.getByRole("button", { name: "Suggest mappings from schemas" }).click(); await admin.getByTestId("suggest-result").waitFor();
step("second pass: " + clean(await admin.getByTestId("suggest-result").innerText()).slice(0, 260));
await admin.getByRole("button", { name: "Dismiss" }).click();

// publish, deploy and run for real
await admin.getByRole("button", { name: "Save draft" }).click(); await admin.getByText(/Draft v1 saved/).waitFor();
await admin.getByRole("button", { name: "Publish" }).click(); await admin.getByText(/Published v1/).waitFor();
await admin.getByRole("button", { name: "Deploy", exact: true }).click(); await admin.getByText("v1 deployed to DEV.").waitFor();
await admin.getByRole("button", { name: "Run", exact: true }).click(); await admin.waitForURL(/executions\//);
await admin.getByText("SUCCEEDED").first().waitFor({ timeout: 30000 }); step("integration built from the suggestions ran: SUCCEEDED");

// a target that does not exist yet: a clear reason, no guessing
await admin.goto("http://localhost:5173/integrations/hr_new");
await admin.locator('.react-flow__node[data-id="m"]').click();
await admin.getByRole("complementary", { name: "Properties" }).getByRole("button", { name: "Suggest mappings from schemas" }).click();
await admin.getByTestId("suggest-error").waitFor(); step("missing target: " + clean(await admin.getByTestId("suggest-error").innerText()));

// a viewer cannot edit, so the suggestion button is not offered
const v = await open("vic@acme.com", CFG.pw2);
await v.goto("http://localhost:5173/integrations/hr"); await v.locator('.react-flow__node[data-id="m"]').click();
await v.getByRole("complementary", { name: "Properties" }).getByText("Node id").waitFor();
step("viewer sees the suggestion button: " + (await v.getByRole("button", { name: "Suggest mappings from schemas" }).count() > 0));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
