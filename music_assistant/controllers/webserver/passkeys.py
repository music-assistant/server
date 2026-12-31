"""The passkeys of users: where they work, how they are added and used, and their management."""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from ipaddress import ip_address
from sqlite3 import IntegrityError
from typing import TYPE_CHECKING, Any, Final

from fido2.server import Fido2Server, reject_cross_origin
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    AttestationConveyancePreference,
    AttestedCredentialData,
    AuthenticationResponse,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialType,
    PublicKeyCredentialUserEntity,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from music_assistant_models.auth import PasskeyInfo
from music_assistant_models.enums import EventType
from music_assistant_models.errors import (
    AuthenticationFailed,
    InsufficientPermissions,
    InvalidDataError,
    RateLimited,
)
from yarl import URL

from music_assistant.constants import APP_MA_HOST
from music_assistant.controllers.webserver.helpers.login_flow import AuthTransport
from music_assistant.controllers.webserver.identities import (
    can_have_identities,
    user_disabled_error,
)
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.json import json_dumps, json_loads

if TYPE_CHECKING:
    from collections.abc import Mapping

    from music_assistant_models.auth import User

    from music_assistant.controllers.webserver.auth import AuthenticationManager

# Seconds a browser prompt may take, and how many may be open at once: anyone can start a
# sign-in, so those have a limit of their own next to that of the prompts that add a passkey
CHALLENGE_TTL: Final = 300
MAX_CHALLENGES: Final = 100
PASSKEY_NAME_MAX_LENGTH: Final = 64
DEFAULT_PASSKEY_NAME: Final = "Passkey"
# The page of the remote app that signs in with a passkey for the mobile app
APP_SIGN_IN_PAGE_URL: Final = f"{APP_MA_HOST}/auth/passkey/"
# The code that page returns: the base64url values of the answer of the browser, joined by dots
APP_SIGN_IN_CODE_RE: Final = re.compile(
    r"(?P<id>[\w-]+)\.(?P<clientDataJSON>[\w-]+)\.(?P<authenticatorData>[\w-]+)"
    r"\.(?P<signature>[\w-]+)\.(?P<userHandle>[\w-]+)",
    re.ASCII,
)


@dataclass(frozen=True)
class _RelyingParty:
    """An address that passkeys work on."""

    rp_id: str  # the host name
    origin: str  # what a browser on that address signs


@dataclass(frozen=True)
class _Challenge:
    """A browser prompt that was started and waits for its answer."""

    relying_party: _RelyingParty
    state: dict[str, Any]  # what the library needs to verify the answer
    user_id: str | None  # the user who adds a passkey, None for a sign-in
    expires_at: float  # monotonic


_REMOTE_APP: Final = _RelyingParty(APP_MA_HOST.removeprefix("https://"), APP_MA_HOST)


class PasskeyManager:
    """Stores the passkeys of users and runs the browser prompts that add and use them."""

    def __init__(self, auth: AuthenticationManager) -> None:
        """
        Initialize the passkey manager.

        :param auth: The authentication manager that holds the users and the database.
        """
        self._auth = auth
        self._challenges: dict[str, _Challenge] = {}

    def get_rp_id(self, transport: AuthTransport) -> str | None:
        """
        Return the host name that passkeys work on over a connection, None when they do not.

        :param transport: How the client reaches the server.
        """
        relying_party = self._get_relying_party(transport)
        return relying_party.rp_id if relying_party else None

    def get_addresses(self) -> list[str]:
        """Return the addresses that passkeys of this server work on right now, as origins."""
        return [relying_party.origin for relying_party in self._get_usable_relying_parties()]

    def get_sign_in_page_url(self, transport: AuthTransport) -> str | None:
        """
        Return the URL of the page of this server that signs in with a passkey.

        :param transport: How the client that opens it reaches the server.
        :return: The URL on the External URL, None when passkeys do not work there or the client
            has no direct connection.
        """
        if transport is not AuthTransport.DIRECT or not self._get_external_relying_party():
            return None
        return f"{self._auth.webserver.external_url}/auth/passkey"

    async def is_sign_in_offered(self, transport: AuthTransport) -> bool:
        """
        Return whether any enabled user has a passkey that works over a connection.

        :param transport: How the client reaches the server.
        """
        rp_id = self.get_rp_id(transport)
        return rp_id is not None and bool(
            await self._auth.database.get_count_from_query(
                "SELECT 1 FROM webauthn_credentials AS passkey "
                "JOIN users ON users.user_id = passkey.user_id "
                "WHERE passkey.rp_id = :rp_id AND users.enabled = 1",
                {"rp_id": rp_id},
            )
        )

    async def get_usable_user_ids(self, user_id: str | None = None) -> set[str]:
        """
        Return the IDs of the users who can sign in with a passkey right now.

        :param user_id: Only look at the user with this ID, None for all users.
        """
        rows = await self._auth.database.get_rows(
            "webauthn_credentials", {"user_id": user_id} if user_id else None, limit=0
        )
        usable_rp_ids = self._get_usable_rp_ids()
        return {row["user_id"] for row in rows if row["rp_id"] in usable_rp_ids}

    async def start_registration(self, user: User, transport: AuthTransport) -> dict[str, Any]:
        """
        Start adding a passkey to a user.

        :param user: The user.
        :param transport: How the client of the user reaches the server.
        :return: The challenge_id to finish with, and the options for the browser.
        :raises InsufficientPermissions: If the user can not add a passkey.
        :raises InvalidDataError: If passkeys do not work over the connection.
        :raises RateLimited: If too many browser prompts are open.
        """
        if not can_have_identities(user):
            raise InsufficientPermissions("This user can not add a passkey")
        relying_party = self._require_relying_party(transport)
        rows = await self._auth.database.get_rows(
            "webauthn_credentials", {"user_id": user.user_id, "rp_id": relying_party.rp_id}
        )
        # the server name tells the servers apart that share the address of the remote app
        account_name = f"{user.username} @ {self._auth.webserver.server_name}"
        options, state = _get_fido2_server(relying_party).register_begin(
            PublicKeyCredentialUserEntity(
                id=user.user_id.encode(), name=account_name, display_name=account_name
            ),
            credentials=[
                PublicKeyCredentialDescriptor(
                    type=PublicKeyCredentialType.PUBLIC_KEY,
                    id=websafe_decode(row["credential_id"]),
                    transports=json_loads(row["transports"]),
                )
                for row in rows
            ],
            resident_key_requirement=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        challenge_id = self._add_challenge(relying_party, state, user.user_id)
        return {"challenge_id": challenge_id, "options": dict(options)["publicKey"]}

    async def finish_registration(
        self, user: User, challenge_id: str, credential: dict[str, Any], name: str | None = None
    ) -> PasskeyInfo:
        """
        Verify what the browser returned and add the passkey to the user.

        Any attempt with a valid name uses the challenge up.

        :param user: The user who started it.
        :param challenge_id: The challenge_id that start_registration returned.
        :param credential: The answer of the browser, in its JSON form.
        :param name: The name of the passkey, None for a default one.
        :raises InvalidDataError: If the name is not valid or the passkey can not be added.
        """
        name = _validate_name(DEFAULT_PASSKEY_NAME if name is None else name)
        challenge = self._pop_challenge(challenge_id)
        if not challenge or challenge.user_id != user.user_id:
            self._auth.logger.warning(
                "Passkey of user '%s' refused: its challenge is unknown, used or expired",
                user.username,
            )
            raise _registration_failed_error()
        try:
            # takes well under a millisecond, so it does not need a thread
            auth_data = _get_fido2_server(challenge.relying_party).register_complete(
                challenge.state, credential
            )
            passkey = auth_data.credential_data
            assert passkey is not None  # the verification fails without it
            given_transports = credential["response"].get("transports") or []
            transports = [one.value for one in AuthenticatorTransport if one in given_transports]
        except Exception as err:
            # the library parses the answer without checking its shape first, so malformed
            # input can raise about anything
            self._auth.logger.warning("Passkey of user '%s' refused: %s", user.username, err)
            raise _registration_failed_error() from err
        row = {
            "credential_id": websafe_encode(passkey.credential_id),
            "user_id": user.user_id,
            "rp_id": challenge.relying_party.rp_id,
            "public_key": bytes(passkey),
            "sign_count": auth_data.counter,
            "transports": json_dumps(transports),
            "name": name,
            "created_at": utc().isoformat(),
            "last_used_at": None,
        }
        try:
            await self._auth.database.insert("webauthn_credentials", row)
        except IntegrityError as err:
            self._auth.logger.warning(
                "Passkey of user '%s' refused: it is already stored", user.username
            )
            raise _registration_failed_error() from err
        self._auth.logger.info("Passkey added to user '%s'", user.username)
        self._signal_sign_in_methods_updated()
        return self._passkey_from_row(row)

    def start_sign_in(self, transport: AuthTransport) -> dict[str, Any]:
        """
        Start a sign-in with a passkey of any user.

        Over Remote Access the browser has to sign the challenge that get_remote_challenge
        returns, not the one in the options.

        :param transport: How the client reaches the server.
        :return: The challenge_id to finish with, and the options for the browser.
        :raises InvalidDataError: If passkeys do not work over the connection.
        :raises RateLimited: If too many browser prompts are open.
        """
        relying_party = self._require_relying_party(transport)
        options, state = _get_fido2_server(relying_party).authenticate_begin(
            user_verification=UserVerificationRequirement.REQUIRED
        )
        if transport is AuthTransport.REMOTE:
            signed_challenge = get_remote_challenge(
                websafe_decode(state["challenge"]), self._auth.webserver.remote_access.remote_id
            )
            state = {**state, "challenge": websafe_encode(signed_challenge)}
        challenge_id = self._add_challenge(relying_party, state, None)
        return {"challenge_id": challenge_id, "options": dict(options)["publicKey"]}

    async def finish_sign_in(self, challenge_id: str, credential: dict[str, Any]) -> User:
        """
        Verify what the browser returned and return the user whose passkey signed it.

        Any attempt uses the challenge up.

        :param challenge_id: The challenge_id that start_sign_in returned.
        :param credential: The answer of the browser, in its JSON form.
        :raises AuthenticationFailed: If the passkey does not sign a user in.
        """
        challenge = self._pop_challenge(challenge_id)
        if not challenge or challenge.user_id is not None:
            raise self._refuse_sign_in("its challenge is unknown, used or expired")
        try:
            answer = AuthenticationResponse.from_dict(credential)
        except Exception as err:
            # malformed input can raise about anything, as at a registration
            raise self._refuse_sign_in(err) from err
        row = await self._auth.database.get_row(
            "webauthn_credentials",
            {"credential_id": answer.id, "rp_id": challenge.relying_party.rp_id},
        )
        if not row:
            raise self._refuse_sign_in("it is not known for this address")
        try:
            # takes well under a millisecond, so it does not need a thread
            _get_fido2_server(challenge.relying_party).authenticate_complete(
                challenge.state, [AttestedCredentialData(row["public_key"])], answer
            )
        except Exception as err:
            raise self._refuse_sign_in(err) from err
        if answer.response.user_handle != row["user_id"].encode():
            raise self._refuse_sign_in("it does not name the user it belongs to")
        # an authenticator without a counter, as for passkeys that sync, always returns 0
        sign_count = answer.response.authenticator_data.counter
        if (sign_count or row["sign_count"]) and sign_count <= row["sign_count"]:
            raise self._refuse_sign_in("its signature counter did not go up")
        user = await self._auth.get_user(row["user_id"], include_disabled=True)
        if not user:
            raise self._refuse_sign_in("its user does not exist")
        if not user.enabled:
            raise user_disabled_error()
        await self._auth.database.update(
            "webauthn_credentials",
            {"credential_id": row["credential_id"]},
            {"sign_count": sign_count, "last_used_at": utc().isoformat()},
        )
        return user

    async def finish_app_sign_in(self, challenge_id: str, code: str) -> User:
        """
        Verify the code the mobile app got from the page of the remote app and return its user.

        :param challenge_id: The challenge_id that start_sign_in returned.
        :param code: The credential ID, client data, authenticator data, signature and user
            handle, each in base64url and joined by dots.
        :raises AuthenticationFailed: If the passkey does not sign a user in.
        """
        match = APP_SIGN_IN_CODE_RE.fullmatch(code)
        if not match:
            raise self._refuse_sign_in("the code of the app is malformed")
        response = match.groupdict()
        credential_id = response.pop("id")
        return await self.finish_sign_in(
            challenge_id, {"id": credential_id, "rawId": credential_id, "response": response}
        )

    async def list_passkeys(self, user_id: str) -> list[PasskeyInfo]:
        """
        Return the passkeys of a user, oldest first.

        :param user_id: The user ID.
        """
        rows = await self._auth.database.get_rows(
            "webauthn_credentials", {"user_id": user_id}, order_by="created_at"
        )
        return [self._passkey_from_row(row) for row in rows]

    async def rename_passkey(self, user_id: str, credential_id: str, name: str) -> None:
        """
        Give a passkey of a user another name.

        :param user_id: The ID of the user that has the passkey.
        :param credential_id: The ID of the passkey.
        :param name: The new name.
        :raises InvalidDataError: If the name is not valid or the user has no such passkey.
        """
        name = _validate_name(name)
        await self._ensure_has_passkey(user_id, credential_id)
        await self._auth.database.update(
            "webauthn_credentials", {"credential_id": credential_id}, {"name": name}
        )

    async def delete_passkey(self, user_id: str, credential_id: str, *, keep_last: bool) -> None:
        """
        Remove a passkey from a user, so it no longer signs that user in.

        :param user_id: The ID of the user that has the passkey.
        :param credential_id: The ID of the passkey.
        :param keep_last: Refuse to remove the last way the user has to sign in.
        :raises InvalidDataError: If the user has no such passkey, or it is the last way in.
        """
        async with self._auth.identities.lock:
            await self._ensure_has_passkey(user_id, credential_id)
            if keep_last:
                await self._auth.identities.ensure_other_way_in(user_id, credential_id)
            await self._auth.database.delete(
                "webauthn_credentials", {"credential_id": credential_id}
            )
        self._signal_sign_in_methods_updated()

    def _signal_sign_in_methods_updated(self) -> None:
        """Tell the clients that a passkey may have changed the ways to sign in."""
        self._auth.mass.signal_event(EventType.AUTH_SIGNIN_METHODS_UPDATED)

    def _get_relying_party(self, transport: AuthTransport) -> _RelyingParty | None:
        """
        Return the address that passkeys work on over a connection, if any.

        :param transport: How the client reaches the server.
        """
        if transport is AuthTransport.REMOTE:
            return _REMOTE_APP
        if transport is AuthTransport.DIRECT:
            return self._get_external_relying_party()
        return None

    def _require_relying_party(self, transport: AuthTransport) -> _RelyingParty:
        """
        Return the address that passkeys work on over a connection.

        :param transport: How the client reaches the server.
        :raises InvalidDataError: If passkeys do not work over the connection.
        """
        relying_party = self._get_relying_party(transport)
        if not relying_party:
            raise InvalidDataError(
                "Passkeys need an External URL with https and a domain name, or the remote app",
                translation_key="passkey_requires_public_url",
            )
        return relying_party

    def _get_external_relying_party(self) -> _RelyingParty | None:
        """Return the address of the External URL, None when passkeys can not work on it."""
        url = URL(self._auth.webserver.external_url or "")
        # the host as a browser writes it: an international name in its ASCII form
        host = url.raw_host
        if url.scheme != "https" or not host or _is_ip_address(host):
            return None
        # the origin leaves the default port out, as a browser does
        return _RelyingParty(host, str(url.origin()))

    def _get_usable_relying_parties(self) -> list[_RelyingParty]:
        """Return the addresses that a user can sign in on with a passkey right now."""
        usable = []
        if external := self._get_external_relying_party():
            usable.append(external)
        if self._auth.webserver.remote_access.is_enabled:
            usable.append(_REMOTE_APP)
        return usable

    def _get_usable_rp_ids(self) -> set[str]:
        """Return the host names that a user can sign in on with a passkey right now."""
        return {relying_party.rp_id for relying_party in self._get_usable_relying_parties()}

    def _add_challenge(
        self, relying_party: _RelyingParty, state: dict[str, Any], user_id: str | None
    ) -> str:
        """
        Keep a challenge until the browser answers it and return its id.

        :param relying_party: The address the browser is on.
        :param state: What the library needs to verify the answer.
        :param user_id: The ID of the user who adds a passkey, None for a sign-in.
        :raises RateLimited: If too many challenges of the same kind are open.
        """
        now = time.monotonic()
        for expired in [key for key, one in self._challenges.items() if one.expires_at <= now]:
            del self._challenges[expired]
        is_sign_in = user_id is None
        same_kind = sum((one.user_id is None) == is_sign_in for one in self._challenges.values())
        if same_kind >= MAX_CHALLENGES:
            raise RateLimited("Too many passkey prompts are open")
        challenge_id = secrets.token_urlsafe(32)
        self._challenges[challenge_id] = _Challenge(
            relying_party, state, user_id, expires_at=now + CHALLENGE_TTL
        )
        return challenge_id

    def _pop_challenge(self, challenge_id: str) -> _Challenge | None:
        """
        Remove a challenge and return it, unless it is unknown or expired.

        :param challenge_id: The id of the challenge.
        """
        challenge = self._challenges.pop(challenge_id, None)
        if challenge is None or challenge.expires_at <= time.monotonic():
            return None
        return challenge

    def _refuse_sign_in(self, reason: object) -> AuthenticationFailed:
        """
        Log why a sign-in is refused and return the error, which is the same for every reason.

        :param reason: The reason, for the log.
        """
        self._auth.logger.warning("Sign-in with a passkey refused: %s", reason)
        return AuthenticationFailed(
            "This passkey does not belong to an account on this server, or it could not be "
            "verified. Choose another one, or sign in another way.",
            translation_key="passkey_sign_in_failed",
        )

    async def _ensure_has_passkey(self, user_id: str, credential_id: str) -> None:
        """
        Raise when a user does not have a passkey.

        :param user_id: The user ID.
        :param credential_id: The ID of the passkey.
        :raises InvalidDataError: If the user has no such passkey.
        """
        if not await self._auth.database.get_row(
            "webauthn_credentials", {"credential_id": credential_id, "user_id": user_id}
        ):
            raise InvalidDataError(
                "The user does not have this passkey", translation_key="passkey_not_found"
            )

    def _passkey_from_row(self, row: Mapping[str, Any]) -> PasskeyInfo:
        """
        Return a passkey as clients get it, without its key.

        :param row: The webauthn_credentials row.
        """
        last_used_at = row["last_used_at"]
        return PasskeyInfo(
            credential_id=row["credential_id"],
            user_id=row["user_id"],
            rp_id=row["rp_id"],
            name=row["name"],
            usable=row["rp_id"] in self._get_usable_rp_ids(),
            created_at=datetime.fromisoformat(row["created_at"]),
            last_used_at=datetime.fromisoformat(last_used_at) if last_used_at else None,
        )


def get_remote_challenge(challenge: bytes, remote_id: str) -> bytes:
    """
    Return the challenge that a browser signs to sign in over Remote Access.

    :param challenge: The challenge in the options, decoded from base64url.
    :param remote_id: The Remote ID of the server that the client connected to.
    """
    return hashlib.sha256(challenge + remote_id.encode("ascii")).digest()


def _get_fido2_server(relying_party: _RelyingParty) -> Fido2Server:
    """
    Return the library's side of a browser prompt on an address.

    :param relying_party: The address the browser is on.
    """
    return Fido2Server(
        PublicKeyCredentialRpEntity(id=relying_party.rp_id, name="Music Assistant"),
        attestation=AttestationConveyancePreference.NONE,
        verify_origin=lambda origin: origin == relying_party.origin,
        verify_top_origin=reject_cross_origin,
        timeout=CHALLENGE_TTL * 1000,
    )


def _validate_name(name: str) -> str:
    """
    Return the name of a passkey without surrounding whitespace.

    :param name: The name as given.
    :raises InvalidDataError: If the name is empty or too long.
    """
    name = name.strip()
    if not name or len(name) > PASSKEY_NAME_MAX_LENGTH:
        raise InvalidDataError(
            f"A passkey name must be between 1 and {PASSKEY_NAME_MAX_LENGTH} characters long",
            translation_key="passkey_name_invalid",
            translation_args=[PASSKEY_NAME_MAX_LENGTH],
        )
    return name


def _is_ip_address(host: str) -> bool:
    """
    Return whether a host is an IP address.

    :param host: The host of a URL.
    """
    try:
        ip_address(host)
    except ValueError:
        return False
    return True


def _registration_failed_error() -> InvalidDataError:
    """Return the error that refuses a new passkey, whatever the reason."""
    return InvalidDataError(
        "The passkey could not be added", translation_key="passkey_registration_failed"
    )
