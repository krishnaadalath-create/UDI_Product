// Manual browser E2E (Playwright + Chrome): environment promotion. Run via e2e/promotion_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
const clean = (s) => s.replace(/\s+/g, " ");
async function open(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1600, height: 1200 } })).newPage();
  page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept()); await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw); await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("heading", { name: "Dashboard" }).waitFor(); return page;
}
const a = await open("admin@acme.com", CFG.pw);
const tok = await a.evaluate(() => sessionStorage.getItem(Object.keys(sessionStorage)[0]));
const call = async (m, p, body) => { const r = await fetch("http://127.0.0.1:8023/api/v1" + p, { method: m, headers: { "Content-Type": "application/json", Authorization: "Bearer " + tok }, body: body ? JSON.stringify(body) : undefined }); return [r.status, await r.json().catch(() => ({}))]; };
await a.getByRole("link", { name: "Promotion", exact: true }).click();
await a.getByTestId("matrix").waitFor();
step("matrix: " + clean(await a.getByTestId("matrix").innerText()));
await a.locator("tr", { hasText: "emp" }).first().click();
const panel = a.getByRole("region", { name: "Promote emp" });
const pick = async (v, env) => { await panel.getByLabel("Version").selectOption(String(v)); await panel.getByLabel("Into").selectOption(env); await panel.getByTestId("preflight").waitFor(); };
const chk = async (k) => clean(await panel.getByTestId("chk-" + k).innerText());
const btn = (name) => panel.getByRole("button", { name });

// 1. TEST before DEV: blocked by order
await pick(1, "TEST"); await panel.getByTestId("chk-order").waitFor();
step("v1 -> TEST first: " + await chk("order") + " | promote enabled: " + await btn(/Promote v1 to TEST/).isEnabled());
// 2. DEV then TEST
await pick(1, "DEV"); await a.waitForTimeout(300);
step("v1 -> DEV: " + await chk("order"));
await btn(/Promote v1 to DEV/).click(); await panel.getByTestId("promoted").waitFor(); step(clean(await panel.getByTestId("promoted").innerText()));
await pick(1, "TEST"); await panel.locator('[data-testid="chk-order"][data-status="pass"]').waitFor();
step("v1 -> TEST: " + await chk("order") + " || " + await chk("tested") + " || " + await chk("connections"));
await btn(/Promote v1 to TEST/).click(); await panel.getByTestId("promoted").waitFor(); step(clean(await panel.getByTestId("promoted").innerText()));
// 3. PROD has no connection configuration: blocked
await pick(1, "PROD"); await panel.locator('[data-testid="chk-connections"]').waitFor(); await a.waitForTimeout(300);
step("v1 -> PROD: " + await chk("connections") + " | promote enabled: " + await btn(/Promote v1 to PROD/).isEnabled() + " | " + clean(await panel.getByText(/Blocked:/).innerText()));
// 4. someone configures PROD (by copying TEST's settings): allowed, with a warning; promotion itself must not edit it
await call("PUT", "/connections/files/environments/PROD", { settings: { base_dir: CFG.test_dir } });
await panel.getByRole("button", { name: "Re-check" }).click(); await panel.locator('[data-testid="chk-connections"][data-status="warn"]').waitFor();
step("after PROD is configured: " + await chk("connections"));
await btn(/Promote v1 to PROD/).click(); await panel.getByTestId("promoted").waitFor(); step(clean(await panel.getByTestId("promoted").innerText()));
await call("PUT", "/connections/files/environments/PROD", { settings: { base_dir: CFG.prod_dir } });  // the admin then points PROD at its own folder
// 4b. v2 follows through the same stages
for (const e of ["DEV", "TEST", "PROD"]) { await pick(2, e); await panel.locator('[data-testid="chk-order"][data-status="pass"]').waitFor(); await a.waitForTimeout(250); await btn(new RegExp(`Promote v2 to ${e}`)).click(); await panel.getByTestId("promoted").waitFor(); }
step("v2 promoted DEV -> TEST -> PROD; PROD cell: " + clean(await a.getByTestId("cell-emp-PROD").innerText()));
// 5. rollback v1 -> PROD needs a note (v1 went through the path before, so it is eligible)
await pick(1, "PROD"); await panel.getByText(/rollback of v2/).waitFor();
step("v1 -> PROD: " + await chk("active") + " | button enabled without note: " + await btn(/Roll back v1 to PROD/).isEnabled());
await panel.getByLabel(/Why roll back/).fill("v2 uppercases names; finance wants them as entered");
await btn(/Roll back v1 to PROD/).click(); await panel.getByText(/Rolled back to v1 in PROD/).waitFor(); step(clean(await panel.getByTestId("promoted").innerText()));
await a.getByTestId("cell-emp-PROD").getByText("rollback").waitFor(); await panel.getByTestId("history").locator("tbody tr").first().getByText("rollback").waitFor();
step("matrix now: " + clean(await a.getByTestId("matrix").innerText()));
step("PROD cell: " + clean(await a.getByTestId("cell-emp-PROD").innerText()));
step("history (newest first): " + clean(await panel.getByTestId("history").locator("tbody tr").first().innerText()) + " ... rows: " + await panel.getByTestId("history").locator("tbody tr").count());
// 6. compare
await panel.getByLabel("Compare from").selectOption("1"); await panel.getByLabel("Compare to").selectOption("2"); await panel.getByRole("button", { name: "Compare" }).click();
const cmpDiff = panel.getByTestId("diff").filter({ hasText: "Changed step m" }).last(); await cmpDiff.waitFor(); step("compare v1 -> v2: " + clean(await cmpDiff.innerText()));
// 7. path rule: require a successful run in the previous stage
await a.getByLabel(/Require a successful run/).check(); await a.getByRole("button", { name: "Save path" }).click(); await a.waitForTimeout(500);
await call("PUT", "/flows/emp/draft", { definition: { nodes: [{ id: "s", type: "source", config: { connection: "files", object: "emp.csv" } }, { id: "t", type: "target", config: { connection: "files", object: "out.csv" } }], edges: [{ source: "s", target: "t" }] } });
await call("POST", "/flows/emp/publish");
await a.reload(); await a.locator("tr", { hasText: "emp" }).first().click();
await pick(3, "DEV"); await btn(/Promote v3 to DEV/).click(); await panel.getByTestId("promoted").waitFor();
await pick(3, "TEST"); await panel.locator('[data-testid="chk-tested"][data-status="fail"]').waitFor();
step("v3 -> TEST with the rule on: " + await chk("tested") + " | promote enabled: " + await btn(/Promote v3 to TEST/).isEnabled());
const [s, r] = await call("POST", "/flows/emp/versions/3/deployments", { environment: "TEST" });
step("the plain deploy endpoint cannot skip it: " + s + " " + r.error?.code);
const [, run] = await call("POST", "/executions", { flow: "emp", environment: "DEV", version: 3 }); step("ran v3 in DEV: " + run.status);
await pick(3, "PROD"); await pick(3, "TEST"); await panel.locator('[data-testid="chk-tested"][data-status="pass"]').waitFor();
step("after a successful DEV run: " + await chk("tested") + " | promote enabled: " + await btn(/Promote v3 to TEST/).isEnabled());

// 8. a viewer sees the picture, not the controls
const v = await open("vic@acme.com", CFG.pw2); await v.getByRole("link", { name: "Promotion", exact: true }).click(); await v.getByTestId("matrix").waitFor();
await v.locator("tr", { hasText: "emp" }).first().click();
const vp = v.getByRole("region", { name: "Promote emp" });
step("viewer: " + clean(await vp.getByText(/Your roles do not allow promoting/).innerText()) + " | promote buttons: " + await vp.getByRole("button", { name: /^(Promote|Roll back)/ }).count() + " | history rows: " + await vp.getByTestId("history").locator("tbody tr").count());
step("viewer cannot change the path: " + (await v.getByRole("button", { name: "Save path" }).count() === 0));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
