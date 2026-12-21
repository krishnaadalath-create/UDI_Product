// Manual browser E2E (Playwright + Chrome): file upload and management. Run via e2e/files_orchestrator.py <scratch> <backend-dir> <frontend-dir>
import { chromium } from "playwright-core";
import path from "node:path";
const CFG = JSON.parse(process.argv[3]);
const b = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe", headless: true });
const errs = []; const step = (s) => console.log("•", s); const clean = (s) => s.replace(/\s+/g, " ");
async function open(email, pw) {
  const page = await (await b.newContext({ viewport: { width: 1600, height: 1300 }, acceptDownloads: true })).newPage();
  page.on("pageerror", (e) => errs.push(e.message)); page.on("dialog", (d) => d.accept()); await page.goto("http://localhost:5173/");
  await page.getByLabel("Email").fill(email); await page.getByLabel("Password").fill(pw); await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("heading", { name: "Dashboard" }).waitFor(); return page;
}
const page = await open("admin@acme.com", CFG.pw);
await page.getByRole("link", { name: "Files", exact: true }).click(); await page.getByRole("heading", { name: "Files" }).waitFor();
const form = page.getByRole("form", { name: "Upload a file" });
const detail = page.getByTestId("file-detail");
async function upload(name, wait = 30000) {
  await form.getByLabel("File to upload").setInputFiles(path.join(CFG.data, name));
  await form.getByRole("button", { name: /^Upload/ }).click();
  await Promise.race([page.getByTestId("upload-ok").waitFor({ timeout: wait }), page.getByRole("alert").first().waitFor({ timeout: wait })]);
}
const apply = async () => { await page.getByRole("form", { name: "Reading options" }).getByRole("button", { name: "Apply and re-detect" }).click(); await page.waitForTimeout(1000); };
const schema = async () => clean(await page.getByTestId("file-schema").locator("tbody").innerText());

// 1. a semicolon-delimited Windows-1252 file with accents and several kinds of "empty"
await upload("empleados.csv");
step("upload message: " + clean(await page.getByTestId("upload-ok").innerText()));
const ro = page.getByRole("form", { name: "Reading options" });
step("detected: delimiter=" + JSON.stringify(await ro.getByLabel("Delimiter").inputValue()) + " encoding=" + await ro.getByLabel("Encoding").inputValue() + " | " + clean(await detail.locator(".warn-banner").first().innerText()));
const meta = clean(await page.getByTestId("file-meta").innerText());
step("metadata: " + meta.replace(CFG.expected["empleados.csv"], "<sha256 matches the file on disk: " + meta.includes(CFG.expected["empleados.csv"]) + ">"));
step("columns: " + await schema());
await page.getByRole("button", { name: "Preview rows" }).click(); await page.getByTestId("file-preview").waitFor();
step("preview: " + clean(await page.getByTestId("file-preview").locator("tbody").innerText()) + " | null cells: " + await page.getByTestId("file-preview").locator(".null").count());

// 2. override a wrong choice and put it back
await ro.getByLabel("Delimiter").selectOption(","); await apply();
step("with a comma delimiter (a bad idea, but honoured): " + await schema());
await ro.getByLabel("Delimiter").selectOption(";"); await apply();
step("back to semicolon: " + await schema());

// 3. duplicate headers need review
await upload("duplicates.csv");
step("duplicates.csv: " + clean(await detail.getByRole("alert").first().innerText()) + " | status: " + clean(await detail.locator(".badge").first().innerText()));
await ro.getByLabel("First row is a header").selectOption("no"); await apply();
step("after saying there is no header: status " + clean(await detail.locator(".badge").first().innerText()) + " | " + await schema());

// 4. Excel with two sheets
await upload("staff.xlsx");
step("staff.xlsx: " + clean(await detail.locator(".warn-banner").first().innerText()));
await ro.getByLabel("Sheet").selectOption("Departments"); await apply();
step("sheet Departments: " + await schema());
// 5. JSON and XML record detection
await upload("staff.json");
step("staff.json record path: " + await ro.getByLabel(/Record path/).inputValue() + " | " + await schema());
await upload("staff.xml");
step("staff.xml record element: " + await ro.getByLabel(/Record element/).inputValue() + " | " + await schema());

// 6. hostile uploads
await detail.getByRole("button", { name: "Close" }).click();
for (const n of ["run.exe", "page.csv", "macro.xlsx", "eicar.csv"]) {
  await upload(n); step(`${n} -> ` + clean(await page.getByRole("alert").first().innerText()));
  await page.getByRole("button", { name: "Refresh" }).count();
}
step("none of the four was stored: " + ((await page.getByTestId("files").locator("tbody tr").allInnerTexts()).filter((t) => /run\.exe|page\.csv|macro|eicar/.test(t)).length === 0));

// 7. a 15 MB file (400,000 rows)
const t0 = Date.now(); await upload("big.csv", 120000);
step("big.csv uploaded in " + Math.round((Date.now() - t0) / 1000) + " s: " + clean(await page.getByTestId("file-meta").innerText()).split("Checksum")[0] + " | checksum matches: " + clean(await page.getByTestId("file-meta").innerText()).includes(CFG.expected["big.csv"]));

// 8. filters, search and sorting
await detail.getByRole("button", { name: "Close" }).click();
const filters = page.getByRole("search", { name: "Filter files" });
const names = async () => (await page.getByTestId("files").locator("tbody tr td:first-child").allInnerTexts()).map((s) => s.replace(/\s+v\d+$/, ""));
await filters.getByLabel("Search").fill("staff"); await page.waitForTimeout(600); step("search 'staff': " + (await names()).join(", "));
await filters.getByLabel("Search").fill(""); await filters.getByLabel("Type").selectOption("xlsx"); await page.waitForTimeout(600); step("type xlsx: " + (await names()).join(", "));
await filters.getByLabel("Type").selectOption(""); await filters.getByLabel("Sort by").selectOption("size"); await page.waitForTimeout(600); step("largest first: " + (await names()).slice(0, 2).join(", "));
await filters.locator("label", { hasText: /^Status/ }).locator("select").selectOption("NEEDS_REVIEW"); await page.waitForTimeout(600); step("status NEEDS_REVIEW: " + ((await names()).join(", ") || "none (the duplicate-header file was fixed)"));
await filters.locator("label", { hasText: /^Status/ }).locator("select").selectOption("");

// 9. an integration reads an uploaded file
await page.goto("http://localhost:5173/integrations/ingest");
await page.locator('.react-flow__node[data-id="s"]').click();
const props = page.getByRole("complementary", { name: "Properties" });
await props.getByLabel(/^File \/ table|^Object/).first().waitFor().catch(() => {});
await page.locator("datalist#udi-uploaded-files option").first().waitFor({ state: "attached", timeout: 15000 }).catch(() => {});
const opts = await page.locator("datalist#udi-uploaded-files option").evaluateAll((os) => os.map((o) => o.value));
step("the designer suggests uploaded files for the source: " + opts.join(", "));
await page.getByRole("button", { name: "Run", exact: true }).click(); await page.waitForURL(/executions\//);
await page.getByText(/SUCCEEDED|FAILED/).first().waitFor({ timeout: 60000 });
step("run: " + clean(await page.locator("table").first().innerText()).slice(0, 120));

// 10. download is byte-exact
await page.goto("http://localhost:5173/files"); await page.getByTestId("file-empleados.csv").click();
const [dl] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Download" }).click()]);
await dl.saveAs(CFG.download); step("downloaded as: " + dl.suggestedFilename());

// 11. delete, then the integration fails with a clear reason
await page.getByTestId("file-staff.json").click(); await page.getByRole("button", { name: "Delete" }).click(); await page.waitForTimeout(800);
step("staff.json deleted; still listed: " + (await names()).includes("staff.json"));
await page.getByTestId("file-empleados.csv").click(); await page.getByRole("button", { name: "Delete" }).click(); await page.waitForTimeout(800);
await page.goto("http://localhost:5173/integrations/ingest"); await page.getByRole("button", { name: "Run", exact: true }).click(); await page.waitForURL(/executions\//);
await page.getByText(/FAILED/).first().waitFor({ timeout: 60000 });
step("after deleting the file the run fails: " + clean(await page.locator("table").first().innerText()).slice(0, 200));

// 12. a viewer
const v = await open("vic@acme.com", CFG.pw2);
await v.getByRole("link", { name: "Files", exact: true }).click(); await v.getByTestId("files").waitFor();
step("viewer: upload form present: " + (await v.getByRole("form", { name: "Upload a file" }).count() > 0));
await v.getByTestId("file-big.csv").click(); await v.getByTestId("file-detail").waitFor();
step("viewer sees details but no Download/Preview/Delete/Apply: " + [await v.getByRole("button", { name: "Download" }).count(), await v.getByRole("button", { name: "Preview rows" }).count(),
  await v.getByRole("button", { name: "Delete" }).count(), await v.getByRole("button", { name: "Apply and re-detect" }).count()].join("/"));
console.log(errs.length ? "PAGE ERRORS: " + errs.join(" | ") : "no page errors");
await b.close();
