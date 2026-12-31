"""A software authenticator that answers a WebAuthn prompt the way a browser does."""

from __future__ import annotations

import hashlib
import json
import secrets
import struct
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fido2 import cbor
from fido2.utils import websafe_encode

# user present, user verified, backup eligible, backed up, holds credential data
CREATE_FLAGS = 0x5D
# the same without the credential data
GET_FLAGS = 0x1D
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
        self.user_handle: str | None = None  # base64url, set when the passkey is made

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
        self.user_handle = options["user"]["id"]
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

    def get(
        self,
        options: dict[str, Any],
        origin: str,
        *,
        rp_id: str | None = None,
        flags: int = GET_FLAGS,
        client_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Return the answer to the options of a sign-in, in its JSON form.

        :param options: The options of the server.
        :param origin: The origin of the page that shows the prompt.
        :param rp_id: The RP ID to sign, that of the options if omitted.
        :param flags: The flags of the authenticator data.
        :param client_data: Values that replace those of the client data.
        """
        auth_data = hashlib.sha256((rp_id or options["rpId"]).encode()).digest() + struct.pack(
            ">BI", flags, self.sign_count
        )
        signed = json.dumps(
            {
                "type": "webauthn.get",
                "challenge": options["challenge"],
                "origin": origin,
                "crossOrigin": False,
                **(client_data or {}),
            }
        ).encode()
        signature = self.key.sign(
            auth_data + hashlib.sha256(signed).digest(), ec.ECDSA(hashes.SHA256())
        )
        credential_id = websafe_encode(self.credential_id)
        return {
            "id": credential_id,
            "rawId": credential_id,
            "type": "public-key",
            "response": {
                "clientDataJSON": websafe_encode(signed),
                "authenticatorData": websafe_encode(auth_data),
                "signature": websafe_encode(signature),
                "userHandle": self.user_handle,
            },
            "clientExtensionResults": {},
        }
