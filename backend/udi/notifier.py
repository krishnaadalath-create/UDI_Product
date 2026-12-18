"""Notification dispatcher process: `python -m udi.notifier` (same env as workers). Safe to run several instances.
Env: UDI_PUBLIC_URL (links in messages), UDI_NOTIFIER_TICK_SECONDS (5). Dev only: UDI_ALLOW_PRIVATE_DESTINATIONS=1."""
import logging
import os
import signal
import threading

from udi.db import make_engine
from udi.notifications.service import Dispatcher
from udi.platform.secrets_store import EncryptedDbSecrets


def main() -> None:
    logging.basicConfig(level=os.environ.get("UDI_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    engine = make_engine(os.environ["UDI_DATABASE_URL"])
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    Dispatcher(engine, EncryptedDbSecrets(engine, os.environ["UDI_SECRETS_KEY"]), base_url=os.environ.get("UDI_PUBLIC_URL"),
               allow_private=os.environ.get("UDI_ALLOW_PRIVATE_DESTINATIONS") == "1",
               allow_http=os.environ.get("UDI_ALLOW_PRIVATE_DESTINATIONS") == "1").run_forever(
        float(os.environ.get("UDI_NOTIFIER_TICK_SECONDS", "5")), stop)


if __name__ == "__main__":
    main()
