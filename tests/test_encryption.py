import pytest
from cryptography.fernet import Fernet

from gsab import EncryptionError as PublicEncryptionError
from gsab.utils.encryption import EncryptionError, Encryptor


@pytest.fixture
def encryptor():
    return Encryptor(Fernet.generate_key().decode())


def test_encryption_error_is_public_api():
    assert PublicEncryptionError is EncryptionError


@pytest.mark.parametrize("value", ["", "Hello World", "!@#$%^&*()\n\t", "🌟💫✨", "x" * 100000])
def test_encryption_round_trips_empty_unicode_special_and_large_values(encryptor, value):
    assert encryptor.decrypt(encryptor.encrypt(value)) == value


@pytest.mark.parametrize(
    "operation",
    [
        lambda encryptor: encryptor.decrypt("invalid_data"),
        lambda encryptor: encryptor.encrypt(None),
        lambda encryptor: encryptor.decrypt("not-base64-encoded=="),
    ],
)
def test_encryption_failures_raise_public_error(encryptor, operation):
    with pytest.raises(EncryptionError):
        operation(encryptor)
