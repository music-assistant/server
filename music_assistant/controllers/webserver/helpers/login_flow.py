"""Shared building blocks of the redirect based sign-in flow."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from music_assistant_models.errors import MusicAssistantError, RateLimited

from music_assistant.helpers.pkce import pkce_challenge
from music_assistant.helpers.redirect_validation import NATIVE_APP_SCHEME

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Mapping

    from music_assistant_models.auth import AuthProviderType

# Seconds a sign-in may take, and how many may be pending at once
PENDING_LOGIN_TTL: Final = 600
MAX_PENDING_LOGINS: Final = 100
# Seconds a one-time code of a verified sign-in stays valid, and how many may be open at once
AUTHORIZATION_CODE_TTL: Final = 300
MAX_AUTHORIZATION_CODES: Final = 100
# base64url (unpadded) SHA-256 digest, the only code challenge form accepted
PKCE_CHALLENGE_RE: Final = re.compile(r"[A-Za-z0-9_-]{43}")
# a PKCE code verifier (RFC 7636: 43 to 128 unreserved characters)
PKCE_VERIFIER_RE: Final = re.compile(r"[A-Za-z0-9._~-]{43,128}")
# an authorization code (RFC 6749 A.11: printable ASCII), long enough for the ones that hold
# the whole sign-in
AUTH_CODE_RE: Final = re.compile(r"[\x20-\x7e]{1,4096}")
# the characters of the codes a user reads or types: no I, O, 0 or 1 for readability
SHORT_CODE_CHARSET: Final = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

type RedirectTarget = Literal["server", "app"]
# login signs a user in, link adds the identity to the user who started the sign-in and test
# hands the identity to the setup flow that started it
type LoginPurpose = Literal["login", "link", "test"]


class AuthTransport(StrEnum):
    """How a client reaches the server."""

    DIRECT = "direct"  # browser or app talks to the server over HTTP(S)
    REMOTE = "remote"  # remote app over the WebRTC data channel
    INGRESS = "ingress"  # Home Assistant ingress (already signed in)


@dataclass
class PendingLogin:
    """A sign-in that was started and waits for the browser to return."""

    state: str  # "w.<token>" (web) or "n.<token>" (native app)
    provider_id: str  # empty for a test, which a setup flow starts before its provider exists
    transport: AuthTransport
    redirect_uri: str  # exactly what was sent to the identity provider
    redirect_target: RedirectTarget
    expires_at: float  # monotonic
    idp_code_verifier: str
    purpose: LoginPurpose = "login"
    link_user_id: str | None = None  # purpose link: the user who started it
    nonce: str | None = None
    return_url: str | None = None
    client_code_challenge: str | None = None  # S256 only
    from_sign_in_page: bool = False  # started on the sign-in page of the server (/login)
    passkey_challenge_id: str | None = None  # the challenge that the code of the app answers

    @property
    def uses_one_time_code(self) -> bool:
        """Return whether the callback of the server hands the client a one-time code."""
        return self.redirect_target == "server" and self.client_code_challenge is not None


@dataclass
class ExternalIdentity:
    """A verified identity that an auth provider returns at the end of a sign-in."""

    provider_type: AuthProviderType
    issuer: str
    subject: str
    email: str | None = None
    email_verified: bool = False
    username: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None  # https only
    groups: list[str] = field(default_factory=list)
    claims: dict[str, Any] = field(default_factory=dict)  # snapshot, size-capped


@dataclass
class AuthorizationCode:
    """A verified sign-in, waiting for its client to exchange the one-time code."""

    pending: PendingLogin
    # who signed in: the identity an auth provider returned, or the user_id of the user whose
    # passkey the server itself verified
    signed_in: ExternalIdentity | str
    expires_at: float  # monotonic


class SignInAuthorizer(Protocol):
    """What sends the browser to an identity provider and verifies what it returns with."""

    async def build_authorization_url(self, pending: PendingLogin) -> str:
        """
        Return the URL of the identity provider that the browser opens to sign in.

        :param pending: The sign-in that was started.
        """

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> ExternalIdentity:
        """
        Turn the parameters the browser returned with into a verified identity.

        :param pending: The sign-in the browser returned for.
        :param params: The query parameters of the callback request.
        :raises LoginFlowError: If the sign-in cannot be completed.
        """


@dataclass
class SignInTest:
    """A sign-in that a setup flow started to see what an identity provider returns."""

    authorization_url: str
    state: str
    # resolves when the browser returns, with a LoginFlowError when the sign-in failed
    identity: asyncio.Future[ExternalIdentity]


class LoginFlowError(MusicAssistantError):
    """A sign-in that cannot be completed, with a translation key that tells the user why."""

    def __init__(self, translation_key: str, message: str | None = None) -> None:
        """
        Initialize the error.

        :param translation_key: The translation key of the reason shown to the user.
        :param message: The reason in English, which a client without the translation shows
            to the user; the translation key if omitted. Details belong in the log.
        """
        super().__init__(message or translation_key, translation_key=translation_key)


class Expiring(Protocol):
    """Something that is of use until a moment on the monotonic clock."""

    expires_at: float


class ExpiringStore[EntryT: Expiring]:
    """In-memory store of a limited number of entries that expire."""

    def __init__(self, max_entries: int, full_message: str) -> None:
        """
        Initialize an empty store.

        :param max_entries: How many entries it holds at most.
        :param full_message: The message of the error for an entry it has no room for.
        """
        self._entries: dict[str, EntryT] = {}
        self._max_entries = max_entries
        self._full_message = full_message

    def add(self, key: str, entry: EntryT) -> None:
        """
        Store an entry.

        :param key: The key of the entry.
        :param entry: The entry.
        :raises RateLimited: If the store is full.
        """
        now = time.monotonic()
        # anyone can start a sign-in without logging in, so abandoned ones expire and new
        # ones are refused while the limit is reached, keeping the pending ones valid
        self.remove_where(lambda stored: stored.expires_at <= now)
        if len(self._entries) >= self._max_entries:
            raise RateLimited(self._full_message)
        self._entries[key] = entry

    def get(self, key: str) -> EntryT | None:
        """
        Return an entry and keep it, None when it is unknown or expired.

        :param key: The key of the entry.
        """
        entry = self._entries.get(key)
        return entry if entry and entry.expires_at > time.monotonic() else None

    def pop(self, key: str) -> EntryT | None:
        """
        Remove an entry and return it, None when it is unknown or expired.

        :param key: The key of the entry.
        """
        entry = self.get(key)
        self._entries.pop(key, None)
        return entry

    def remove_where(self, matches: Callable[[EntryT], bool]) -> None:
        """
        Remove the entries that match.

        :param matches: Returns whether an entry has to go.
        """
        for key in [key for key, entry in self._entries.items() if matches(entry)]:
            del self._entries[key]


class PendingLoginStore:
    """In-memory store of the pending sign-ins, each usable once."""

    def __init__(self) -> None:
        """Initialize an empty store."""
        self._pending: ExpiringStore[PendingLogin] = ExpiringStore(
            MAX_PENDING_LOGINS, "Too many sign-ins are pending"
        )

    def start(  # noqa: PLR0913
        self,
        provider_id: str,
        transport: AuthTransport,
        redirect_uri: str,
        idp_code_verifier: str,
        *,
        purpose: LoginPurpose = "login",
        link_user_id: str | None = None,
        redirect_target: RedirectTarget = "server",
        nonce: str | None = None,
        return_url: str | None = None,
        client_code_challenge: str | None = None,
        from_sign_in_page: bool = False,
    ) -> PendingLogin:
        """
        Start a sign-in and return it, with a new state.

        :param provider_id: The id of the login provider the sign-in is for.
        :param transport: How the client that starts the sign-in reaches the server.
        :param redirect_uri: The callback URL sent to the identity provider.
        :param idp_code_verifier: The PKCE code verifier for the identity provider.
        :param purpose: What the sign-in is for.
        :param link_user_id: The id of the user a sign-in with purpose link is for.
        :param redirect_target: Whether the browser returns to the server or the remote app.
        :param nonce: The nonce the identity provider must return, if the provider uses one.
        :param return_url: The validated URL the client returns to after signing in.
        :param client_code_challenge: The client's PKCE S256 code challenge, if any.
        :param from_sign_in_page: Whether it is started on the sign-in page of the server.
        :raises RateLimited: If too many sign-ins are pending.
        """
        prefix = "n" if return_url and return_url.startswith(NATIVE_APP_SCHEME) else "w"
        pending = PendingLogin(
            state=f"{prefix}.{secrets.token_urlsafe(32)}",
            provider_id=provider_id,
            transport=transport,
            redirect_uri=redirect_uri,
            redirect_target=redirect_target,
            expires_at=time.monotonic() + PENDING_LOGIN_TTL,
            idp_code_verifier=idp_code_verifier,
            purpose=purpose,
            link_user_id=link_user_id,
            nonce=nonce,
            return_url=return_url,
            client_code_challenge=client_code_challenge,
            from_sign_in_page=from_sign_in_page,
        )
        self._pending.add(pending.state, pending)
        return pending

    def get(self, state: str) -> PendingLogin | None:
        """
        Return a pending sign-in and keep it, None when it is unknown or expired.

        :param state: The state of the sign-in.
        """
        return self._pending.get(state)

    def pop(self, state: str) -> PendingLogin | None:
        """
        Remove a pending sign-in and return it, unless it is unknown or expired.

        :param state: The state of the sign-in.
        """
        return self._pending.pop(state)

    def drop_provider(self, provider_id: str) -> None:
        """
        Remove the pending sign-ins of a login provider.

        :param provider_id: The id of the login provider.
        """
        self._pending.remove_where(lambda pending: pending.provider_id == provider_id)


class AuthorizationCodeStore:
    """In-memory store of the one-time codes of verified sign-ins, each usable once."""

    def __init__(self) -> None:
        """Initialize an empty store."""
        self._codes: ExpiringStore[AuthorizationCode] = ExpiringStore(
            MAX_AUTHORIZATION_CODES, "Too many sign-ins are waiting to be completed"
        )

    def issue(self, pending: PendingLogin, signed_in: ExternalIdentity | str) -> str:
        """
        Issue a one-time code for a verified sign-in and return it.

        :param pending: The sign-in the code is for, started with a client code challenge.
        :param signed_in: The identity that was verified for the sign-in, or the user_id of the
            user when that is known already.
        :raises RateLimited: If too many codes are open.
        """
        code = secrets.token_urlsafe(32)
        entry = AuthorizationCode(
            pending=pending,
            signed_in=signed_in,
            expires_at=time.monotonic() + AUTHORIZATION_CODE_TTL,
        )
        self._codes.add(hash_code(code), entry)
        return code

    def redeem(self, code: str, state: str, code_verifier: str) -> AuthorizationCode | None:
        """
        Use up a one-time code and return its sign-in, if the state and verifier match.

        Any attempt uses the code up, also one with the wrong state or verifier.

        :param code: The one-time code.
        :param state: The state the client presents with the code.
        :param code_verifier: The client's PKCE code verifier.
        :return: The sign-in of the code, or None when the code is unknown, expired or does
            not match the state or verifier.
        """
        entry = self._codes.pop(hash_code(code))
        if entry is None:
            return None
        if not hmac.compare_digest(entry.pending.state.encode(), state.encode()):
            return None
        code_challenge = entry.pending.client_code_challenge
        if not code_challenge or not verify_pkce(code_verifier, code_challenge):
            return None
        return entry

    def drop_provider(self, provider_id: str) -> None:
        """
        Remove the open codes of the sign-ins of a login provider.

        :param provider_id: The id of the login provider.
        """
        self._codes.remove_where(lambda entry: entry.pending.provider_id == provider_id)


def is_valid_code_challenge(code_challenge: Any, code_challenge_method: Any) -> bool:
    """
    Return whether a client sent a PKCE code challenge that a sign-in can be started with.

    :param code_challenge: The code challenge as the client sent it.
    :param code_challenge_method: The method of the code challenge, only "S256" is supported.
    """
    return (
        code_challenge_method == "S256"
        and isinstance(code_challenge, str)
        and PKCE_CHALLENGE_RE.fullmatch(code_challenge) is not None
    )


def verify_pkce(code_verifier: str, code_challenge: str) -> bool:
    """
    Return whether a code verifier matches a PKCE S256 code challenge.

    :param code_verifier: The code verifier presented by the client.
    :param code_challenge: The code challenge the client started the sign-in with.
    """
    if not PKCE_VERIFIER_RE.fullmatch(code_verifier):
        return False
    return hmac.compare_digest(pkce_challenge(code_verifier), code_challenge)


def hash_code(code: str) -> str:
    """
    Return the key a one-time code is stored under, so the store never holds a usable code.

    :param code: The one-time code.
    """
    return hashlib.sha256(code.encode()).hexdigest()
