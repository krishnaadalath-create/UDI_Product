"""ASGI entrypoint: `uvicorn udi.api.main:app`.
Env: UDI_DATABASE_URL, UDI_JWT_SECRET (>=32 chars), UDI_SECRETS_KEY (Fernet key; generate with
`python -c "from udi.platform.secrets_store import EncryptedDbSecrets as E; print(E.generate_key())"`),
optional UDI_REDIS_URL (else the SQL queue is used). Workers: `python -m udi.worker` with the same env."""
import os


from udi.db import make_engine
from udi.api.app import Settings, create_app
from udi.platform.secrets_store import EncryptedDbSecrets
from udi.worker import build_queue
from udi.platform.licence import LicenceConfig

_engine = make_engine(os.environ["UDI_DATABASE_URL"])
app = create_app(Settings(
    database_url=os.environ["UDI_DATABASE_URL"], jwt_secret=os.environ["UDI_JWT_SECRET"],
    secrets=EncryptedDbSecrets(_engine, os.environ["UDI_SECRETS_KEY"]), queue=build_queue(_engine),
    inline_worker=os.environ.get("UDI_INLINE_WORKER") == "1", public_url=os.environ.get("UDI_PUBLIC_URL"),
    agent_signing_key=os.environ.get("UDI_AGENT_SIGNING_KEY"), licence=LicenceConfig.from_env(),
    # DEV ONLY. Production must leave these unset: they disable the SSRF protection for notification destinations.
    allow_private_destinations=os.environ.get("UDI_ALLOW_PRIVATE_DESTINATIONS") == "1",
    allow_http_destinations=os.environ.get("UDI_ALLOW_PRIVATE_DESTINATIONS") == "1"))
