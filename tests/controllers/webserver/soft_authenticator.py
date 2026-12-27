"""A software authenticator that answers a WebAuthn prompt the way a browser does."""

from __future__ import annotations

import hashlib
import json
import secrets
import struct
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec
from fido2 import cbor
from fido2.utils import websafe_encode

# user present, user verified, backup eligible, backed up, holds credential data
CREATE_FLAGS = 0x5D
USER_VERIFIED = 0x04


class SoftAuthenticator:
    """An authenticator with one passkey."""

    def __init__(self, sign_count: int = 0) -> None:
        """
        Initialize the authenticator with a new key.

        :param sign_count: The value of its signature counter.
        """
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(16)
        self.sign_count = sign_count

    def create(
        self,
        options: dict[str, Any],
        origin: str,
        *,
        rp_id: str | None = None,
        flags: int = CREATE_FLAGS,
        client_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Return the answer to the options of a registration, in its JSON form.

        :param options: The options of the server.
        :param origin: The origin of the page that shows the prompt.
        :param rp_id: The RP ID to sign, that of the options if omitted.
        :param flags: The flags of the authenticator data.
        :param client_data: Values that replace those of the client data.
        """
        numbers = self.key.public_key().public_numbers()
        public_key = {
            1: 2,
            3: -7,
            -1: 1,
            -2: numbers.x.to_bytes(32, "big"),
            -3: numbers.y.to_bytes(32, "big"),
        }
        auth_data = (
            hashlib.sha256((rp_id or options["rp"]["id"]).encode()).digest()
            + struct.pack(">BI", flags, self.sign_count)
            + bytes(16)
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + cbor.encode(public_key)
        )
        signed = {
            "type": "webauthn.create",
            "challenge": options["challenge"],
            "origin": origin,
            "crossOrigin": False,
            **(client_data or {}),
        }
        credential_id = websafe_encode(self.credential_id)
        return {
            "id": credential_id,
            "rawId": credential_id,
            "type": "public-key",
            "response": {
                "clientDataJSON": websafe_encode(json.dumps(signed).encode()),
                "attestationObject": websafe_encode(
                    cbor.encode({"fmt": "none", "attStmt": {}, "authData": auth_data})
                ),
                "transports": ["internal", "hybrid"],
            },
            "clientExtensionResults": {},
        }
