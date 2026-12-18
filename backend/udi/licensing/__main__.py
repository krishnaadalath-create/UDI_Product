"""Vendor-side licence tool (run by EdvenswaTech, NOT part of a customer deployment's runtime).

  python -m udi.licensing keygen --out <dir>            # writes licence_private.key (keep secret!) and licence_public.key
  python -m udi.licensing issue --key <private.key> --org-code acme --licensee "Acme Corp" --domain acme.com \
        --environments 3 --workers 4 --connectors csv,rest,fusion --days 365 [--grace-days 14] [--out file]
  python -m udi.licensing inspect --pub <public.key|base64> <artifact-file|->     # verify + print, offline

The customer installation is given only the PUBLIC key (UDI_LICENCE_PUBLIC_KEYS) and the issued artifact."""
from __future__ import annotations

import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path

from udi.licensing import core


def _iso(dt) -> str:
    return dt.replace(microsecond=0).isoformat() + "Z"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="udi.licensing")
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen"); k.add_argument("--out", required=True)
    i = sub.add_parser("issue")
    i.add_argument("--key", required=True); i.add_argument("--org-code", required=True); i.add_argument("--licensee", required=True)
    i.add_argument("--domain", action="append", default=[], help="licensed email domain (repeatable); use --any-domain to allow all")
    i.add_argument("--any-domain", action="store_true")
    i.add_argument("--environments", type=int, required=True); i.add_argument("--workers", type=int, required=True)
    i.add_argument("--connectors", required=True, help="comma list, or * for all")
    i.add_argument("--days", type=int, required=True); i.add_argument("--grace-days", type=int, default=0)
    i.add_argument("--licence-id"); i.add_argument("--not-before"); i.add_argument("--out")
    v = sub.add_parser("inspect"); v.add_argument("--pub", required=True); v.add_argument("artifact")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "keygen":
            out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
            priv, pub = core.generate_keypair()
            pf = out / "licence_private.key"
            fd = os.open(pf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # refuses to overwrite an existing private key
            with os.fdopen(fd, "w") as f:
                f.write(priv)
            (out / "licence_public.key").write_text(pub)
            print(f"private key: {pf} (keep it secret and off customer systems)\npublic key:  {out / 'licence_public.key'}\nkey id: {core.key_id(pub)}")
        elif a.cmd == "issue":
            if not a.domain and not a.any_domain:
                ap.error("give at least one --domain, or --any-domain explicitly")
            now = core.utcnow()
            nb = core._dt(a.not_before, "--not-before") if a.not_before else now
            payload = {"licence_id": a.licence_id or f"LIC-{now:%Y%m%d%H%M%S}", "licensee": a.licensee, "org_code": a.org_code,
                       "domains": ["*"] if a.any_domain else a.domain, "max_environments": a.environments, "worker_capacity": a.workers,
                       "connectors": [c.strip() for c in a.connectors.split(",") if c.strip()], "not_before": _iso(nb),
                       "not_after": _iso(nb + timedelta(days=a.days)), "grace_days": a.grace_days, "issued_at": _iso(now)}
            art = core.sign(Path(a.key).read_text().strip(), payload)
            if a.out:
                Path(a.out).write_text(art)
                print(f"wrote {a.out}")
            else:
                print(art)
        else:
            pub = Path(a.pub).read_text().strip() if Path(a.pub).exists() else a.pub
            art = sys.stdin.read() if a.artifact == "-" else Path(a.artifact).read_text()
            lic = core.verify(art, [pub])
            print({**lic.view(), "state_now": core.state(lic, core.utcnow())})
    except core.LicenceError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return 2
    except FileExistsError:
        print("error: a private key already exists there; refusing to overwrite it", file=sys.stderr)
        return 2
    except (OSError, ValueError) as e:  # unreadable key/artifact file, bad base64 key, etc.
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
