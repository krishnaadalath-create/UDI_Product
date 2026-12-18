import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text

from udi.platform.secrets_store import EncryptedDbSecrets, secrets_md


@pytest.fixture
def eng(tmp_path):
    e = create_engine(f"sqlite:///{(tmp_path / 's.db').as_posix()}")
    secrets_md.create_all(e)
    return e


def test_round_trip_is_encrypted_at_rest_and_shared_between_instances(eng):
    key = EncryptedDbSecrets.generate_key()
    EncryptedDbSecrets(eng, key).put("org/c/DEV", {"password": "S3CR3T-VALUE"})
    with eng.connect() as c:
        raw = c.execute(text("select ciphertext from secrets")).scalar()
    assert "S3CR3T-VALUE" not in raw and "password" not in raw
    assert EncryptedDbSecrets(eng, key).get("org/c/DEV") == {"password": "S3CR3T-VALUE"}  # a 'worker' reads it
    assert EncryptedDbSecrets(eng, key).get("missing") == {}


def test_wrong_key_fails_closed_and_put_overwrites(eng):
    EncryptedDbSecrets(eng, EncryptedDbSecrets.generate_key()).put("r", {"a": "1"})
    with pytest.raises(RuntimeError, match="cannot decrypt"):
        EncryptedDbSecrets(eng, EncryptedDbSecrets.generate_key()).get("r")
    s = EncryptedDbSecrets(eng, Fernet.generate_key())
    s.put("r", {"a": "1"}); s.put("r", {"b": "2"})
    assert s.get("r") == {"b": "2"}
    with pytest.raises(ValueError):
        EncryptedDbSecrets(eng, "not-a-key")
