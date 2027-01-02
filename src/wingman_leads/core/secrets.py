"""Encrypting the secrets kept in the database (BW-120), with `WINGMAN_SECRETS_KEY`.

Fernet (AES-128-CBC with an HMAC): a database read without the key gives nothing, and a changed
value is refused rather than decrypted to something else. Changing the key makes what was stored
with the old one unreadable; there is no rotation yet.
"""

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

# A secret this long can show its last four characters and stay unguessable.
_HINTED = 20


class SecretsKeyError(Exception):
    """Stored secrets can't be read: the message says what to set, and never holds a value."""


NO_KEY = (
    "Secrets are stored in the database but WINGMAN_SECRETS_KEY is not set, so Wingman can't "
    "read them. Set it to the key they were saved with."
)
WRONG_KEY = (
    "WINGMAN_SECRETS_KEY is not the key the stored secrets were saved with, so Wingman can't "
    "read them. Set it back to that key."
)


class SecretBox:
    def __init__(self, key: SecretStr | None):
        self._fernet = Fernet(key.get_secret_value()) if key is not None else None

    @property
    def has_key(self) -> bool:
        return self._fernet is not None

    def seal(self, text: str) -> str:
        if self._fernet is None:
            raise SecretsKeyError("WINGMAN_SECRETS_KEY is not set, so no secret can be stored.")
        return self._fernet.encrypt(text.encode()).decode()

    def open(self, sealed: str) -> str:
        if self._fernet is None:
            raise SecretsKeyError(NO_KEY)
        try:
            return self._fernet.decrypt(sealed.encode()).decode()
        except InvalidToken:
            raise SecretsKeyError(WRONG_KEY) from None


def hint(text: str) -> str:
    """What may be shown of a secret: its last four characters when it is long, else only that
    it is set."""
    return f"…{text[-4:]}" if len(text) >= _HINTED else "set"
