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
    l = sub.add_parser("runs"); l.add_argument("--config", default="agent.json")
    x = sub.add_parser("errors"); x.add_argument("run_id"); x.add_argument("--config", default="agent.json")
    a = ap.parse_args(argv)
    if a.cmd in ("runs", "errors"):  # local view of executions this agent ran: the ONLY place rejected records and their details exist
        from udi.agent.execution import RunManager, local_errors, local_runs
        class _Rt:  # RunManager only needs the config to find its files
            cfg = json.load(open(a.config, encoding="utf-8"))
        path = RunManager(_Rt()).db_path  # type: ignore[arg-type]
        if a.cmd == "runs":
            for r in local_runs(path):
                print(f"{r['id']}  {r['status']:<16} {r['flow']} v{r['version']} ({r['environment']})  {r['started']}")
        else:
            for e in local_errors(path, a.run_id):
                print(json.dumps({k: e[k] for k in ("target_id", "node_id", "record_key", "field", "code", "severity", "message", "payload")}, default=str))
        return 0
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
