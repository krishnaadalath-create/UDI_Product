// Manual browser E2E (Playwright + Chrome): users and roles. Run via e2e/users_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
async function open() {
  const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
  page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept()); await page.goto("http://localhost:5173/"); return page;
}
async function signIn(page, email, pw) {
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Sign in" }).click();
}
const admin = await open(); await signIn(admin, "admin@acme.com", CFG.pw);
await admin.getByRole("link", { name: "Users", exact: true }).click();
step("users page lists the bootstrap administrator: " + (await admin.locator("tr", { hasText: "admin@acme.com" }).innerText()).replace(/\s+/g, " "));
await admin.getByRole("button", { name: "What can each role do?" }).click();
step("role matrix: Approver has approval.decide = " + (await admin.getByLabel("Approver has approval.decide").count() > 0) + ", Viewer lacks it = " + (await admin.getByLabel("Viewer lacks approval.decide").count() > 0));
await admin.getByRole("button", { name: "Hide" }).click();

// create a user with a generated password
await admin.getByRole("button", { name: "New user" }).click();
const f = admin.getByRole("form", { name: "New user" });
await f.getByLabel("Email").fill("erin@acme.com"); await f.getByLabel("Display name").fill("Erin E");
const pw1 = await f.getByLabel(/Initial password/).inputValue();
step("a strong initial password was generated: " + (pw1.length >= 12));
await f.getByRole("button", { name: "Create user" }).click();
await admin.getByText(/Created erin@acme.com/).waitFor();
step("new user has no access until a role is granted: " + (await admin.locator("tr", { hasText: "erin@acme.com" }).innerText()).replace(/\s+/g, " "));
await admin.locator("tr", { hasText: "erin@acme.com" }).getByRole("button", { name: "Manage" }).click();
const panel = admin.getByRole("region", { name: "Manage erin@acme.com" });
await panel.getByLabel("Grant role").selectOption("Viewer"); await panel.getByRole("button", { name: "Grant", exact: true }).click();
await admin.getByText("Viewer granted.").waitFor();
await panel.getByLabel("Grant role").selectOption("Operator"); await panel.getByLabel("Environment").selectOption("DEV"); await panel.getByRole("button", { name: "Grant", exact: true }).click();
await admin.getByText("Operator granted.").waitFor();
step("roles shown: " + (await admin.locator("tr", { hasText: "erin@acme.com" }).innerText()).replace(/\s+/g, " "));
await panel.getByLabel("Grant role").selectOption("Operator"); await panel.getByLabel("Environment").selectOption("DEV"); await panel.getByRole("button", { name: "Grant", exact: true }).click();
await admin.getByText(/assignment exists/).waitFor(); step("granting the same role twice is refused");

// the new user signs in: no Users link; /users bounces
const erin = await open(); await signIn(erin, "erin@acme.com", pw1);
await erin.getByRole("link", { name: "Executions" }).waitFor();
step("new user sees no Users/Agents/Audit links: " + ((await erin.getByRole("link", { name: /^(Users|Agents|Audit)$/ }).count()) === 0));
await erin.goto("http://localhost:5173/users"); await erin.getByRole("heading", { name: "Dashboard" }).waitFor().catch(() => {});
step("direct /users URL bounces to the dashboard: " + erin.url().endsWith("/dashboard"));

// revoke Operator; the user's own change-password; admin reset ends sessions
await panel.getByRole("button", { name: "Remove Operator DEV" }).click(); await admin.getByText("Role removed.").waitFor();
step("operator role removed: " + !(await admin.locator("tr", { hasText: "erin@acme.com" }).innerText()).includes("Operator"));

// last administrator protection
await admin.locator("tr", { hasText: "admin@acme.com" }).getByRole("button", { name: "Manage" }).click();
await admin.getByRole("region", { name: "Manage admin@acme.com" }).getByRole("button", { name: "Disable" }).click();
await admin.getByText(/last active user who can manage users/).waitFor(); step("disabling the only administrator is refused");
await admin.getByRole("region", { name: "Manage admin@acme.com" }).getByRole("button", { name: /Remove Administrator/ }).click();
await admin.getByText(/last active user who can manage users/).first().waitFor(); step("removing the only administrator role is refused");

await new Promise((r) => setTimeout(r, 1500));
await admin.locator("tr", { hasText: "erin@acme.com" }).getByRole("button", { name: "Manage" }).click();
const p2 = admin.getByRole("region", { name: "Manage erin@acme.com" });
await p2.getByLabel("New password").fill("Second-passphrase-2026"); await p2.getByRole("button", { name: "Set password" }).click();
await admin.getByText(/Password set for erin@acme.com/).waitFor(); step("admin reset the password");
await erin.getByRole("link", { name: "Executions" }).click();
await erin.getByLabel("Email").waitFor({ timeout: 10000 }); step("erin's existing session was ended: she is back at the sign-in page");
await signIn(erin, "erin@acme.com", pw1); await erin.getByText("invalid credentials").waitFor(); step("old password rejected: invalid credentials");
await erin.getByLabel("Password").fill("Second-passphrase-2026"); await erin.getByRole("button", { name: "Sign in" }).click();
await erin.getByRole("link", { name: "Executions" }).waitFor(); step("new password works");

// self-service change
await erin.getByRole("link", { name: /erin@acme.com/ }).click();
const cp = erin.getByRole("form", { name: "Change password" });
await cp.getByLabel("Current password").fill("wrong-password-123"); await cp.getByLabel("New password (12+ characters)").fill("Third-passphrase-2026"); await cp.getByLabel("Repeat new password").fill("Third-passphrase-2026");
await cp.getByRole("button", { name: "Change password" }).click(); await erin.getByText(/current password is not correct/).waitFor(); step("wrong current password refused");
await cp.getByLabel("Current password").fill("Second-passphrase-2026"); await cp.getByRole("button", { name: "Change password" }).click();
await erin.getByText(/Password changed/).waitFor(); await erin.getByRole("link", { name: "Executions" }).click(); await erin.getByRole("heading", { name: "Executions" }).waitFor();
step("password changed and she stays signed in");
const again = await open(); await signIn(again, "erin@acme.com", "Third-passphrase-2026"); await again.getByRole("link", { name: "Executions" }).waitFor(); step("signs in with the third password");
console.log(errs.length ? "PAGE ERRORS: " + errs.join("; ") : "no page errors");
await b.close();
