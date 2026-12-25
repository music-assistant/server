"""OpenID Connect client for the authorization code flow with PKCE."""

from __future__ import annotations

import asyncio
import base64
import hmac
import re
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote_plus

import jwt
from aiohttp import ClientError, ClientTimeout, encode_basic_auth
from yarl import URL

from music_assistant.helpers.json import json_loads
from music_assistant.helpers.pkce import pkce_challenge

if TYPE_CHECKING:
    from collections.abc import Collection

    from aiohttp import ClientSession

DEFAULT_SCOPES: Final = "openid profile"
TOKEN_AUTH_METHODS: Final = ("client_secret_basic", "client_secret_post", "none")
# Discovery may list HS256 or none, but those must never verify an ID token.
SIGNING_ALGORITHMS: Final = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"}
)
ID_TOKEN_REQUIRED_CLAIMS: Final = ("iss", "sub", "aud", "exp", "iat", "nonce")
USERINFO_PROFILE_CLAIMS: Final[dict[str, type | tuple[type, ...]]] = {
    "preferred_username": str,
    "name": str,
    "picture": str,
    "email": str,
    # some providers send it as a string
    "email_verified": (bool, str),
}
METADATA_TTL: Final = 3600
KEYS_TTL: Final = 3600
FORCED_KEYS_REFRESH_INTERVAL: Final = 30
KEYS_RETRY_INTERVAL: Final = 30
CLOCK_LEEWAY: Final = 60
REQUEST_TIMEOUT: Final = 15
MAX_RESPONSE_SIZE: Final = 1024 * 1024
MAX_ERROR_TEXT_LENGTH: Final = 200
SCOPE_TOKEN_RE: Final = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")
INVALID_ISSUER_MESSAGE: Final = "The issuer must be an https URL without a query or fragment"


class OIDCErrorReason(StrEnum):
    """Why a provider can not be used or a sign-in failed, to explain it to the user."""

    INVALID_URL = "invalid_url"
    UNREACHABLE = "unreachable"
    INVALID_DOCUMENT = "invalid_document"
    MISMATCH = "mismatch"
    MISSING_ENDPOINTS = "missing_endpoints"
    NO_CODE_FLOW = "no_code_flow"
    NO_PKCE = "no_pkce"
    NO_SIGNING_ALGORITHM = "no_signing_algorithm"
    KEYS_UNAVAILABLE = "keys_unavailable"
    CLIENT_AUTH_UNSUPPORTED = "client_auth_unsupported"
    RESPONSE_ISSUER = "response_issuer"
    TOKEN_EXCHANGE = "token_exchange"  # noqa: S105 - a reason, not a secret
    ID_TOKEN = "id_token"  # noqa: S105 - a reason, not a secret
    USERINFO = "userinfo"


class OIDCError(Exception):
    """Signing in with the OpenID Connect provider failed."""

    def __init__(self, message: str, reason: OIDCErrorReason) -> None:
        """
        Initialize the error.

        :param message: What went wrong, for the log.
        :param reason: Why the provider can not be used or the sign-in failed.
        """
        super().__init__(message)
        self.reason = reason


def is_valid_oidc_url(value: str, *, issuer: bool = False) -> bool:
    """
    Return whether a value can be used as an OpenID Connect issuer or endpoint.

    :param value: The URL to check.
    :param issuer: Whether the URL is an issuer, which may not carry a query.
    """
    try:
        url = URL(value)
    except ValueError:
        return False
    return bool(
        url.scheme == "https"
        and url.host
        and url.user is None
        and url.password is None
        and not url.fragment
        and (not issuer or not url.query_string)
    )


def is_valid_oidc_scopes(value: str) -> bool:
    """
    Return whether a value is a space-separated list of OAuth scopes.

    :param value: The scopes to check.
    """
    return len(value) <= 1024 and all(
        SCOPE_TOKEN_RE.fullmatch(scope) for scope in value.split(" ") if scope
    )


async def discover(session: ClientSession, issuer: str) -> dict[str, Any]:
    """
    Return the discovery document of a provider that can be used to sign in.

    The issuer may miss the trailing slash of the published one, or have one too many: the
    client needs the issuer exactly as the returned document has it.

    :param session: The HTTP session to reach the provider with.
    :param issuer: The issuer identifier of the provider.
    :raises OIDCError: If the provider can not be used, with the reason.
    """
    if not is_valid_oidc_url(issuer, issuer=True):
        raise OIDCError(INVALID_ISSUER_MESSAGE, OIDCErrorReason.INVALID_URL)
    metadata = await _fetch_metadata(session, issuer)
    published_issuer = metadata.get("issuer")
    if not isinstance(published_issuer, str) or published_issuer.rstrip("/") != issuer.rstrip("/"):
        raise _issuer_mismatch_error(published_issuer)
    _check_metadata(metadata, published_issuer)
    try:
        await _fetch_keys(session, metadata["jwks_uri"])
    except OIDCError as err:
        raise OIDCError(str(err), OIDCErrorReason.KEYS_UNAVAILABLE) from err
    return metadata


def select_client_auth_method(metadata: dict[str, Any], *, has_secret: bool) -> str | None:
    """
    Return how a client authenticates at the token endpoint, None when nothing fits.

    :param metadata: The discovery document of the provider.
    :param has_secret: Whether the client has a client secret.
    """
    candidates = ("client_secret_basic", "client_secret_post") if has_secret else ("none",)
    return next(
        (method for method in candidates if _supports_client_auth_method(metadata, method)), None
    )


class OIDCClient:
    """Client for one OpenID Connect provider, configured from its discovery document."""

    def __init__(
        self,
        session: ClientSession,
        issuer: str,
        client_id: str,
        client_secret: str = "",
        *,
        client_auth_method: str = "client_secret_basic",
        scopes: str = DEFAULT_SCOPES,
    ) -> None:
        """
        Initialize the client without contacting the provider.

        :param session: The HTTP session to reach the provider with.
        :param issuer: The issuer identifier, exactly as the provider publishes it.
        :param client_id: The client ID registered at the provider.
        :param client_secret: The client secret, empty for a public client.
        :param client_auth_method: How the client authenticates at the token endpoint.
        :param scopes: Space-separated scopes to request; openid is always added.
        """
        if not is_valid_oidc_url(issuer, issuer=True):
            raise ValueError(INVALID_ISSUER_MESSAGE)
        if not client_id:
            raise ValueError("A client ID is required")
        if client_auth_method not in TOKEN_AUTH_METHODS:
            raise ValueError(f"Unsupported client authentication method: {client_auth_method}")
        if client_auth_method != "none" and not client_secret:
            raise ValueError("A client secret is required for a confidential client")
        if not is_valid_oidc_scopes(scopes):
            raise ValueError("The scopes must be space-separated OAuth scope tokens")
        self.session = session
        self.issuer = issuer
        self.client_id = client_id
        self.scopes = " ".join(dict.fromkeys(("openid", *scopes.split())))
        self._client_secret = client_secret
        self._client_auth_method = client_auth_method
        self._metadata: dict[str, Any] | None = None
        self._metadata_expires_at = 0.0
        self._metadata_lock = asyncio.Lock()
        self._keys: dict[str, Any] | None = None
        self._keys_expires_at = 0.0
        self._keys_forced_at = float("-inf")
        self._keys_lock = asyncio.Lock()

    async def authorization_url(
        self, *, redirect_uri: str, state: str, nonce: str, code_verifier: str
    ) -> str:
        """
        Return the URL of the provider that the browser opens to sign in.

        :param redirect_uri: The callback URL, as registered at the provider.
        :param state: The state that identifies this sign-in when the browser returns.
        :param nonce: The nonce the ID token must carry.
        :param code_verifier: The PKCE code verifier the code exchange will send.
        """
        if not state or not nonce or not code_verifier:
            raise ValueError("A sign-in needs a state, a nonce and a code verifier")
        metadata = await self.get_metadata()
        url = URL(metadata["authorization_endpoint"]).update_query(
            response_type="code",
            client_id=self.client_id,
            redirect_uri=redirect_uri,
            scope=self.scopes,
            state=state,
            nonce=nonce,
            code_challenge=pkce_challenge(code_verifier),
            code_challenge_method="S256",
        )
        return str(url)

    async def check_response_issuer(self, response_issuer: str | None) -> None:
        """
        Raise when an authorization response comes from another provider (RFC 9207).

        :param response_issuer: The iss parameter the browser returned with, if any.
        :raises OIDCError: If it names another issuer, or is missing while the provider
            says it always sends it.
        """
        if response_issuer is None:
            metadata = await self.get_metadata()
            if metadata.get("authorization_response_iss_parameter_supported") is True:
                raise OIDCError(
                    "The authorization response does not name its issuer",
                    OIDCErrorReason.RESPONSE_ISSUER,
                )
        elif response_issuer != self.issuer:
            raise OIDCError(
                "The authorization response comes from another issuer",
                OIDCErrorReason.RESPONSE_ISSUER,
            )

    async def authenticate(
        self,
        code: str,
        *,
        redirect_uri: str,
        nonce: str,
        code_verifier: str,
        extra_claims: Collection[str] = (),
    ) -> dict[str, Any]:
        """
        Exchange an authorization code and return the verified claims of the user.

        Profile claims and extra claims the ID token leaves out are read from the UserInfo
        endpoint. The type of an extra claim is not checked.

        :param code: The authorization code the browser returned with.
        :param redirect_uri: The callback URL sent with the authorization request.
        :param nonce: The nonce sent with the authorization request.
        :param code_verifier: The PKCE code verifier of this sign-in.
        :param extra_claims: The names of other claims to return, when the provider has them.
        :raises OIDCError: If the provider cannot be reached or its response does not verify.
        """
        if not nonce or not code_verifier:
            raise ValueError("A sign-in needs a nonce and a code verifier")
        metadata = await self.get_metadata()
        tokens = await self._exchange_code(metadata, code, redirect_uri, code_verifier)
        id_token = tokens.get("id_token")
        access_token = tokens.get("access_token")
        if (
            not isinstance(id_token, str)
            or not isinstance(access_token, str)
            or not access_token
            or str(tokens.get("token_type", "")).lower() != "bearer"
            or "error" in tokens
        ):
            raise OIDCError(
                "The token response has no bearer access token and ID token",
                OIDCErrorReason.TOKEN_EXCHANGE,
            )
        claims = await self._verify_id_token(metadata, id_token, nonce, access_token, code)
        is_incomplete = not claims.get("preferred_username") or any(
            name not in claims for name in extra_claims
        )
        if is_incomplete and metadata.get("userinfo_endpoint"):
            await self._add_userinfo_claims(
                metadata["userinfo_endpoint"], access_token, claims, extra_claims
            )
        return claims

    async def get_metadata(self) -> dict[str, Any]:
        """
        Return the discovery document of the provider, fetched at most once an hour.

        :raises OIDCError: If the provider can not be reached or used, with the reason.
        """
        async with self._metadata_lock:
            if self._metadata is not None and time.monotonic() < self._metadata_expires_at:
                return self._metadata
            metadata = await _fetch_metadata(self.session, self.issuer)
            _check_metadata(metadata, self.issuer)
            if not _supports_client_auth_method(metadata, self._client_auth_method):
                raise OIDCError(
                    f"The provider does not support {self._client_auth_method}",
                    OIDCErrorReason.CLIENT_AUTH_UNSUPPORTED,
                )
            self._metadata = metadata
            self._metadata_expires_at = time.monotonic() + METADATA_TTL
            return metadata

    async def _get_keys(self, jwks_uri: str, *, force: bool = False) -> dict[str, Any]:
        async with self._keys_lock:
            now = time.monotonic()
            if self._keys is not None:
                # A forged token must not make every sign-in fetch the key set again.
                if force and now - self._keys_forced_at < FORCED_KEYS_REFRESH_INTERVAL:
                    return self._keys
                if not force and now < self._keys_expires_at:
                    return self._keys
            if force:
                self._keys_forced_at = now
            try:
                keys = await _fetch_keys(self.session, jwks_uri)
            except OIDCError:
                if self._keys is None:
                    raise
                # the keys we have still verify the tokens of a provider that did not rotate
                # them; the next sign-ins use them too before the key set is asked for again
                self._keys_expires_at = now + KEYS_RETRY_INTERVAL
                return self._keys
            self._keys = keys
            self._keys_expires_at = now + KEYS_TTL
            return keys

    async def _exchange_code(
        self, metadata: dict[str, Any], code: str, redirect_uri: str, code_verifier: str
    ) -> dict[str, Any]:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        basic_auth = None
        if self._client_auth_method == "client_secret_basic":
            # RFC 6749 2.3.1: the credentials are form-encoded before the Basic encoding.
            basic_auth = encode_basic_auth(
                quote_plus(self.client_id, safe=""), quote_plus(self._client_secret, safe="")
            )
        else:
            form["client_id"] = self.client_id
            if self._client_auth_method == "client_secret_post":
                form["client_secret"] = self._client_secret
        return await _request_json(
            self.session,
            "POST",
            metadata["token_endpoint"],
            invalid_reason=OIDCErrorReason.TOKEN_EXCHANGE,
            form=form,
            authorization=basic_auth,
        )

    async def _verify_id_token(
        self,
        metadata: dict[str, Any],
        id_token: str,
        nonce: str,
        access_token: str,
        code: str,
    ) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as err:
            raise _id_token_error(f"The ID token is malformed: {err}") from err
        algorithm = header.get("alg")
        allowed_algorithms = SIGNING_ALGORITHMS.intersection(
            metadata["id_token_signing_alg_values_supported"]
        )
        if (
            not isinstance(algorithm, str)
            or algorithm not in allowed_algorithms
            or header.get("crit")
        ):
            raise _id_token_error("The ID token uses an unsupported algorithm or critical header")
        claims = await self._decode_id_token(metadata, id_token, header, allowed_algorithms)
        for name in ("iat", "exp"):
            value = claims[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _id_token_error(f"The ID token has an invalid {name}")
        subject = claims["sub"]
        if not isinstance(subject, str) or not 0 < len(subject) <= 255:
            raise _id_token_error("The ID token has an invalid subject")
        token_nonce = claims["nonce"]
        if not isinstance(token_nonce, str) or not hmac.compare_digest(
            token_nonce.encode(), nonce.encode()
        ):
            raise _id_token_error("The ID token nonce does not match this sign-in")
        audience = claims["aud"]
        if isinstance(audience, list) and len(audience) > 1 and "azp" not in claims:
            raise _id_token_error(
                "An ID token for several audiences must name its authorized party"
            )
        if "azp" in claims and claims["azp"] != self.client_id:
            raise _id_token_error("The ID token was issued to another client")
        for name, value in (("at_hash", access_token), ("c_hash", code)):
            if name in claims and not _token_hash_matches(claims[name], value, algorithm):
                raise _id_token_error(f"The ID token {name} does not match")
        return claims

    async def _decode_id_token(
        self,
        metadata: dict[str, Any],
        id_token: str,
        header: dict[str, Any],
        allowed_algorithms: frozenset[str],
    ) -> dict[str, Any]:
        problem = ""
        # After a key rotation the token may name a key we don't have, or reuse the key ID of
        # an old one: both get a single refresh of the key set.
        for force in (False, True):
            keys = await self._get_keys(metadata["jwks_uri"], force=force)
            key = _select_signing_key(keys, header)
            if key is None:
                problem = "The provider has no single key that matches the ID token"
                continue
            try:
                claims: dict[str, Any] = jwt.decode(
                    id_token,
                    key,
                    algorithms=sorted(allowed_algorithms),
                    audience=self.client_id,
                    issuer=self.issuer,
                    leeway=CLOCK_LEEWAY,
                    options={"require": list(ID_TOKEN_REQUIRED_CLAIMS)},
                )
            except jwt.InvalidSignatureError:
                problem = "The ID token signature does not verify"
            except jwt.PyJWTError as err:
                raise _id_token_error(f"The ID token does not verify: {err}") from err
            else:
                return claims
        raise _id_token_error(problem)

    async def _add_userinfo_claims(
        self,
        userinfo_endpoint: str,
        access_token: str,
        claims: dict[str, Any],
        extra_claims: Collection[str],
    ) -> None:
        userinfo = await _request_json(
            self.session,
            "GET",
            userinfo_endpoint,
            invalid_reason=OIDCErrorReason.USERINFO,
            authorization=f"Bearer {access_token}",
        )
        if userinfo.get("sub") != claims["sub"]:
            raise OIDCError(
                "The UserInfo subject does not match the ID token", OIDCErrorReason.USERINFO
            )
        if "email" not in claims:
            claims.pop("email_verified", None)
        for name, claim_type in USERINFO_PROFILE_CLAIMS.items():
            if name not in claims and isinstance(userinfo.get(name), claim_type):
                # whether an address is verified says nothing about another address
                if name == "email_verified" and claims.get("email") != userinfo.get("email"):
                    continue
                claims[name] = userinfo[name]
        for name in extra_claims:
            if name not in claims and name not in USERINFO_PROFILE_CLAIMS and name in userinfo:
                claims[name] = userinfo[name]


async def _request_json(
    session: ClientSession,
    method: str,
    url: str,
    *,
    invalid_reason: OIDCErrorReason,
    form: dict[str, str] | None = None,
    authorization: str | None = None,
) -> dict[str, Any]:
    """
    Return the JSON object a provider answers a request with.

    :param session: The HTTP session to reach the provider with.
    :param method: The HTTP method.
    :param url: The URL to request; redirects are not followed.
    :param invalid_reason: The reason to give for an answer that can not be used.
    :param form: The form to send, if any.
    :param authorization: The Authorization header, if any.
    """
    headers = {"Accept": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    endpoint = URL(url).with_query(None)
    try:
        async with session.request(
            method,
            url,
            data=form,
            headers=headers,
            timeout=ClientTimeout(total=REQUEST_TIMEOUT),
            allow_redirects=False,
        ) as response:
            status = response.status
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_SIZE:
                    raise OIDCError(
                        f"{endpoint} returned more than {MAX_RESPONSE_SIZE} bytes", invalid_reason
                    )
    except (ClientError, TimeoutError) as err:
        # the repr of an aiohttp error can hold the request headers, with the credentials in them
        raise OIDCError(
            f"{endpoint} could not be reached: {type(err).__name__} {err}",
            OIDCErrorReason.UNREACHABLE,
        ) from err
    if status != 200:
        # a server error says that the provider is failing, not what it makes of the request
        reason = OIDCErrorReason.UNREACHABLE if status >= 500 else invalid_reason
        raise OIDCError(f"{endpoint} returned HTTP {status}{_describe_error(body)}", reason)
    try:
        result = json_loads(bytes(body))
    except ValueError as err:
        raise OIDCError(f"{endpoint} did not return JSON", invalid_reason) from err
    if not isinstance(result, dict):
        raise OIDCError(f"{endpoint} did not return a JSON object", invalid_reason)
    return result


async def _fetch_metadata(session: ClientSession, issuer: str) -> dict[str, Any]:
    """
    Return the (unchecked) discovery document published for an issuer.

    :param session: The HTTP session to reach the provider with.
    :param issuer: The issuer identifier of the provider.
    """
    return await _request_json(
        session,
        "GET",
        f"{issuer.rstrip('/')}/.well-known/openid-configuration",
        invalid_reason=OIDCErrorReason.INVALID_DOCUMENT,
    )


async def _fetch_keys(session: ClientSession, jwks_uri: str) -> dict[str, Any]:
    """
    Return the JSON Web Key Set of a provider.

    :param session: The HTTP session to reach the provider with.
    :param jwks_uri: The URL of the key set.
    """
    keys = await _request_json(
        session, "GET", jwks_uri, invalid_reason=OIDCErrorReason.KEYS_UNAVAILABLE
    )
    if not isinstance(keys.get("keys"), list):
        raise OIDCError(
            "The provider returned an invalid key set", OIDCErrorReason.KEYS_UNAVAILABLE
        )
    return keys


def _check_metadata(metadata: dict[str, Any], issuer: str) -> None:
    """
    Raise when a discovery document can not be used to sign in.

    :param metadata: The discovery document.
    :param issuer: The issuer it must belong to.
    """
    if metadata.get("issuer") != issuer:
        raise _issuer_mismatch_error(metadata.get("issuer"))
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(metadata.get(name), str) or not is_valid_oidc_url(metadata[name]):
            raise OIDCError(
                f"The discovery document has no valid {name}", OIDCErrorReason.MISSING_ENDPOINTS
            )
    if "userinfo_endpoint" in metadata and (
        not isinstance(metadata["userinfo_endpoint"], str)
        or not is_valid_oidc_url(metadata["userinfo_endpoint"])
    ):
        raise OIDCError(
            "The discovery document has an invalid userinfo_endpoint",
            OIDCErrorReason.MISSING_ENDPOINTS,
        )
    response_types = metadata.get("response_types_supported")
    if not isinstance(response_types, list) or "code" not in response_types:
        raise OIDCError(
            "The provider does not support the authorization code flow",
            OIDCErrorReason.NO_CODE_FLOW,
        )
    challenge_methods = metadata.get("code_challenge_methods_supported")
    # a provider that names no methods at all is sent S256 anyway
    if challenge_methods is not None and (
        not isinstance(challenge_methods, list) or "S256" not in challenge_methods
    ):
        raise OIDCError("The provider does not support PKCE with S256", OIDCErrorReason.NO_PKCE)
    algorithms = metadata.get("id_token_signing_alg_values_supported")
    if (
        not isinstance(algorithms, list)
        or not all(isinstance(algorithm, str) for algorithm in algorithms)
        or not SIGNING_ALGORITHMS.intersection(algorithms)
    ):
        raise OIDCError(
            "The provider signs ID tokens with no supported algorithm",
            OIDCErrorReason.NO_SIGNING_ALGORITHM,
        )


def _supports_client_auth_method(metadata: dict[str, Any], method: str) -> bool:
    """
    Return whether a provider lets clients authenticate at its token endpoint in a given way.

    :param metadata: The discovery document of the provider.
    :param method: The client authentication method.
    """
    # providers that register clients without a secret often leave "none" out of their list
    if method == "none":
        return True
    methods = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
    return isinstance(methods, list) and method in methods


def _select_signing_key(keys: dict[str, Any], header: dict[str, Any]) -> jwt.PyJWK | None:
    """
    Return the one public key from the key set that can verify a token, if there is exactly one.

    Key URLs and key material in the token header are never used.

    :param keys: The provider's JSON Web Key Set.
    :param header: The token's unverified header.
    """
    algorithm = header["alg"]
    key_type = "EC" if algorithm.startswith("ES") else "RSA"
    candidates = [
        key
        for key in keys["keys"]
        if isinstance(key, dict)
        and key.get("kty") == key_type
        and key.get("use", "sig") == "sig"
        and isinstance(key.get("key_ops", ["verify"]), list)
        and "verify" in key.get("key_ops", ["verify"])
        and key.get("alg", algorithm) == algorithm
        and ("kid" not in header or key.get("kid") == header["kid"])
    ]
    if len(candidates) != 1:
        return None
    try:
        return jwt.PyJWK(candidates[0], algorithm=algorithm)
    except jwt.PyJWTError:
        return None


def _id_token_error(message: str) -> OIDCError:
    """
    Return the error for an ID token that does not verify.

    :param message: What is wrong with the ID token, for the log.
    """
    return OIDCError(message, OIDCErrorReason.ID_TOKEN)


def _issuer_mismatch_error(published_issuer: Any) -> OIDCError:
    """
    Return the error for a discovery document that belongs to another issuer.

    :param published_issuer: The issuer the document names, for the log.
    """
    # repr() keeps line breaks of the provider's text out of the log
    found = repr(str(published_issuer)[:MAX_ERROR_TEXT_LENGTH])
    return OIDCError(
        f"The discovery document belongs to another issuer: {found}", OIDCErrorReason.MISMATCH
    )


def _describe_error(body: bytes | bytearray) -> str:
    """
    Return what a provider refused a request with (RFC 6749 5.2), to add to an error message.

    :param body: The body of the refusal.
    """
    try:
        error = json_loads(bytes(body))
    except ValueError:
        return ""
    if not isinstance(error, dict):
        return ""
    texts = [error.get("error"), error.get("error_description")]
    # repr() keeps line breaks of the provider's text out of the log
    described = [
        repr(text[:MAX_ERROR_TEXT_LENGTH]) for text in texts if isinstance(text, str) and text
    ]
    return f": {' '.join(described)}" if described else ""


def _token_hash_matches(claimed: Any, value: str, algorithm: str) -> bool:
    """
    Return whether an at_hash or c_hash claim is the left half of the value's hash.

    :param claimed: The hash claim from the ID token.
    :param value: The access token or authorization code it covers.
    :param algorithm: The signing algorithm of the ID token, which picks the hash function.
    """
    if not isinstance(claimed, str) or not value.isascii():
        return False
    digest = jwt.get_algorithm_by_name(algorithm).compute_hash_digest(value.encode("ascii"))
    expected = base64.urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=").decode()
    return hmac.compare_digest(claimed.encode(), expected.encode())
