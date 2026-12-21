// Manual browser E2E (Playwright + Chrome). Run via e2e/preview_orchestrator.py <scratch> <backend-dir> <frontend-dir>, which starts API+vite on temp ports/DB and seeds data.
import { chromium } from "playwright-core";
const SP = process.argv[2];
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
async function session(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1500, height: 950 } })).newPage();
  page.on("pageerror", (e) => errs.push(email + ": " + e.message));
  await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("link", { name: "Integrations", exact: true }).click();  // the landing page is the dashboard now
  await page.getByRole("link", { name: "pvflow" }).click();
  await page.locator(".react-flow__node").first().waitFor();
  return page;
}
// ------------------------------------------------ designer
const page = await session("designer@acme.com", "granite-willow-pass-7");
await page.getByRole("tab", { name: "Preview" }).click();
const panel = page.getByRole("tabpanel");
const pick = (id) => panel.locator(".pv-controls select").first().selectOption({ label: new RegExp(`^${id} `) }.toString() ? undefined : undefined).catch(() => {});
async function choose(id) { const opt = await panel.locator(".pv-controls select").first().locator("option", { hasText: new RegExp(`^${id} \\(`) }).getAttribute("value"); await panel.locator(".pv-controls select").first().selectOption(opt); }

await choose("j"); await panel.getByRole("button", { name: "Preview", exact: true }).click();
await panel.locator("table tbody tr").first().waitFor();
const hdr = await panel.locator("thead").first().innerText();
step("join preview columns: " + hdr.replace(/\s+/g, " "));
step("summary: " + (await panel.locator(".pv-sum").innerText()).replace(/\s+/g, " "));
const unknownRow = await panel.locator("tbody tr", { hasText: "(empty)" }).first().innerText().catch(() => "n/a");
step("left-join row with no department shows null/empty cells: " + /null/.test(await panel.locator("tbody").first().innerText()));

await choose("m"); await panel.getByRole("button", { name: "Preview", exact: true }).click();
await panel.getByText(/Rows rejected or flagged/).waitFor();
step("map node: " + (await panel.getByText(/Rows rejected or flagged/).innerText()));
step("error row: " + (await panel.locator("table").nth(1).locator("tbody tr").first().innerText()).replace(/\s+/g, " "));
await page.screenshot({ path: `${SP}/8-preview-errors.png` });

await panel.getByRole("button", { name: "Preview every target" }).click();
await panel.getByRole("tab", { name: "t_sal" }).waitFor();
step("previewed every target; result tabs: " + (await panel.getByRole("tablist", { name: "Previewed nodes" }).innerText()).replace(/\s+/g, " "));
await panel.getByRole("tab", { name: "t_hdr" }).click();
step("t_hdr (target columns applied): " + (await panel.locator("thead").first().innerText()).replace(/\s+/g, " ") + " | " + await panel.locator(".badge.neutral").innerText());
await panel.getByRole("tab", { name: "t_sal" }).click();
step("t_sal summary (own validation): " + (await panel.locator(".pv-sum").innerText()).replace(/\s+/g, " "));

// sampling
await panel.locator(".pv-controls select").nth(2).selectOption("100"); await choose("emp");
await panel.getByRole("button", { name: "Preview", exact: true }).click();
await panel.getByText(/Sampled:/).waitFor();
step("sampling warning: " + (await panel.locator(".warn-banner").first().innerText()));
step("sources chip: " + (await panel.locator("p", { hasText: "Sources read" }).innerText()));

// unsaved edit => stale marker; nothing was saved
await page.locator('.react-flow__node[data-id="t_hdr"]').click();
await page.getByRole("complementary", { name: "Properties" }).getByLabel("File / table").fill("renamed.csv");
await page.getByText("outdated — canvas changed").waitFor().catch(() => {});
await panel.getByRole("tab", { name: "t_hdr" }).click();
step("stale badge after unsaved edit: " + (await panel.getByText("outdated — canvas changed").count() > 0));
step("draft still 'unsaved': " + (await page.getByText("unsaved changes").count() > 0));

// invalid edit: preview reports problems + highlights node
await page.locator('.react-flow__node[data-id="j"]').click();
const props = page.getByRole("complementary", { name: "Properties" });
await props.getByLabel("Right keys", { exact: true }).fill(""); await props.getByLabel("Right keys", { exact: true }).blur();
await choose("j"); await panel.getByRole("button", { name: "Preview", exact: true }).click();
await panel.getByRole("alert").waitFor();
step("invalid graph: " + (await panel.getByRole("alert").innerText()).replace(/\s+/g, " "));
step("offending node highlighted: " + (await page.locator('.react-flow__node[data-id="j"] .node.has-error').count() > 0));
await page.screenshot({ path: `${SP}/9-preview-invalid.png` });

// ------------------------------------------------ viewer: no preview
const v = await session("viewer@acme.com", "quartz-meadow-pass-9");
step("viewer sees Preview tab: " + (await v.getByRole("tab", { name: "Preview" }).count() > 0));
await v.locator('.react-flow__node[data-id="j"]').click();
step("viewer sees Preview button: " + (await v.getByRole("button", { name: /Preview/ }).count() > 0));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
