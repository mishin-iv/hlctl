"""The key of a Reality server: a pair the apps check, and a short id."""

import secrets
from base64 import urlsafe_b64encode

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from pydantic import BaseModel, ConfigDict


class RealityKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    private_key: str
    public_key: str
    short_id: str


def _text(raw: bytes) -> str:
    return urlsafe_b64encode(raw).decode().rstrip("=")


def new_key() -> RealityKey:
    private = X25519PrivateKey.generate()
    return RealityKey(
        private_key=_text(private.private_bytes_raw()),
        public_key=_text(private.public_key().public_bytes_raw()),
        short_id=secrets.token_hex(8),
    )
