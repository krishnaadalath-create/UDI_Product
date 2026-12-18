// Manual browser E2E (Playwright + Chrome): approvals for publishing. Run via e2e/publish_approvals_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
const clean = (s) => s.replace(/\s+/g, " ");
async function open(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
  page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept()); await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw); await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("heading", { name: "Dashboard" }).waitFor(); return page;
}
const approvals = (p) => p.getByRole("link", { name: "Approvals", exact: true }).click();

// 1. administrator requires 2 approvers for publishing
const admin = await open("admin@acme.com", CFG.pw); await approvals(admin);
await admin.getByText("Policies").waitFor();
const row = admin.getByTestId("publish-policy");
step("before: " + clean(await row.innerText()));
await row.getByRole("button", { name: "Require approval" }).click();
await admin.getByLabel("Approvers required").fill("2"); await admin.getByRole("button", { name: "Save policy" }).click();
await admin.getByTestId("publish-policy").getByText(/2 approver\(s\)/).waitFor();
step("publish policy set through the UI: " + clean(await admin.getByTestId("publish-policy").innerText()));

// 2. a designer cannot publish without approval and asks for it
const dana = await open("dana@acme.com", CFG.pw2);
const tok = await dana.evaluate(() => sessionStorage.getItem(Object.keys(sessionStorage)[0]));
const call = async (m, p, body) => { const r = await fetch("http://127.0.0.1:8021/api/v1" + p, { method: m, headers: { "Content-Type": "application/json", Authorization: "Bearer " + tok }, body: body ? JSON.stringify(body) : undefined }); return [r.status, await r.json().catch(() => ({}))]; };
await dana.goto("http://localhost:5173/integrations/emp");
await dana.getByRole("button", { name: "Publish" }).click();
await dana.getByText(/Publishing needs approval/).waitFor();
step("publish refused: " + clean(await dana.getByRole("status").first().innerText()));
await dana.getByLabel(/Why should v1 be published/).fill("month-end release, reviewed with finance");
await dana.getByRole("button", { name: "Request approval" }).click();
await dana.getByText(/Approval requested to publish v1/).waitFor(); step("approval requested from the designer");
await dana.getByRole("button", { name: "Publish" }).click();
await dana.getByText(/A request is already open/).waitFor(); step("publishing again while pending is still refused: request already open");

// 3. first approver approves (1 of 2); the requester cannot decide
const al = await open("al@acme.com", CFG.pw2); await approvals(al);
await al.getByRole("tab", { name: /Needs my decision \(1\)/ }).waitFor();
await al.locator("tr", { hasText: "emp v1" }).click();
const det = al.getByRole("region", { name: "Request detail" });
step("approver sees: " + clean(await det.innerText()).slice(0, 330));
await det.getByLabel("Comment").fill("mapping reviewed"); await det.getByRole("button", { name: "Approve" }).click();
await det.getByText(/al@acme.com approved/).waitFor(); step("first approval recorded; status: " + clean(await det.getByText(/PENDING|APPROVED/).first().innerText()));
await approvals(dana); await dana.getByRole("tab", { name: "My requests" }).click(); await dana.locator("tr", { hasText: "emp v1" }).click();
step("requester's own view has no Approve button: " + (await dana.getByRole("button", { name: "Approve" }).count() === 0));

// 4. the draft is edited -> the open request is voided (API call: same endpoint the designer's Save uses)
const [s1, saved] = await call("PUT", "/flows/emp/draft", { definition: { nodes: [{ id: "s", type: "source", config: { connection: "files", object: "emp.csv" } }, { id: "m", type: "map", config: { mappings: [{ target: "id", source: "id" }] } }, { id: "t", type: "target", config: { connection: "files", object: "out.csv" } }], edges: [{ source: "s", target: "m" }, { source: "m", target: "t" }] } });
step("draft edited (" + s1 + ", v" + saved.version + ")");
await approvals(dana); await dana.getByRole("tab", { name: "My requests" }).click();
await dana.locator("tr", { hasText: "emp v1" }).getByText("CANCELLED").waitFor(); step("the open request was cancelled by the edit");

// 5. request again; both approvers approve; the designer publishes
await dana.goto("http://localhost:5173/integrations/emp"); await dana.getByRole("button", { name: "Publish" }).click();
await dana.getByText(/Publishing needs approval/).waitFor();
await dana.getByLabel(/Why should v1 be published/).fill("re-request after the mapping change"); await dana.getByRole("button", { name: "Request approval" }).click();
await dana.getByText(/Approval requested to publish v1/).waitFor();
for (const [page, who] of [[al, "al"], [await open("bo@acme.com", CFG.pw2), "bo"]]) {
  await approvals(page); await page.getByRole("tab", { name: /Needs my decision/ }).click();
  await page.locator("tr", { hasText: "emp v1" }).first().click();
  const d = page.getByRole("region", { name: "Request detail" }); await d.getByRole("button", { name: "Approve" }).click(); await d.getByText(new RegExp(who + "@acme.com approved")).waitFor();
}
step("both approvers approved the re-request");
await dana.goto("http://localhost:5173/integrations/emp"); await dana.getByRole("button", { name: "Publish" }).click();
await dana.getByText(/Published v1/).waitFor(); step("designer published v1 after two approvals");
await approvals(dana); await dana.getByRole("tab", { name: "My requests" }).click();
await dana.locator("tr", { hasText: "emp v1" }).first().waitFor();
step("requests now: " + clean(await dana.locator("table").first().innerText()));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
