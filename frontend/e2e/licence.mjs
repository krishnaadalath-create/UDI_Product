// Manual browser E2E (Playwright + Chrome): licensing. Run via e2e/licence_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s);
const clean = (s) => s.replace(/\s+/g, " ");
const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
page.on("pageerror", (e) => errs.push(e.message));
await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill(CFG.pw); await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("heading", { name: "Dashboard" }).waitFor();
step("banner with no licence: " + clean(await page.getByTestId("lic-banner").innerText()));

// 1. users cannot be added without a licence
await page.getByRole("link", { name: "Users", exact: true }).click();
await page.getByRole("button", { name: "New user" }).click();
let f = page.getByRole("form", { name: "New user" });
await f.getByLabel("Email").fill("early@acme.com"); await f.getByRole("button", { name: "Create user" }).click();
await page.getByText(/cannot add a user: no licence is installed/).first().waitFor();
step("add user before a licence -> refused: cannot add a user: no licence is installed");

// 2. licence page: garbage, forged and genuine
await page.getByRole("link", { name: "Licence", exact: true }).click();
await page.getByTestId("lic-state").getByText("UNLICENSED").waitFor();
step("state: " + await page.getByTestId("lic-state").innerText() + " | " + clean(await page.getByTestId("lic-explain").innerText()));
await page.getByLabel("Licence text").fill("this is not a licence at all, honest");
await page.getByRole("button", { name: "Install licence" }).click(); await page.getByText(/not a UDI licence/).waitFor();
step("garbage text -> refused: this is not a UDI licence");
await page.getByLabel("Licence file").setInputFiles(CFG.wrong);
await page.getByRole("button", { name: "Install licence" }).click(); await page.getByText(/signature does not verify/).waitFor();
step("licence signed by someone else -> refused: signature does not verify");
await page.getByLabel("Licence file").setInputFiles(CFG.a);
await page.getByRole("button", { name: "Install licence" }).click(); await page.getByText(/Installed LIC-2026-A/).waitFor();
await page.getByTestId("lic-state").getByText("ACTIVE").waitFor();
step("genuine licence installed: " + await page.getByTestId("lic-state").innerText());
step("details: " + clean(await page.getByTestId("lic-details").innerText()));
step("environments vs licence: " + clean(await page.getByTestId("lic-env").innerText()));
step("banner gone while healthy: " + (await page.getByTestId("lic-banner").count() === 0));

// 3. seeded through the real API now that a licence exists; limits visible in the UI
const tok = await page.evaluate(() => Object.values(localStorage).concat(Object.values(sessionStorage)).find((v) => typeof v === "string" && v.split(".").length === 3));
const call = async (m, p, body) => { const r = await fetch("http://127.0.0.1:8020/api/v1" + p, { method: m, headers: { "Content-Type": "application/json", Authorization: "Bearer " + tok }, body: body ? JSON.stringify(body) : undefined }); return [r.status, await r.json().catch(() => ({}))]; };
step("fourth environment -> " + JSON.stringify((await call("POST", "/environments", { code: "UAT", name: "UAT" }))[1].error));
step("rest connection (not licensed) -> " + JSON.stringify((await call("POST", "/connections", { code: "api", name: "Api", connector_type: "rest" }))[1].error));
await call("POST", "/connections", { code: "files", name: "Files", connector_type: "csv" }); await call("PUT", "/connections/files/environments/DEV", { settings: { base_dir: CFG.dir } });
const def = { nodes: [{ id: "s", type: "source", config: { connection: "files", object: "emp.csv" } }, { id: "t", type: "target", config: { connection: "files", object: "out.csv" } }], edges: [{ source: "s", target: "t" }] };
await call("POST", "/flows", { code: "emp", name: "Emp", definition: def }); await call("POST", "/flows/emp/publish"); await call("POST", "/flows/emp/versions/1/deployments", { environment: "DEV" });

// 4. domain restriction in the Users UI
await page.getByRole("link", { name: "Users", exact: true }).click();
await page.getByRole("button", { name: "New user" }).click(); f = page.getByRole("form", { name: "New user" });
await f.getByLabel("Email").fill("bob@evil.com"); await f.getByRole("button", { name: "Create user" }).click();
await page.getByText(/licence covers only: acme.com/).waitFor(); step("user outside the licensed domain -> refused (covers only acme.com)");
await f.getByLabel("Email").fill("ok@acme.com"); await f.getByRole("button", { name: "Create user" }).click(); await page.getByText(/Created ok@acme.com/).waitFor();
step("user inside the licensed domain -> created");

// 5. run an entitled integration from the designer
await page.goto("http://localhost:5173/integrations/emp");
await page.getByRole("button", { name: "Run", exact: true }).click(); await page.waitForURL(/executions\//); await page.getByText("SUCCEEDED").first().waitFor({ timeout: 30000 });
step("integration using the licensed csv connector ran: SUCCEEDED");

// 6. renewal that drops csv (and is close to expiry)
await page.getByRole("link", { name: "Licence", exact: true }).click();
await page.getByLabel("Licence file").setInputFiles(CFG.b); await page.getByRole("button", { name: "Install licence" }).click(); await page.getByText(/Installed LIC-2026-B/).waitFor();
step("renewal installed; banner: " + clean(await page.getByTestId("lic-banner").innerText()));
step("usage warns about csv: " + clean(await page.getByTestId("lic-outside").innerText()));
step("history: " + clean(await page.getByTestId("lic-history").innerText()));
await page.goto("http://localhost:5173/integrations/emp");
await page.getByRole("button", { name: "Run", exact: true }).click(); await page.getByText(/does not include the 'csv' connector|uses the 'csv' connector/).first().waitFor();
step("run after losing csv -> refused with the reason shown in the designer");
await page.screenshot({ path: process.argv[2] + "/licence-refused.png" });

// 7. a Designer sees status but not the install form
const dres = await call("POST", "/users", { email: "dana@acme.com", password: CFG.pw + "!" }); const [, roles] = await call("GET", "/roles");
const dana = dres[1]?.id ?? (await call("GET", "/users"))[1].items.find((u) => u.email === "dana@acme.com").id;
await call("POST", `/users/${dana}/roles`, { role: "Designer", environment: null });
const p2 = await (await b.newContext({ viewport: { width: 1300, height: 900 } })).newPage(); p2.on("pageerror", (e) => errs.push(e.message));
await p2.goto("http://localhost:5173/"); await p2.getByLabel("Email").fill("dana@acme.com"); await p2.getByLabel("Password").fill(CFG.pw + "!"); await p2.getByRole("button", { name: "Sign in" }).click();
await p2.getByRole("link", { name: "Licence", exact: true }).click(); await p2.getByTestId("lic-state").waitFor();
step("designer sees: " + await p2.getByTestId("lic-state").innerText() + " | install form hidden: " + (await p2.getByLabel("Licence text").count() === 0));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
