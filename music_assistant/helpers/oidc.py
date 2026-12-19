"""OpenID Connect client for the authorization code flow with PKCE."""

from __future__ import annotations

import asyncio
import base64
import hmac
import math
import re
import time
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote_plus

import jwt
from aiohttp import ClientError, ClientTimeout, encode_basic_auth
from yarl import URL

from music_assistant.helpers.json import json_loads
from music_assistant.helpers.pkce import pkce_challenge

if TYPE_CHECKING:
    from aiohttp import ClientSession

DEFAULT_SCOPES: Final = "openid profile"
TOKEN_AUTH_METHODS: Final = ("client_secret_basic", "client_secret_post", "none")
# Discovery may list HS256 or none, but those must never verify an ID token.
SIGNING_ALGORITHMS: Final = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"}
)
ID_TOKEN_REQUIRED_CLAIMS: Final = ("iss", "sub", "aud", "exp", "iat", "nonce")
USERINFO_PROFILE_CLAIMS: Final = {
    "preferred_username": str,
    "name": str,
    "picture": str,
    "email": str,
    "email_verified": bool,
}
METADATA_TTL: Final = 3600
KEYS_TTL: Final = 3600
FORCED_KEYS_REFRESH_INTERVAL: Final = 30
CLOCK_LEEWAY: Final = 30
REQUEST_TIMEOUT: Final = 15
MAX_RESPONSE_SIZE: Final = 1024 * 1024
SCOPE_TOKEN_RE: Final = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")


class OIDCError(Exception):
    """Signing in with the OpenID Connect provider failed."""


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
            raise ValueError("The issuer must be an https URL without a query or fragment")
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
        metadata = await self._get_metadata()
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

    async def authenticate(
        self, code: str, *, redirect_uri: str, nonce: str, code_verifier: str
    ) -> dict[str, Any]:
        """
        Exchange an authorization code and return the verified claims of the user.

        Profile claims the ID token leaves out are read from the UserInfo endpoint.

        :param code: The authorization code the browser returned with.
        :param redirect_uri: The callback URL sent with the authorization request.
        :param nonce: The nonce sent with the authorization request.
        :param code_verifier: The PKCE code verifier of this sign-in.
        :raises OIDCError: If the provider cannot be reached or its response does not verify.
        """
        if not nonce or not code_verifier:
            raise ValueError("A sign-in needs a nonce and a code verifier")
        metadata = await self._get_metadata()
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
            raise OIDCError("The token response has no bearer access token and ID token")
        claims = await self._verify_id_token(metadata, id_token, nonce, access_token, code)
        if metadata.get("userinfo_endpoint") and not claims.get("preferred_username"):
            await self._add_userinfo_claims(metadata["userinfo_endpoint"], access_token, claims)
        return claims

    async def _get_metadata(self) -> dict[str, Any]:
        async with self._metadata_lock:
            if self._metadata is not None and time.monotonic() < self._metadata_expires_at:
                return self._metadata
            metadata = await self._request_json(
                "GET", f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"
            )
            _check_metadata(metadata, self.issuer, self._client_auth_method)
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
            keys = await self._request_json("GET", jwks_uri)
            if not isinstance(keys.get("keys"), list):
                raise OIDCError("The provider returned an invalid key set")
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
        return await self._request_json(
            "POST", metadata["token_endpoint"], form=form, authorization=basic_auth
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
            raise OIDCError(f"The ID token is malformed: {err}") from err
        algorithm = header.get("alg")
        allowed_algorithms = SIGNING_ALGORITHMS.intersection(
            metadata["id_token_signing_alg_values_supported"]
        )
        if (
            not isinstance(algorithm, str)
            or algorithm not in allowed_algorithms
            or header.get("crit")
        ):
            raise OIDCError("The ID token uses an unsupported algorithm or critical header")
        claims = await self._decode_id_token(metadata, id_token, header, allowed_algorithms)
        for name in ("iat", "exp"):
            value = claims[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise OIDCError(f"The ID token has an invalid {name}")
            if not math.isfinite(value):
                raise OIDCError(f"The ID token has an invalid {name}")
        subject = claims["sub"]
        if not isinstance(subject, str) or not 0 < len(subject) <= 255:
            raise OIDCError("The ID token has an invalid subject")
        token_nonce = claims["nonce"]
        if not isinstance(token_nonce, str) or not hmac.compare_digest(
            token_nonce.encode(), nonce.encode()
        ):
            raise OIDCError("The ID token nonce does not match this sign-in")
        audience = claims["aud"]
        if isinstance(audience, list) and len(audience) > 1 and "azp" not in claims:
            raise OIDCError("An ID token for several audiences must name its authorized party")
        if "azp" in claims and claims["azp"] != self.client_id:
            raise OIDCError("The ID token was issued to another client")
        for name, value in (("at_hash", access_token), ("c_hash", code)):
            if name in claims and not _token_hash_matches(claims[name], value, algorithm):
                raise OIDCError(f"The ID token {name} does not match")
        return claims

    async def _decode_id_token(
        self,
        metadata: dict[str, Any],
        id_token: str,
        header: dict[str, Any],
        allowed_algorithms: frozenset[str],
    ) -> dict[str, Any]:
        keys = await self._get_keys(metadata["jwks_uri"])
        # After a key rotation the token may name a key we don't have, or reuse the key ID of
        # an old one: both get a single refresh of the key set.
        for attempt in range(2):
            key = _select_signing_key(keys, header)
            if key is not None:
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
                except jwt.InvalidSignatureError as err:
                    if attempt:
                        raise OIDCError("The ID token signature does not verify") from err
                except jwt.PyJWTError as err:
                    raise OIDCError(f"The ID token does not verify: {err}") from err
                else:
                    return claims
            elif attempt:
                raise OIDCError("The provider has no single key that matches the ID token")
            keys = await self._get_keys(metadata["jwks_uri"], force=True)
        raise OIDCError("The ID token signature does not verify")

    async def _add_userinfo_claims(
        self, userinfo_endpoint: str, access_token: str, claims: dict[str, Any]
    ) -> None:
        userinfo = await self._request_json(
            "GET", userinfo_endpoint, authorization=f"Bearer {access_token}"
        )
        if userinfo.get("sub") != claims["sub"]:
            raise OIDCError("The UserInfo subject does not match the ID token")
        for name, claim_type in USERINFO_PROFILE_CLAIMS.items():
            if name not in claims and isinstance(userinfo.get(name), claim_type):
                claims[name] = userinfo[name]

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        form: dict[str, str] | None = None,
        authorization: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        if authorization:
            headers["Authorization"] = authorization
        endpoint = URL(url).with_query(None)
        try:
            async with self.session.request(
                method,
                url,
                data=form,
                headers=headers,
                timeout=ClientTimeout(total=REQUEST_TIMEOUT),
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise OIDCError(f"{endpoint} returned HTTP {response.status}")
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_SIZE:
                        raise OIDCError(f"{endpoint} returned more than {MAX_RESPONSE_SIZE} bytes")
        except (ClientError, TimeoutError) as err:
            raise OIDCError(f"{endpoint} could not be reached: {err!r}") from err
        try:
            result = json_loads(bytes(body))
        except ValueError as err:
            raise OIDCError(f"{endpoint} did not return JSON") from err
        if not isinstance(result, dict):
            raise OIDCError(f"{endpoint} did not return a JSON object")
        return result


def _check_metadata(metadata: dict[str, Any], issuer: str, client_auth_method: str) -> None:
    """
    Raise when a discovery document cannot be used for this client.

    :param metadata: The discovery document.
    :param issuer: The configured issuer.
    :param client_auth_method: The configured client authentication method.
    """
    if metadata.get("issuer") != issuer:
        raise OIDCError("The discovery document belongs to another issuer")
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(metadata.get(name), str) or not is_valid_oidc_url(metadata[name]):
            raise OIDCError(f"The discovery document has no valid {name}")
    if "userinfo_endpoint" in metadata and (
        not isinstance(metadata["userinfo_endpoint"], str)
        or not is_valid_oidc_url(metadata["userinfo_endpoint"])
    ):
        raise OIDCError("The discovery document has an invalid userinfo_endpoint")
    response_types = metadata.get("response_types_supported")
    if not isinstance(response_types, list) or "code" not in response_types:
        raise OIDCError("The provider does not support the authorization code flow")
    auth_methods = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
    if not isinstance(auth_methods, list) or client_auth_method not in auth_methods:
        raise OIDCError(f"The provider does not support {client_auth_method}")
    challenge_methods = metadata.get("code_challenge_methods_supported")
    if not isinstance(challenge_methods, list) or "S256" not in challenge_methods:
        raise OIDCError("The provider does not advertise PKCE with S256")
    algorithms = metadata.get("id_token_signing_alg_values_supported")
    if (
        not isinstance(algorithms, list)
        or not all(isinstance(algorithm, str) for algorithm in algorithms)
        or not SIGNING_ALGORITHMS.intersection(algorithms)
    ):
        raise OIDCError("The provider signs ID tokens with no supported algorithm")


def _select_signing_key(keys: dict[str, Any], header: dict[str, Any]) -> jwt.PyJWK | None:
    """
    Return the one public key from the key set that can verify a token, if there is exactly one.

    Key URLs and key material in the token header are never used.

    :param keys: The provider's JSON Web Key Set.
    :param header: The token's unverified header.
    """
    algorithm = header["alg"]
    candidates = [
        key
        for key in keys["keys"]
        if isinstance(key, dict)
        and key.get("kty") in ("RSA", "EC")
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
