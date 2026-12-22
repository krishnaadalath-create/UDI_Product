# Starts the UDI backend for local development. Run from anywhere:   .\backend\start_dev.ps1     (or double-click start_dev.cmd)
#  - sets all environment variables for you (DEV ONLY: licence enforcement off, jobs run inside the API)
#  - creates the secrets key / JWT secret ONCE and reuses them from backend\.dev-env (git-ignored), so stored secrets keep working
#  - applies database migrations, creates the first organisation + admin if the database is new, then starts the API with --reload
param(
    [int]$Port = 8000,
    [string]$Database = "sqlite:///udi.db",
    [string]$AdminEmail = "admin@acme.com",
    [string]$AdminPassword = "MyLongPassword123"   # only used the first time, when the database is created
)
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

# ---- persistent dev secrets
$envFile = Join-Path $PSScriptRoot ".dev-env"
$vals = @{}
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object { if ($_ -match '^([A-Z_]+)=(.+)$') { $vals[$Matches[1]] = $Matches[2].Trim() } }
}
if (-not $vals.ContainsKey("UDI_SECRETS_KEY")) {
    $vals["UDI_SECRETS_KEY"] = (python -c "from udi.platform.secrets_store import EncryptedDbSecrets as E; print(E.generate_key())").Trim()
}
if (-not $vals.ContainsKey("UDI_JWT_SECRET")) {
    $vals["UDI_JWT_SECRET"] = (python -c "import secrets; print(secrets.token_urlsafe(48))").Trim()
}
($vals.GetEnumerator() | Sort-Object Name | ForEach-Object { "$($_.Name)=$($_.Value)" }) | Set-Content -Path $envFile -Encoding ascii

$env:UDI_DATABASE_URL        = $Database
$env:UDI_SECRETS_KEY         = $vals["UDI_SECRETS_KEY"]
$env:UDI_JWT_SECRET          = $vals["UDI_JWT_SECRET"]
$env:UDI_INLINE_WORKER       = "1"
$env:UDI_LICENCE_ENFORCEMENT = "off"
# local database FILES (SQLite / Access) are refused unless their folder is listed here; dev default: the repo's demo-data\db folder
if (-not $env:UDI_DATABASE_FILE_DIRS) { $env:UDI_DATABASE_FILE_DIRS = (Join-Path (Split-Path $PSScriptRoot -Parent) "demo-data\db") }

# ---- is the port free?
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    $id = ($busy | Select-Object -First 1).OwningProcess
    Write-Host "Port $Port is already in use by process $id (probably an older backend)." -ForegroundColor Yellow
    Write-Host "Stop it first:  Stop-Process -Id $id     (or press Ctrl+C in the terminal that runs it), then run this script again."
    exit 1
}

# ---- database
$fresh = $false
if ($Database -like "sqlite:///*") {
    $path = $Database.Substring("sqlite:///".Length)
    if (-not [System.IO.Path]::IsPathRooted($path)) { $path = Join-Path $PSScriptRoot $path }
    $fresh = -not (Test-Path $path)
}
Write-Host "Applying database migrations..." -ForegroundColor Cyan
python -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { Write-Host "Migration failed." -ForegroundColor Red; exit 1 }
if ($fresh) {
    Write-Host "New database: creating organisation 'acme' and administrator $AdminEmail ..." -ForegroundColor Cyan
    $env:UDI_ADMIN_PASSWORD = $AdminPassword
    python -m udi.platform.bootstrap acme "Acme Corp" $AdminEmail
    Remove-Item Env:\UDI_ADMIN_PASSWORD
}

Write-Host "`nStarting UDI backend on http://127.0.0.1:$Port  (auto-reloads when backend code changes; Ctrl+C to stop)`n" -ForegroundColor Green
python -m uvicorn udi.api.main:app --port $Port --reload
# powershell -ExecutionPolicy Bypass .\start_dev.ps1