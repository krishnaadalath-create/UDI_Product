"""Scheduler process: `python -m udi.scheduler` (same env as workers). Safe to run several instances (CAS claim)."""
import logging
import os
import signal
import threading

from udi.db import make_engine
from udi.platform.licence import LicenceConfig
from udi.platform.secrets_store import EncryptedDbSecrets
from udi.scheduling.service import Scheduler
from udi.worker import build_queue


def main() -> None:
    logging.basicConfig(level=os.environ.get("UDI_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    engine = make_engine(os.environ["UDI_DATABASE_URL"])
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    Scheduler(engine, build_queue(engine), EncryptedDbSecrets(engine, os.environ["UDI_SECRETS_KEY"]), licence=LicenceConfig.from_env()).run_forever(
        float(os.environ.get("UDI_SCHEDULER_TICK_SECONDS", "5")), stop)


if __name__ == "__main__":
    main()
