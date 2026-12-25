"""The install's key with the provider proxy, and the signed requests made with it."""

from __future__ import annotations

import base64
import hashlib
import time
import uuid

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from .constants import ASSERTION_LIFETIME


def generate_key() -> Ed25519PrivateKey:
    """Return a new key for this install."""
    return Ed25519PrivateKey.generate()


def key_to_text(key: Ed25519PrivateKey) -> str:
    """
    Return the private key as text to store.

    :param key: The install's key.
    """
    return _b64url(key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))


def key_from_text(text: str) -> Ed25519PrivateKey:
    """
    Return the private key stored as text.

    :param text: The text key_to_text returned.
    :raises ValueError: The text holds no key.
    """
    padding = "=" * (-len(text) % 4)
    return Ed25519PrivateKey.from_private_bytes(base64.urlsafe_b64decode(f"{text}{padding}"))


def public_jwk(key: Ed25519PrivateKey) -> dict[str, str]:
    """
    Return the public half of the key as the JWK the proxy registers.

    :param key: The install's key.
    """
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return {"kty": "OKP", "crv": "Ed25519", "x": _b64url(raw)}


def client_id(key: Ed25519PrivateKey) -> str:
    """
    Return the proxy's name for this install: the RFC 7638 thumbprint of the public key.

    :param key: The install's key.
    """
    canonical = f'{{"crv":"Ed25519","kty":"OKP","x":"{public_jwk(key)["x"]}"}}'
    return _b64url(hashlib.sha256(canonical.encode()).digest())


def sign_assertion(key: Ed25519PrivateKey, audience: str) -> str:
    """
    Return a signed, short-lived proof of the key, which the proxy exchanges for a token.

    :param key: The install's key.
    :param audience: The proxy's base URL.
    """
    install = client_id(key)
    now = int(time.time())
    claims = {
        "iss": install,
        "sub": install,
        "aud": audience,
        "iat": now,
        "exp": now + ASSERTION_LIFETIME,
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(claims, key, algorithm="EdDSA", headers={"jwk": public_jwk(key)})


def _b64url(data: bytes) -> str:
    """Return unpadded base64url text."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
