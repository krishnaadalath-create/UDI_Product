"""Guards for the deployment files (docker-compose.yml, deploy/k8s, frontend nginx config, CI). They cannot prove the images build or the stack runs (Docker was not available);
they catch the drift that is detectable without Docker: syntax, variable names the code does not read, an API port published to the world, root containers, a proxy that
would rewrite Host, and the bootstrap --seed-only mode that the migration step depends on."""
import glob
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[2]
CODE = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (ROOT / "backend" / "udi").rglob("*.py"))
FILES = sorted(glob.glob(str(ROOT / "deploy" / "k8s" / "*.yaml"))) + [str(ROOT / "docker-compose.yml"), str(ROOT / ".github" / "workflows" / "ci.yml")]


def docs(path):
    return [d for d in yaml.safe_load_all(Path(path).read_text(encoding="utf-8")) if d]


@pytest.mark.parametrize("path", FILES)
def test_every_deployment_yaml_parses(path):
    assert docs(path), path


def known(var: str) -> bool:
    return var in CODE or any(var.startswith(p) for p in ("UDI_S3_",)) and "UDI_S3_" in CODE


def test_every_udi_variable_the_deployment_sets_is_one_the_code_reads():
    """A misspelt variable in a manifest is silently ignored and the default applies (e.g. the wrong HSTS or pool size): refuse it."""
    names = set()
    for path in FILES:
        text = Path(path).read_text(encoding="utf-8")
        names |= set(re.findall(r"\b(UDI_[A-Z0-9_]+)\b", text))
    names |= set(re.findall(r"\b(UDI_[A-Z0-9_]+)\b", (ROOT / ".env.example").read_text(encoding="utf-8")))
    # variables that exist only for the deployment layer itself (read by the compose file / the migration command, not by the application)
    deployment_only = {"UDI_ORG_CODE", "UDI_ORG_NAME", "UDI_ADMIN_EMAIL", "UDI_API_PROCESSES"}
    unknown = sorted(n for n in names - deployment_only if not known(n) and not n.endswith("_"))
    assert not unknown, f"not read anywhere in backend/udi: {unknown}"


def test_compose_publishes_only_the_web_tier_and_refuses_missing_secrets():
    c = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    published = {n: s["ports"] for n, s in c["services"].items() if s.get("ports")}
    assert list(published) == ["web"], published  # the API, database and Redis are not reachable from outside
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for must in ("POSTGRES_PASSWORD", "UDI_JWT_SECRET", "UDI_SECRETS_KEY"):
        assert f"${{{must}:?" in text, must
    assert {"postgres", "redis", "migrate", "api", "worker", "scheduler", "notifier", "web"} <= set(c["services"])
    for n in ("api", "worker", "scheduler", "notifier"):
        assert c["services"][n]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
        assert "artifacts:/data/artifacts" in c["services"][n]["volumes"]  # api and workers share one artifact store
    assert "/readyz" in str(c["services"]["api"]["healthcheck"])
    assert c["services"]["worker"]["command"] == ["python", "-m", "udi.worker"] and c["services"]["worker"]["stop_grace_period"] == "60s"


def test_kubernetes_workloads_are_non_root_unprivileged_and_probe_the_right_endpoints():
    deployments = {d["metadata"]["name"]: d for p in FILES for d in docs(p) if d.get("kind") == "Deployment"}
    assert set(deployments) == {"api", "worker", "scheduler", "notifier", "web"}
    for name, d in deployments.items():
        spec = d["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False, name
        for ctr in spec["containers"]:
            sc = ctr["securityContext"]
            assert sc["allowPrivilegeEscalation"] is False and sc["runAsNonRoot"] is True and sc["capabilities"]["drop"] == ["ALL"], name
            assert sc["seccompProfile"]["type"] == "RuntimeDefault", name
            assert "resources" in ctr and "requests" in ctr["resources"], name
    api = deployments["api"]["spec"]["template"]["spec"]["containers"][0]
    assert api["readinessProbe"]["httpGet"]["path"] == "/readyz" and api["livenessProbe"]["httpGet"]["path"] == "/healthz"  # liveness must not depend on the database
    assert deployments["worker"]["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] >= 60  # time to checkpoint the current chunk
    assert deployments["api"]["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    kust = yaml.safe_load((ROOT / "deploy" / "k8s" / "kustomization.yaml").read_text(encoding="utf-8"))
    for r in kust["resources"]:
        assert (ROOT / "deploy" / "k8s" / r).exists(), r
    assert "job-migrate.yaml" not in kust["resources"] and "secret.example.yaml" not in kust["resources"]  # never applied by accident
    secret = [d for d in docs(ROOT / "deploy" / "k8s" / "secret.example.yaml")][0]
    assert all(v == "REPLACE" for v in secret["stringData"].values())  # no real-looking values committed


def test_the_migration_step_seeds_permissions_and_only_bootstraps_when_asked():
    job = docs(ROOT / "deploy" / "k8s" / "job-migrate.yaml")[0]
    cmd = job["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert "alembic upgrade head" in cmd and "--seed-only" in cmd and '[ -n "$UDI_ADMIN_EMAIL" ]' in cmd
    refs = job["spec"]["template"]["spec"]["containers"][0]["envFrom"]
    assert any(r["secretRef"]["name"] == "udi-bootstrap" and r["secretRef"].get("optional") for r in refs)  # absent on routine upgrades


def test_nginx_passes_host_through_sets_csp_and_does_not_buffer_uploads():
    conf = (ROOT / "frontend" / "deploy" / "default.conf.template").read_text(encoding="utf-8")
    assert "proxy_set_header Host $http_host;" in conf and "proxy_request_buffering off;" in conf and "try_files $uri /index.html;" in conf
    assert "client_max_body_size ${UPLOAD_MAX_BODY};" in conf and 'Cache-Control "no-store"' in conf
    assert "location = /readyz" in conf and "location = /healthz" in conf
    sec = (ROOT / "frontend" / "deploy" / "security-headers.conf").read_text(encoding="utf-8")
    assert "default-src 'self'" in sec and "script-src 'self'" in sec and "frame-ancestors 'none'" in sec and "unsafe-eval" not in sec and "script-src 'self' 'unsafe-inline'" not in sec
    assert "$hsts" in sec and "map $http_x_forwarded_proto $hsts" in conf  # HSTS only over https


def test_the_image_installs_runtime_dependencies_only_and_runs_unprivileged():
    d = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "requirements.lock" in d and "requirements-dev" not in d and "USER 10001" in d and "--proxy-headers" in d
    assert "tests" not in re.findall(r"^COPY (\S+)", d, re.M)
    runtime = (ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    assert "pytest" not in runtime and "moto" not in runtime and "psycopg" in runtime
    assert (ROOT / "backend" / "requirements.lock").read_text(encoding="utf-8").count("==") > 30


def test_seed_only_grants_a_missing_permission_without_any_admin_details(tmp_path):
    """The migration step runs `bootstrap --seed-only` on every upgrade so permissions added by a release reach the built-in roles."""
    from udi.platform.models import Base, Permission, Role, RolePermission
    url = f"sqlite:///{(tmp_path / 's.db').as_posix()}"
    eng = create_engine(url)
    Base.metadata.create_all(eng)
    env = {**os.environ, "UDI_DATABASE_URL": url}
    run = lambda *a: subprocess.run([sys.executable, "-m", "udi.platform.bootstrap", *a], cwd=ROOT / "backend", env=env, capture_output=True, text=True)
    assert run("--seed-only").returncode == 0
    with Session(eng) as s:
        admin = s.scalar(select(Role).where(Role.name == "Administrator"))
        assert "sso.manage" in {p.permission_code for p in admin.permissions}
        s.execute(delete(RolePermission).where(RolePermission.permission_code == "sso.manage"))  # simulate a database from before that permission existed
        s.commit()
    r = run("--seed-only")
    assert r.returncode == 0 and "seeded" in r.stdout
    with Session(eng) as s:
        assert "sso.manage" in {p.permission_code for p in s.scalar(select(Role).where(Role.name == "Administrator")).permissions}
    assert run("acme", "Acme", "boss@example.com").returncode != 0  # a new admin with no password is refused, never created blank


def test_every_line_of_requirements_txt_is_a_requirement():
    """pip (and therefore the Docker build) stops at the first line that is not a requirement."""
    from packaging.requirements import InvalidRequirement, Requirement
    bad = []
    for n, line in enumerate((ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8").splitlines(), 1):
        t = line.split("#")[0].strip()
        if t:
            try:
                Requirement(t)
            except InvalidRequirement:
                bad.append(f"line {n}: {t[:30]}…")
    assert not bad, f"requirements.txt contains lines pip cannot read: {bad}"
