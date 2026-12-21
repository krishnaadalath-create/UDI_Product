import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
const viol = [], errs = [], consoleErr = [];
page.on("console", (m) => { if (m.type() === "error") { const t = m.text(); (/Content Security Policy|violates|Refused to/i.test(t) ? viol : consoleErr).push(t.slice(0, 200)); } });
page.on("pageerror", (e) => errs.push(e.message));
await page.addInitScript(() => { document.addEventListener("securitypolicyviolation", (e) => console.error("Content Security Policy violation: " + e.violatedDirective + " " + e.blockedURI)); });
await page.goto("http://localhost:8053/");
const hdrs = (await page.request.get("http://localhost:8053/")).headers();
console.log("CSP delivered with the page:", (hdrs["content-security-policy"] || "").slice(0, 70) + "…", "| nosniff:", hdrs["x-content-type-options"], "| frame-ancestors none in CSP:", /frame-ancestors 'none'/.test(hdrs["content-security-policy"] || ""));
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill(CFG.pw); await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("heading", { name: "Dashboard" }).waitFor({ timeout: 20000 });
const pages = ["Integrations", "Promotion", "Files", "Connections", "Mapping templates", "Fusion templates", "Approvals", "Schedules", "Executions", "Agents", "Notifications", "Workers", "Users", "Single sign-on", "Licence", "Audit"];
for (const name of pages) {
  const l = page.getByRole("link", { name, exact: true }); if (!(await l.count())) { console.log("  (no link)", name); continue; }
  await l.click(); await page.waitForTimeout(700);
}
// the flow designer (React Flow canvas: lots of inline styles and an SVG layer): create a flow with the API, then open it
const tok = await page.evaluate(() => sessionStorage.getItem("udi.token"));
const api = (path, method, body) => page.evaluate(async ([p, m, b, t]) => (await fetch("/api/v1" + p, { method: m, headers: { "Content-Type": "application/json", Authorization: "Bearer " + t }, body: b ? JSON.stringify(b) : undefined })).status, [path, method, body, tok]);
await api("/connections", "POST", { code: "src", name: "Src", connector_type: "csv" });
const flow = { chunk_size: 100, nodes: [{ id: "s", type: "source", config: { connection: "src", object: "a.csv" } }, { id: "m", type: "map", config: { mappings: [{ target: "x", source: "id" }] } },
  { id: "t", type: "target", config: { connection: "src", object: "b.csv" } }], edges: [{ source: "s", target: "m" }, { source: "m", target: "t" }] };
console.log("flow created:", await api("/flows", "POST", { code: "cspflow", name: "CSP flow", definition: flow }));
await page.goto("http://localhost:8053/integrations/cspflow");
await page.locator(".react-flow").waitFor({ timeout: 15000 });
await page.locator(".react-flow__node").first().waitFor({ timeout: 15000 });
console.log("designer canvas rendered; nodes:", await page.locator(".react-flow__node").count(), "| edges:", await page.locator(".react-flow__edge").count());
await page.locator(".react-flow__node").nth(1).click(); await page.waitForTimeout(500);  // select a step: opens its inspector
const canvas = await page.locator(".react-flow").count();
console.log("React Flow canvas rendered:", canvas > 0);
// a deep link must also work (SPA fallback)
await page.goto("http://localhost:8053/executions"); await page.getByRole("heading", { name: "Executions" }).waitFor({ timeout: 10000 });
console.log("CSP violations:", viol.length ? viol : "none");
console.log("page errors:", errs.length ? errs : "none");
console.log("other console errors:", consoleErr.length ? consoleErr.slice(0, 3) : "none");
const realViol = viol.length, realErr = errs.length;
const inlineBlocked = await page.evaluate(() => new Promise((res) => { window.__x = 0; const s = document.createElement("script"); s.textContent = "window.__x = 1"; document.head.appendChild(s); setTimeout(() => res(window.__x === 0), 200); }));
console.log("policy is ENFORCED (so 'none' above means something): an injected inline script was blocked:", inlineBlocked);
await b.close(); process.exit(realViol || realErr || !inlineBlocked ? 1 : 0);
