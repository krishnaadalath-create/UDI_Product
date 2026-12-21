"""Dependency and static security scan. Run from the repository root:  python scripts/security_scan.py
  * pip-audit   - known vulnerabilities in the installed Python packages (queries the public OSV/PyPI advisory database; sends package names and versions only)
  * npm audit   - known vulnerabilities in the frontend packages
  * bandit      - static analysis of the backend (medium and high severity only; low findings are reviewed in docs/SECURITY.md)
Exit status is non-zero if any of them reports something, so it can gate a CI job. Install the tools with:  pip install pip-audit bandit"""
import subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STEPS = [
    ("pip-audit (Python dependencies)", [sys.executable, "-m", "pip_audit"], ROOT / "backend"),
    ("npm audit (frontend dependencies)", ["npm", "audit"], ROOT / "frontend"),
    ("bandit (backend static analysis, medium+)", [sys.executable, "-m", "bandit", "-r", "udi", "-q", "-ll"], ROOT / "backend"),
]
failed = []
for name, cmd, cwd in STEPS:
    print(f"\n=== {name}")
    r = subprocess.run(cmd, cwd=cwd, shell=(cmd[0] == "npm" and sys.platform == "win32"))
    if r.returncode != 0:
        failed.append(name)
print("\nRESULT:", "all clean" if not failed else "FINDINGS in: " + ", ".join(failed))
sys.exit(1 if failed else 0)
