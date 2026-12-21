// Manual browser E2E (Playwright + Chrome): artifact storage card on the Workers page. Run by fusion_orchestrator.py when UDI_E2E_S3=1.
import { chromium } from "playwright-core";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s); const clean = (s) => s.replace(/\s+/g, " ");
const page = await (await b.newContext({ viewport: { width: 1500, height: 1000 } })).newPage();
page.on("pageerror", (e) => errs.push(e.message)); await page.goto("http://localhost:5173/");
await page.getByLabel("Email").fill("admin@acme.com"); await page.getByLabel("Password").fill("mp-zebra-orbit-pass-1"); await page.getByRole("button", { name: "Sign in" }).click();
await page.getByRole("heading", { name: "Dashboard" }).waitFor();
await page.getByRole("link", { name: "Workers", exact: true }).click();
const card = page.getByTestId("storage-card"); await card.getByTestId("storage-backend").waitFor();
step("storage card: " + clean(await card.innerText()));
step("shows the bucket: " + (await card.innerText()).includes(CFG.bucket) + " | shows no key or secret: " + !/testing|secret|akia/i.test((await card.innerText()).replace(/Run storage check/, "")));
await card.getByRole("button", { name: "Run storage check" }).click(); await card.getByTestId("storage-result").waitFor();
step("check result: " + clean(await card.getByTestId("storage-result").innerText()));
step("page content never contains the access key: " + !(await page.content()).includes("UDI_S3_SECRET"));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
