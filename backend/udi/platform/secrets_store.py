"""Shared, encrypted-at-rest secrets provider (Fernet / AES-128-CBC + HMAC). Key comes from the environment
(UDI_SECRETS_KEY) - never from the database. Production deployments should prefer a Vault/KMS adapter that
implements the same two-method protocol; this one makes API + separate worker processes work out of the box."""
from __future__ import annotations

import json
import time

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Column, Engine, Float, MetaData, String, Table, Text, delete, insert, select

secrets_md = MetaData()
secrets_table = Table("secrets", secrets_md, Column("ref", String(300), primary_key=True),
                      Column("ciphertext", Text), Column("updated_at", Float))


class EncryptedDbSecrets:
    def __init__(self, engine: Engine, key: str | bytes):
        self.e, self.f = engine, Fernet(key)  # raises ValueError on a malformed key

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    def put(self, ref: str, values: dict[str, str]) -> None:
        token = self.f.encrypt(json.dumps(values).encode()).decode()
        with self.e.begin() as c:
            c.execute(delete(secrets_table).where(secrets_table.c.ref == ref))
            c.execute(insert(secrets_table).values(ref=ref, ciphertext=token, updated_at=time.time()))

    def delete(self, ref: str) -> None:
        with self.e.begin() as c:
            c.execute(delete(secrets_table).where(secrets_table.c.ref == ref))

    def get(self, ref: str) -> dict[str, str]:
        with self.e.begin() as c:
            row = c.execute(select(secrets_table.c.ciphertext).where(secrets_table.c.ref == ref)).first()
        if not row:
            return {}
        try:
            return json.loads(self.f.decrypt(row[0].encode()))
        except InvalidToken as e:  # wrong key / tampered row: fail closed, never return partial data
            raise RuntimeError(f"cannot decrypt secret '{ref}': wrong UDI_SECRETS_KEY or corrupted data") from e
