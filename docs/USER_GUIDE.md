# UDI Quick-Start User Guide: one complete end-to-end integration

**Goal:** read `employees.csv`, keep only well-paid employees, add a calculated column, validate the data, and write the result to `high_earners.csv`. You will go from a blank install to a finished, successful run.

Time: about 20 minutes. No database server is needed (SQLite is used).

> Menu names below come from the UI's navigation bar (Dashboard, Integrations, Files, Connections, Executions, Schedules, Licence, ...). Small label differences are possible. The steps follow `docs/DEVELOPMENT.md`.

---

## Part 1: Start the application

### 1.1 Backend (PowerShell terminal 1, in the `backend` folder)

```powershell
cd backend
pip install -r requirements.txt

$env:UDI_DATABASE_URL    = "sqlite:///udi.db"
$env:UDI_ADMIN_PASSWORD  = "MyLongPassword123"      # 12+ characters
$env:UDI_JWT_SECRET      = "replace-with-a-random-string-of-32-or-more-chars"
$env:UDI_SECRETS_KEY     = python -c "from udi.platform.secrets_store import EncryptedDbSecrets as E; print(E.generate_key())"
$env:UDI_INLINE_WORKER   = "1"                      # run jobs inside the API (dev only)
$env:UDI_LICENCE_ENFORCEMENT = "off"                # dev only: skips the licence requirement

python -m alembic upgrade head                      # first time only
python -m udi.platform.bootstrap acme "Acme Corp" admin@acme.com   # first time only
python -m uvicorn udi.api.main:app --port 8000
```

Save the `UDI_SECRETS_KEY` value. Reuse it on later runs, or stored connection secrets cannot be decrypted. Leave this terminal running.

### 1.2 Frontend (PowerShell terminal 2)

```powershell
cd frontend
npm install
npm run dev
```

### 1.3 Sign in

Open http://localhost:5173 and sign in:

- Email: `admin@acme.com`
- Password: the `UDI_ADMIN_PASSWORD` you set

You land on the **Dashboard**. A banner saying licence enforcement is OFF is expected in development.

---

## Part 2: Prepare the sample data

Create a folder, for example `C:\udi-demo`, and inside it a file `employees.csv`:

```csv
id,name,department,salary
1,Alice,Engineering,95000
2,Bob,Sales,42000
3,Carol,Engineering,120000
4,Dan,Support,38000
5,Eve,Sales,67000
6,Frank,Engineering,
```

Row 6 has no salary on purpose, so you can see validation catch it.

---

## Part 3: Create a connection

A connection tells UDI where data lives. Here it is a folder of CSV files.

1. Open **Connections** in the left menu, then **New connection**.
2. Enter a name (for example `Local CSV`) and choose connector type **csv**. Click **Create**.
3. Expand the new connection to configure its environments (DEV / TEST / PROD).
4. For **DEV**, add a setting named `base_dir` with the value `C:\udi-demo`. Click **Save**.
5. Click **Test connection**. It should report success. If it says `base_dir not found`, check the path.

---

## Part 4: Build the integration

1. Open **Integrations**, then **New integration**. Give it a name and code (for example `high-earners`). Click **Create and open designer**.
2. In the designer, drag these nodes from the palette onto the canvas and click each one to set its properties in the **Properties** panel:

| # | Node | Settings |
|---|------|----------|
| 1 | **Source** | Connection: `Local CSV`. File / table: `employees.csv` |
| 2 | **Validate** | Add a rule: Field `salary`, Rule `required`, Severity `error`, Action `reject` |
| 3 | **Filter** | Keep records where: `int(salary) > 50000` |
| 4 | **Map** | Add mappings (see below). Optionally tick **Keep unmapped fields** |
| 5 | **Target** | Connection: `Local CSV`. File / table: `high_earners.csv`. Record key fields: `id` |

Map node rows (Target field / Type / Value):

| Target field | Type | Value |
|---|---|---|
| id | source | id |
| name | source | name |
| department | source | department |
| salary | source | salary |
| bonus | expr | `int(salary) * 0.1` |

3. Connect the nodes in order by dragging from each node's output port to the next node's input port: Source → Validate → Filter → Map → Target.
4. Click **Save draft**.

> Validate rejects row 6 (no salary). Filter drops Bob, Dan and Eve (salary 50000 or less). Expected output: Alice and Carol.

---

## Part 5: Validate, preview, publish

1. Click **Validate**. Fix any reported problems, such as a missing connection or an unconnected port.
2. Optionally use **Preview** on a node to see sample data before running.
3. Click **Publish**. This makes an immutable, versioned copy of the integration.

---

## Part 6: Deploy and run

1. Click **Deploy** and choose **DEV**. This binds the published version to the DEV environment.
2. Click **Run**.
3. Open **Executions** in the left menu and click your run. Watch the status go **QUEUED** → **RUNNING** → **SUCCEEDED**.
4. The execution detail page shows record counts per node, rejected records (row 6, with the reason) and any warnings.

### Check the result

Open `C:\udi-demo\high_earners.csv`. It should contain:

```csv
id,name,department,salary,bonus
1,Alice,Engineering,95000,9500.0
3,Carol,Engineering,120000,12000.0
```

You have completed one end-to-end process.

---

## Part 7 (optional): Next steps

- **Schedule it:** open **Schedules** and run the integration automatically (for example daily).
- **Upload files instead of a folder:** use **Files** to upload `employees.csv`, create a connection of type `managed_files`, and use it as the Source (object `employees.csv`). See `docs/FILES.md`.
- **Promote to TEST/PROD:** use **Promotion** to move a published version to the next environment, with **Approvals** where configured.
- **Notifications:** open **Notifications** to alert on failures.
- **Users and roles:** open **Users** to add team members (Administrator, Designer, Operator, Viewer).

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `npm error ENOENT package.json` | Run npm commands inside `frontend/`, not the project root |
| `KeyError: 'UDI_DATABASE_URL'` | The env vars are not set in this terminal. Set them again |
| Banner: "No licence is installed..." | Set `UDI_LICENCE_ENFORCEMENT=off` for dev, or install a vendor licence (`docs/LICENSING.md`) |
| Run stays QUEUED | Set `UDI_INLINE_WORKER=1`, or start `python -m udi.worker` in another terminal |
| Login page can't reach the API | Make sure uvicorn is running on port 8000 |
| Test connection: `base_dir not found` | Check the path and that the folder exists |
| Stored secrets stop working | `UDI_SECRETS_KEY` changed. Reuse the original key |
