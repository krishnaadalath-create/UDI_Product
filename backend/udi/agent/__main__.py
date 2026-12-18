"""CLI:  python -m udi.agent enroll --url https://udi.example.com --token <one-time token> --name plant-1
        python -m udi.agent run [--config agent.json]
        python -m udi.agent keygen-server        (control-plane operators: prints a signing key for UDI_AGENT_SIGNING_KEY)"""
import argparse
import json
import signal
import sys

from udi.agent import protocol as P
from udi.agent.runtime import AgentRuntime, enroll, setup_logging


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="udi.agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enroll")
    e.add_argument("--url", required=True); e.add_argument("--token", required=True); e.add_argument("--name", required=True)
    e.add_argument("--config", default="agent.json"); e.add_argument("--key-file", default="agent.key"); e.add_argument("--ca-bundle")
    r = sub.add_parser("run")
    r.add_argument("--config", default="agent.json")
    sub.add_parser("keygen-server")
    a = ap.parse_args(argv)
    if a.cmd == "keygen-server":
        priv, pub = P.generate_keypair()
        print(f"UDI_AGENT_SIGNING_KEY={priv}\n# public key (agents pin this at enrolment): {pub}")
        return 0
    if a.cmd == "enroll":
        cfg = enroll(a.url, a.token, a.name, a.config, a.key_file, verify=a.ca_bundle or True, extra_config={"ca_bundle": a.ca_bundle} if a.ca_bundle else None)
        print(f"Enrolled as agent {cfg['agent_id']}. Edit {a.config}: the policy is EMPTY, so the agent will refuse everything until you set\n"
              "allowed_types, allowed_hosts and/or allowed_dirs. Credentials go in a local secrets file (secrets_file) or UDI_AGENT_SECRET_<NAME> variables.")
        return 0
    cfg = json.load(open(a.config, encoding="utf-8"))
    setup_logging(cfg.get("log_file"))
    rt = AgentRuntime(cfg)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: rt.stop())
    rt.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
