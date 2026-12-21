// Browser E2E (manual): needs backend on :8000 + `npm run dev`, bootstrap admin admin@acme.com / e2e-zebra-orbit-pass-1,
// `npm i -D playwright-core`, Chrome installed. Usage: node e2e/designer-flow.mjs <scratch-dir-with-data/dev/{emp,dept}.csv>
import { chromium } from "playwright-core";
import fs from "node:fs";
const SP = process.argv[2];
const DATA = `${SP}/data/dev`;
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const page = await (await b.newContext({ viewport: { width: 1500, height: 900 } })).newPage();
const errors = [];
page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
page.on("console", (m) => m.type() === "error" && errors.push("console: " + m.text()));
const U = String(Date.now() % 1000000); const CONN = "files" + U, FLOW = "emp_dept" + U;
const step = (s) => console.log("•", s);
const shot = (n) => page.screenshot({ path: `${SP}/${n}.png` });

await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com");
await page.getByLabel("Password").fill("wrong-password-xx");
await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("alert").waitFor(); step("bad password shows error: " + await page.getByRole("alert").innerText());
await page.getByLabel("Password").fill("e2e-zebra-orbit-pass-1");
await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("heading", { name: "Dashboard" }).waitFor(); step("logged in");

// ---- connection
await page.getByRole("link", { name: "Connections" }).click();
await page.getByRole("button", { name: "New connection" }).click();
await page.getByLabel("Code").fill(CONN); await page.getByLabel("Name").fill("Local files " + U);
await page.getByRole("button", { name: "Create", exact: true }).click();
const sec = page.locator("section.card", { hasText: CONN });
await sec.getByRole("button", { name: /Hide environments|Configure environments/ }).waitFor();
if (await sec.getByRole("button", { name: "Configure environments" }).count()) await sec.getByRole("button", { name: "Configure environments" }).click();
const dev = page.locator("section.card", { hasText: CONN }).locator("form.card", { has: page.getByRole("heading", { name: "DEV" }) });
await dev.getByRole("button", { name: "+ Add" }).first().click();
await dev.getByLabel("Settings name").fill("base_dir"); await dev.getByLabel("Settings value").fill(DATA);
await dev.getByRole("button", { name: "Save" }).click();
await dev.getByRole("status").waitFor(); step("save: " + await dev.getByRole("status").innerText());
await dev.getByRole("button", { name: "Test connection" }).click();
await page.waitForFunction(() => document.body.innerText.includes("Connection test succeeded"));
step("connection test succeeded"); await shot("1-connections");

// secret in settings must be refused by the server
await dev.getByRole("button", { name: "+ Add" }).first().click();
await dev.getByLabel("Settings name").nth(1).fill("password"); await dev.getByLabel("Settings value").nth(1).fill("x");
await dev.getByRole("button", { name: "Save" }).click();
await page.waitForFunction(() => document.body.innerText.includes("under 'secrets'"));
step("secret-looking setting rejected by server");

// ---- integration + designer
await page.getByRole("link", { name: "Integrations" }).click();
await page.getByRole("button", { name: "New integration" }).click();
await page.getByLabel("Code").fill(FLOW); await page.getByLabel("Name").fill("Employees with departments");
await page.getByRole("button", { name: /Create and open/ }).click();
await page.locator(".react-flow").waitFor();

const canvas = await page.locator(".canvas").boundingBox();
async function drop(type, x, y) {
  await page.getByRole("button", { name: type, exact: true }).dragTo(page.locator(".canvas"), { targetPosition: { x, y } });
}
await drop("Source", 80, 100); await drop("Source", 80, 380); await drop("Join", 420, 240); await drop("Target", 760, 240);
await page.waitForFunction(() => document.querySelectorAll(".react-flow__node").length === 4);
step("4 nodes dragged from palette onto canvas");

async function configure(id, fn) { await page.locator(`.react-flow__node[data-id="${id}"]`).click(); await fn(); }
const props = page.getByRole("complementary", { name: "Properties" });
await configure("source_1", async () => {
  await props.getByLabel(/^Connection/).selectOption(CONN); await props.getByLabel("File / table").fill("emp.csv");
  await props.getByRole("button", { name: /Discover schema/ }).click();
  await props.getByRole("cell", { name: "salary" }).waitFor(); step("schema discovered for source_1 (salary field visible)");
});
await configure("source_2", async () => { await props.getByLabel(/^Connection/).selectOption(CONN); await props.getByLabel("File / table").fill("dept.csv"); });
await configure("join_1", async () => {
  await props.getByLabel("Join type").selectOption("left");
  await props.getByLabel("Left keys", { exact: false }).first().fill("dept_id"); await props.getByLabel("Left keys", { exact: false }).first().blur();
  await props.getByLabel("Right keys", { exact: true }).fill("dept_id"); await props.getByLabel("Right keys", { exact: true }).blur();
});
await configure("target_1", async () => { await props.getByLabel(/^Connection/).selectOption(CONN); await props.getByLabel("File / table").fill("joined.csv"); });

async function connect(from, to, toPort) {
  const h = async (sel) => (await page.locator(sel).boundingBox());
  const src = await h(`.react-flow__node[data-id="${from}"] .react-flow__handle.source`);
  const dst = await h(toPort ? `.react-flow__node[data-id="${to}"] .react-flow__handle[data-handleid="${toPort}"]` : `.react-flow__node[data-id="${to}"] .react-flow__handle.target`);
  await page.mouse.move(src.x + src.width / 2, src.y + src.height / 2); await page.mouse.down();
  await page.mouse.move(dst.x + dst.width / 2, dst.y + dst.height / 2, { steps: 12 }); await page.mouse.up();
}
await connect("source_1", "join_1", "left"); await connect("source_2", "join_1", "right"); await connect("join_1", "target_1");
await page.waitForFunction(() => document.querySelectorAll(".react-flow__edge").length === 3);
step("3 edges connected (left/right ports on join)"); await shot("2-designer");

await page.getByRole("button", { name: "Validate" }).click();
await page.waitForFunction(() => document.body.innerText.includes("Flow is valid"), null, { timeout: 15000 });
step("server validation: valid");

// negative: an invalid edit is surfaced and blocks publish
await configure("join_1", async () => { await props.getByLabel("Right keys", { exact: true }).fill(""); await props.getByLabel("Right keys", { exact: true }).blur(); });
await page.getByRole("button", { name: "Validate" }).click();
await page.locator(".bottom li").first().waitFor();
step("invalid draft reported: " + await page.locator(".bottom li").first().innerText());
await page.getByRole("button", { name: "Publish" }).click();
await page.waitForFunction(() => document.querySelector(".banner.bad"));
step("publish blocked: " + await page.locator(".banner.bad").innerText());
await configure("join_1", async () => { await props.getByLabel("Right keys", { exact: true }).fill("dept_id"); await props.getByLabel("Right keys", { exact: true }).blur(); });

await page.getByRole("button", { name: "Publish" }).click();
await page.waitForFunction(() => document.body.innerText.includes("now immutable"));
step("published");
await page.getByRole("button", { name: "Deploy", exact: true }).click();
await page.waitForFunction(() => document.body.innerText.includes("deployed to DEV"));
step("deployed to DEV");
await page.getByRole("button", { name: "Run", exact: true }).click();
await page.getByText("Targets").waitFor(); await page.waitForSelector(".badge");
await shot("3-execution");
step("execution page: " + (await page.locator("h1").innerText()) + " / " + (await page.locator("tbody tr").first().innerText()).replace(/\s+/g, " "));

const out = fs.readFileSync(`${DATA}/joined.csv`, "utf8").trim().split(/\r?\n/);
console.log("joined.csv:\n" + out.join("\n"));
console.log(errors.length ? "BROWSER ERRORS:\n" + errors.join("\n") : "no browser console errors");
await b.close();
