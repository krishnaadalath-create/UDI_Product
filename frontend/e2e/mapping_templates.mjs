// Manual browser E2E (Playwright + Chrome): mapping templates. Run via e2e/mapping_templates_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const page = await (await b.newContext({ viewport: { width: 1600, height: 1000 }, acceptDownloads: true })).newPage();
const errs = []; page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept());
const step = (s) => console.log("•", s);
await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill(CFG.pw);
await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("link", { name: "Mapping templates", exact: true }).click();
await page.getByText("No templates yet").waitFor(); step("empty state shown");

// 1. create a template through the UI
await page.getByRole("button", { name: "New template" }).click();
const f = page.getByRole("form", { name: "New template" });
await f.getByLabel("Code").fill("emp-basic"); await f.getByLabel("Name").fill("Employee basics");
await f.getByLabel("Target field").fill("id"); await f.getByLabel("Value").fill("id");
await f.getByRole("button", { name: "+ Add mapping" }).click();
await f.getByLabel("Target field").nth(1).fill("NAME"); await f.getByLabel("Type").nth(1).selectOption("expr"); await f.getByLabel("Value").nth(1).fill("upper(name)");
await f.getByRole("button", { name: "Create template" }).click();
const d = page.getByRole("region", { name: "Template emp-basic" }); await d.waitFor();
step("created: expects input fields " + (await d.locator("p.small").first().innerText()));

// 2. sample run with a bad row; invalid formula is refused on save
await d.getByLabel(/Sample input rows/).fill('[{"id":"1","name":"ann"},{"id":"2"}]'); await d.getByRole("button", { name: "Run sample" }).click();
const res = page.getByRole("region", { name: "Sample result" }); await res.waitFor();
step("sample: " + (await res.innerText()).replace(/\s+/g, " ").slice(0, 150));
await d.getByLabel("Value").nth(1).fill("upper(");
await d.getByRole("button", { name: "Save as new version" }).click();
await page.getByRole("alert").waitFor(); step("invalid formula refused: " + (await page.getByRole("alert").innerText()).slice(0, 110));
await d.getByRole("button", { name: "Discard changes" }).click();

// 3. use it in the designer
await page.goto("http://localhost:5173/integrations/emp");
await page.locator(".react-flow").waitFor();
await page.locator('.react-flow__node[data-id="m"]').click();
const panel = page.getByRole("group", { name: "Mapping template" });
await panel.getByLabel("Apply a template").selectOption("emp-basic");
await panel.getByText(/Applied Employee basics v1/).waitFor();
step("applied: " + (await panel.locator("p.small").first().innerText()));
step("node now shows its copied mappings: " + (await page.locator('.react-flow__node[data-id="m"]').innerText()).replace(/\s+/g, " "));
await page.getByLabel("Value").first().fill("employee_id");  // edit one mapping's value
await panel.getByText(/edited since applied/).waitFor(); step("editing the step marks it 'edited since applied'");
await page.getByLabel("Value").first().fill("id"); await panel.getByText("unchanged").waitFor(); step("restoring the value shows 'unchanged' again");
await page.getByRole("button", { name: "Save draft" }).click(); await page.getByText(/Draft v1 saved/).waitFor();
await page.getByRole("button", { name: "Publish" }).click(); await page.getByText(/Published v1/).waitFor(); step("published");
await page.getByRole("button", { name: "Deploy", exact: true }).click(); await page.getByText("v1 deployed to DEV.").waitFor();
await page.getByRole("button", { name: "Run", exact: true }).click(); await page.waitForURL(/executions\//); await page.getByText("SUCCEEDED").first().waitFor({ timeout: 30000 }); step("run succeeded");

// 4. new template version; usage shows the integration is behind
await page.getByRole("link", { name: "Mapping templates", exact: true }).click();
await page.locator("tr", { hasText: "emp-basic" }).getByRole("button", { name: "Open" }).click();
const d2 = page.getByRole("region", { name: "Template emp-basic" });
await d2.getByRole("button", { name: "+ Add mapping" }).click();
await d2.getByLabel("Target field").nth(2).fill("src"); await d2.getByLabel("Type").nth(2).selectOption("const"); await d2.getByLabel("Value").nth(2).fill("hr");
await d2.getByLabel("What changed?").fill("add source marker"); await d2.getByRole("button", { name: "Save as new version" }).click();
await page.getByText("Saved as a new version.").waitFor();
await d2.getByText(/add source marker/).waitFor(); await d2.getByText(/behind: v2 available/).waitFor();
step("versions: " + (await d2.locator("ul.small").first().innerText()).replace(/\s+/g, " ").slice(0, 160));
step("usage: " + (await d2.locator("ul.small").nth(1).innerText()).replace(/\s+/g, " "));
await d2.getByRole("button", { name: "Save as new version" }).count().then((n) => step("no unsaved edits left: " + (n === 0)));

// 5. export, re-import conflict, archive
const [dl] = await Promise.all([page.waitForEvent("download"), d2.getByRole("button", { name: "Export" }).first().click()]);
step("export downloaded as " + dl.suggestedFilename());
await d2.getByRole("button", { name: "Archive" }).click(); await page.getByText(/Archived\. Existing integrations are unaffected/).waitFor();
await page.getByText("No templates yet").waitFor(); step("archived template disappears from the default list");
await page.getByLabel("Show archived").check(); await page.locator("tr", { hasText: "emp-basic" }).getByText("archived").waitFor(); step("…and is visible with 'Show archived'");
console.log(errs.length ? "PAGE ERRORS: " + errs.join("; ") : "no page errors");
await b.close();
