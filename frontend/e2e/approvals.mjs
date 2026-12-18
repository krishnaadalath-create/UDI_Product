// Manual browser E2E (Playwright + Chrome): approval workflows. Run via e2e/approvals_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
async function as(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
  page.on("pageerror", (e) => errs.push(email + ": " + e.message)); page.on("dialog", (d) => d.accept());
  await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Sign in" }).click(); await page.getByRole("link", { name: "Approvals", exact: true }).waitFor();
  return page;
}
// 1. administrator turns approval on for PROD: 2 approvers
const admin = await as("admin@acme.com", CFG.pw);
await admin.getByRole("link", { name: "Approvals", exact: true }).click();
const row = admin.locator("tr", { hasText: "PROD" }).last();
await row.getByRole("button", { name: "Require approval" }).click();
await admin.getByLabel("Approvers required").fill("2"); await admin.getByRole("button", { name: "Save policy" }).click();
await admin.getByText("2 approver(s), valid 72 h").waitFor();
step("PROD policy set through the UI: " + (await admin.locator("tr", { hasText: "PROD" }).last().innerText()).replace(/\s+/g, " "));

// 2. designer: deploy is refused, request approval
const dana = await as("dana@acme.com", CFG.upw);
step("designer sees no policy editing buttons: " + ((await (async () => { await dana.getByRole("link", { name: "Approvals", exact: true }).click(); await dana.getByText("Policies").waitFor(); return dana.getByRole("button", { name: /Require approval|Change/ }).count(); })()) === 0));
await dana.goto("http://localhost:5173/integrations/emp");
await dana.getByLabel("Environment").selectOption("PROD");
await dana.getByRole("button", { name: "Deploy", exact: true }).click();
await dana.getByText(/requires approval before deployment/).waitFor();
step("deploy to PROD refused: " + (await dana.getByRole("status").first().innerText()).slice(0, 100));
await dana.getByLabel(/Why should/).fill("Month-end load for finance"); await dana.getByRole("button", { name: "Request approval" }).click();
await dana.getByText(/Approval requested for v1/).waitFor(); step("approval requested from the designer");
await dana.getByRole("button", { name: "Deploy", exact: true }).click();
await dana.getByText(/request is PENDING|already open/).first().waitFor(); step("deploy still refused while pending");

// 3. the requester cannot decide; two different approvers do
await dana.getByRole("link", { name: "Approvals", exact: true }).click(); await dana.getByRole("tab", { name: "My requests" }).click();
await dana.locator("tr", { hasText: "emp v1" }).click();
const sec = dana.getByRole("region", { name: "Request detail" }); await sec.waitFor();
step("requester sees the request but no Approve/Reject buttons: " + ((await sec.getByRole("button", { name: /Approve|Reject/ }).count()) === 0) + " | diff: " + (await sec.locator("p.small").nth(1).innerText()).slice(0, 90));
const al = await as("al@acme.com", CFG.upw);
await al.getByRole("link", { name: "Approvals", exact: true }).click();
await al.getByRole("tab", { name: /Needs my decision \(1\)/ }).waitFor(); step("approver's tab shows the pending count: 1");
await al.locator("tr", { hasText: "emp v1" }).click();
await al.getByRole("button", { name: "Reject" }).click();
await al.getByText(/say why you are rejecting/).waitFor(); step("rejecting without a comment is refused");
await al.getByLabel("Comment").fill("ok"); await al.getByRole("button", { name: "Approve" }).click();
await al.getByRole("region", { name: "Request detail" }).getByText(/1\/2|approved · /).first().waitFor().catch(() => {});
step("first approval recorded; status still pending: " + (await al.getByRole("region", { name: "Request detail" }).innerText()).includes("PENDING"));
step("same approver cannot approve again (buttons gone): " + ((await al.getByRole("region", { name: "Request detail" }).getByRole("button", { name: "Approve" }).count()) === 0));
await dana.getByRole("link", { name: "Integrations" }).click(); await dana.goto("http://localhost:5173/integrations/emp");
await dana.getByLabel("Environment").selectOption("PROD"); await dana.getByRole("button", { name: "Deploy", exact: true }).click();
await dana.getByText(/requires approval/).waitFor(); step("one of two approvals is not enough to deploy");
const bo = await as("bo@acme.com", CFG.upw);
await bo.getByRole("link", { name: "Approvals", exact: true }).click(); await bo.locator("tr", { hasText: "emp v1" }).click();
await bo.getByRole("button", { name: "Approve" }).click();
await bo.getByRole("region", { name: "Request detail" }).locator(".badge", { hasText: "APPROVED" }).waitFor(); step("second approver -> APPROVED");

// 4. designer deploys; the approval is used up
await dana.goto("http://localhost:5173/integrations/emp"); await dana.getByLabel("Environment").selectOption("PROD");
await dana.getByRole("button", { name: "Deploy", exact: true }).click();
await dana.getByText("v1 deployed to PROD.").waitFor(); step("designer deployed to PROD after approval");
await dana.getByRole("button", { name: "Deploy", exact: true }).click();
await dana.getByText(/requires approval|already/).first().waitFor({ timeout: 8000 }).catch(() => {});
step("a second deploy with the same approval is refused: " + (await dana.getByRole("status").first().innerText()).slice(0, 90));
await dana.getByRole("link", { name: "Approvals", exact: true }).click(); await dana.getByRole("tab", { name: "My requests" }).click();
step("request now shows: " + (await dana.locator("tr", { hasText: "emp v1" }).innerText()).replace(/\s+/g, " "));
console.log(errs.length ? "PAGE ERRORS: " + errs.join("; ") : "no page errors");
await b.close();
