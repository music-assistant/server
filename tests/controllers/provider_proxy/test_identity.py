"""The install's key and the assertions signed with it."""

from __future__ import annotations

import jwt

from music_assistant.controllers.provider_proxy.identity import (
    client_id,
    generate_key,
    key_from_text,
    key_to_text,
    public_jwk,
    sign_assertion,
)

# the Ed25519 example key of RFC 8037, appendix A
RFC_8037_D = "nWGxne_9WmC6hEr0kuwsxERJxWl7MmkZcDusAxyuf2A"


def test_rfc_8037_example() -> None:
    """The public key and the client id match the RFC's example key and thumbprint."""
    key = key_from_text(RFC_8037_D)
    assert public_jwk(key) == {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo",
    }
    assert client_id(key) == "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"


def test_stored_key_round_trip() -> None:
    """A stored key reads back as the same key."""
    key = generate_key()
    assert client_id(key_from_text(key_to_text(key))) == client_id(key)


def test_assertion() -> None:
    """The assertion is signed by the key, names the install and the proxy, and is unique."""
    key = generate_key()
    first = sign_assertion(key, "https://proxy.test")
    header = jwt.get_unverified_header(first)
    assert header["alg"] == "EdDSA"
    assert header["jwk"] == public_jwk(key)
    claims = jwt.decode(
        first, key.public_key(), algorithms=["EdDSA"], audience="https://proxy.test"
    )
    assert claims["iss"] == claims["sub"] == client_id(key)
    assert 0 < claims["exp"] - claims["iat"] <= 300
    second = jwt.decode(
        sign_assertion(key, "https://proxy.test"),
        key.public_key(),
        algorithms=["EdDSA"],
        audience="https://proxy.test",
    )
    assert second["jti"] != claims["jti"]
