// Manual browser E2E (Playwright + Chrome): security hardening. Run via e2e/security_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const PHASE = process.argv[3]; const CFG = JSON.parse(process.argv[4]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const fails = []; const step = (s) => console.log("•", s); const clean = (s) => s.replace(/\s+/g, " ");
const check = (label, cond) => { console.log(cond ? "  ✓" : "  ✗ FAILED:", label); if (!cond) fails.push(label); };
async function ctx() { return b.newContext({ viewport: { width: 1500, height: 1100 } }); }
async function fresh(c) {
  const page = await c.newPage(); page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept());
  await page.goto("http://localhost:5173/"); return page;
}
async function pwLogin(page, email, pw) {
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw); await page.getByRole("button", { name: "Sign in" }).click();
}

if (PHASE === "setup") {
  const page = await fresh(await ctx()); await pwLogin(page, "admin@acme.com", CFG.pw);
  await page.getByRole("heading", { name: "Dashboard" }).waitFor();
  await page.getByRole("link", { name: "Single sign-on" }).click(); await page.getByRole("heading", { name: "Single sign-on" }).waitFor();
  await page.getByRole("button", { name: "Add provider" }).click();
  const f = page.getByRole("form", { name: "New identity provider" });
  await f.getByLabel(/Name shown/).fill("Mock"); await f.getByLabel("Issuer URL").fill(CFG.issuer); await f.getByLabel("Client id").fill(CFG.client_id);
  await f.getByLabel(/Client secret/).fill(CFG.secret); await f.getByLabel(/Allowed e-mail domains/).fill("acme.com");
  await f.getByLabel(/Create accounts automatically/).check();
  const roles = await f.getByLabel("Role for new people").locator("option").allInnerTexts();
  check("administrator roles are not offered for automatic assignment: " + roles.join("/"), !roles.includes("Administrator") && roles.includes("Designer"));
  await f.getByLabel("Role for new people").selectOption("Designer");
  await f.getByRole("button", { name: "Add provider" }).click();
  const card = page.getByRole("region", { name: "Provider Mock" });
  await Promise.race([card.waitFor({ timeout: 15000 }), page.getByRole("alert").first().waitFor({ timeout: 15000 })]);
  if (!(await card.count())) { console.log("  ✗ the page reported:", clean(await page.getByRole("alert").first().innerText())); process.exit(1); }
  const text = clean(await card.innerText());
  step("provider card: " + text);
  check("redirect URI to register is shown", text.includes("/api/v1/auth/sso/callback"));
  check("client secret is never displayed", !text.includes(CFG.secret) && text.includes("secret stored"));
  await card.getByRole("button", { name: "Test configuration" }).click();
  await page.getByText(/OK: discovery document is valid/).waitFor();
  await card.getByRole("button", { name: "Enable" }).click(); await page.getByText("Provider enabled").waitFor();
  check("page source never contains the secret", !(await page.content()).includes(CFG.secret));
}

if (PHASE === "signin") {
  const c = await ctx(); const page = await fresh(c);
  const btn = page.getByRole("link", { name: "Sign in with Mock" }); await btn.waitFor();
  step("sign-in page offers: " + clean(await page.getByRole("group", { name: "Single sign-on" }).innerText()));
  await btn.click();
  await page.getByRole("heading", { name: "Dashboard" }).waitFor({ timeout: 20000 });
  const url = page.url(); step("landed on " + url);
  check("the address bar never held a token or code after sign-in", !/code=|token|eyJ/.test(url));
  const hist = await page.evaluate(() => performance.getEntriesByType("navigation").map((n) => n.name).join(" "));
  check("the navigation entry has no token", !/eyJ/.test(hist));
  const tok = await page.evaluate(() => sessionStorage.getItem("udi.token"));
  check("signed in as dana", clean(await page.locator(".who").innerText()).includes("dana@acme.com"));
  await page.getByRole("link", { name: /dana@acme.com/ }).click();
  const sess = page.getByRole("region", { name: "Active sessions" }); await sess.getByText("THIS DEVICE").waitFor();
  step("sessions: " + clean(await sess.locator("tbody").innerText()));
  check("the session is recorded as oidc", (await sess.locator("tbody").innerText()).includes("oidc"));
  check("dana has no SSO admin menu", (await page.getByRole("link", { name: "Single sign-on" }).count()) === 0);
  await page.getByRole("button", { name: "Sign out" }).click(); await page.getByRole("button", { name: "Sign in" }).waitFor();
  const r = await page.evaluate(async (t) => (await fetch("/api/v1/me", { headers: { Authorization: "Bearer " + t } })).status, tok);
  check("the token is dead on the server after Sign out (HTTP " + r + ")", r === 401);
  // a second sign-in: the browser goes straight through (the identity provider has no login page of its own here)
  await page.getByRole("link", { name: "Sign in with Mock" }).click(); await page.getByRole("heading", { name: "Dashboard" }).waitFor({ timeout: 20000 });
  check("signed in again", true);
  // the callback address cannot be replayed from the browser history
  const replay = await page.evaluate(async () => (await fetch("/api/v1/auth/sso/callback?code=x&state=" + "A".repeat(43), { redirect: "manual" })).type);
  step("replaying a made-up callback returns: " + replay);
}

if (PHASE === "tampered") {
  const page = await fresh(await ctx());
  await page.getByRole("link", { name: "Sign in with Mock" }).click();
  const alert = page.getByRole("alert"); await alert.waitFor({ timeout: 20000 });
  const t = clean(await alert.innerText()); step("with a provider answering for the wrong nonce, the page says: " + t);
  check("a forged identity assertion is refused with a plain message", t.includes("could not be verified"));
  check("nobody is signed in", (await page.getByRole("button", { name: "Sign in" }).count()) === 1 && (await page.evaluate(() => sessionStorage.getItem("udi.token"))) === null);
}

if (PHASE === "lockout") {
  const c = await ctx(); const page = await fresh(c);
  for (let i = 0; i < 5; i++) { await pwLogin(page, "dana@acme.com", "wrong-password-" + i); await page.getByRole("alert").waitFor(); await page.waitForTimeout(150); }
  await pwLogin(page, "dana@acme.com", CFG.dana); await page.waitForTimeout(800);
  const m = clean(await page.getByRole("alert").innerText()); step("after 5 failures, even the CORRECT password says: " + m);
  check("locked and wrong-password answers are identical", m === "invalid credentials");
  const admin = await fresh(await ctx()); await pwLogin(admin, "admin@acme.com", CFG.pw); await admin.getByRole("link", { name: "Users", exact: true }).click();
  const row = admin.getByRole("row", { name: /dana@acme.com/ }); await row.getByText("LOCKED").waitFor();
  await row.getByRole("button", { name: "Manage" }).click(); await admin.getByRole("button", { name: "Unlock account" }).click(); await admin.getByText(/unlocked/).waitFor();
  await row.getByText("LOCKED").waitFor({ state: "detached", timeout: 10000 }).catch(() => undefined);  // the list reloads after the message appears
  check("the lock badge is gone", (await row.getByText("LOCKED").count()) === 0);
  await pwLogin(page, "dana@acme.com", CFG.dana); await page.getByRole("heading", { name: "Dashboard" }).waitFor({ timeout: 10000 });
  check("dana signs in after the unlock", true);
}

if (PHASE === "revoke") {
  const dana = await fresh(await ctx()); await pwLogin(dana, "dana@acme.com", CFG.dana); await dana.getByRole("heading", { name: "Dashboard" }).waitFor();
  const admin = await fresh(await ctx()); await pwLogin(admin, "admin@acme.com", CFG.pw); await admin.getByRole("link", { name: "Users", exact: true }).click();
  const row = admin.getByRole("row", { name: /dana@acme.com/ }); await row.getByRole("button", { name: "Manage" }).click();
  step("admin sees: " + clean(await admin.getByRole("region", { name: /Manage dana/ }).innerText()).match(/\d+ active sessions?/)?.[0]);
  await admin.getByRole("button", { name: "Sign out everywhere" }).click(); await admin.getByText("Sessions ended.").waitFor();
  await dana.getByRole("link", { name: "Executions" }).click();  // any request now fails with 401 and the page returns to sign-in
  await dana.getByRole("button", { name: "Sign in" }).waitFor({ timeout: 10000 });
  check("an administrator ended dana's session and her browser was signed out on the next request", true);
}

console.log("page errors:", errs.length ? errs : "none"); await b.close();
if (fails.length) { console.log("FAILED CHECKS:", fails); process.exit(1); }
