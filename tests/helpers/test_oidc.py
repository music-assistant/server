"""Tests for the OpenID Connect client against a local HTTPS identity provider."""

from __future__ import annotations

import asyncio
import ipaddress
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from aiohttp import ClientSession, TCPConnector, encode_basic_auth, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from yarl import URL

from music_assistant.helpers.datetime import utc
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.oidc import (
    OIDCClient,
    OIDCError,
    OIDCErrorReason,
    discover,
    select_client_auth_method,
)
from music_assistant.helpers.pkce import pkce_challenge

if TYPE_CHECKING:
    from pathlib import Path

    from aiohttp.pytest_plugin import AiohttpServer

CLIENT_ID = "music-assistant"
CLIENT_SECRET = "oidc-test-client-secret"
REDIRECT_URI = "https://music.example/auth/callback"
STATE = "w.state"
NONCE = "nonce-of-this-sign-in"
CODE_VERIFIER = "v" * 64
CODE = "authorization-code"
ACCESS_TOKEN = "oidc-test-access"


@dataclass
class IdentityProvider:
    """An OpenID Connect provider whose responses a test can change."""

    session: ClientSession
    key: rsa.RSAPrivateKey
    issuer: str = ""
    kid: str = "first-key"
    algorithm: str = "RS256"
    header_overrides: dict[str, Any] = field(default_factory=dict)
    claim_overrides: dict[str, Any] = field(default_factory=dict)
    missing_claims: set[str] = field(default_factory=set)
    metadata_overrides: dict[str, Any] = field(default_factory=dict)
    signing_key: Any = None
    id_token: str | None = None
    published_keys: dict[str, Any] | None = None
    keys_status: int = 200
    token_status: int = 200
    token_body: bytes | None = None
    userinfo_status: int = 200
    userinfo_subject: str = "subject-1"
    userinfo_overrides: dict[str, Any] = field(default_factory=dict)
    nonce: str = NONCE
    redirect_uri: str = REDIRECT_URI
    code_challenge: str = pkce_challenge(CODE_VERIFIER)
    discovery_requests: int = 0
    keys_requests: int = 0
    token_requests: int = 0
    userinfo_requests: int = 0
    token_form: dict[str, str] = field(default_factory=dict)
    token_authorization: str = ""

    def authorize(self, authorization_url: str) -> dict[str, str]:
        """
        Sign the user in for an authorization request and return the callback parameters.

        :param authorization_url: The URL the browser was sent to.
        """
        url = URL(authorization_url)
        assert url.with_query(None) == URL(f"{self.issuer}authorize")
        self.nonce = url.query["nonce"]
        self.redirect_uri = url.query["redirect_uri"]
        self.code_challenge = url.query["code_challenge"]
        return {"code": CODE, "state": url.query["state"], "iss": self.issuer}

    def sign_id_token(self) -> str:
        """Return an ID token for the current claims, signed with the current key."""
        now = utc().timestamp()
        claims = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "sub": "subject-1",
            "iat": now,
            "exp": now + 300,
            "nonce": self.nonce,
            "preferred_username": "listener",
            "name": "A Listener",
            **self.claim_overrides,
        }
        for name in self.missing_claims:
            claims.pop(name, None)
        return jwt.encode(
            claims,
            self.key if self.signing_key is None else self.signing_key,
            algorithm=self.algorithm,
            headers={"kid": self.kid, **self.header_overrides},
        )

    async def discovery(self, request: web.Request) -> web.Response:
        """Serve the discovery document."""
        self.discovery_requests += 1
        metadata = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}authorize",
            "token_endpoint": f"{self.issuer}token",
            "jwks_uri": f"{self.issuer}jwks",
            "userinfo_endpoint": f"{self.issuer}userinfo",
            "response_types_supported": ["code"],
            "id_token_signing_alg_values_supported": [self.algorithm, "HS256", "none"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post",
                "none",
            ],
            **self.metadata_overrides,
        }
        # an override of None leaves the entry out of the document
        return web.json_response(
            {name: value for name, value in metadata.items() if value is not None}
        )

    async def keys(self, request: web.Request) -> web.Response:
        """Serve the public key set."""
        self.keys_requests += 1
        if self.published_keys is not None:
            return web.json_response(self.published_keys, status=self.keys_status)
        public_key = json_loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return web.json_response(
            {"keys": [{**public_key, "kid": self.kid, "alg": self.algorithm, "use": "sig"}]},
            status=self.keys_status,
        )

    async def token(self, request: web.Request) -> web.Response:
        """Exchange the code, only for the right verifier and redirect URI."""
        self.token_requests += 1
        self.token_form = {key: str(value) for key, value in (await request.post()).items()}
        self.token_authorization = request.headers.get("Authorization", "")
        if self.token_body is not None:
            return web.Response(
                body=self.token_body, status=self.token_status, content_type="application/json"
            )
        if (
            pkce_challenge(self.token_form.get("code_verifier", "")) != self.code_challenge
            or self.token_form.get("redirect_uri") != self.redirect_uri
        ):
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response(
            {
                "id_token": self.id_token or self.sign_id_token(),
                "access_token": ACCESS_TOKEN,
                "token_type": "Bearer",
            },
            status=self.token_status,
        )

    async def moved_token(self, request: web.Request) -> web.Response:
        """Redirect the token request to the token endpoint."""
        raise web.HTTPTemporaryRedirect("token")

    async def unreadable_token(self, request: web.Request) -> web.Response:
        """Answer the token request with a header that is too long for the client to read."""
        return web.Response(headers={"X-Long": "x" * 9000})

    async def userinfo(self, request: web.Request) -> web.Response:
        """Serve profile claims for the access token."""
        self.userinfo_requests += 1
        assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
        return web.json_response(
            {
                "sub": self.userinfo_subject,
                "preferred_username": "profile-listener",
                "name": "Profile Name",
                "email": "listener@example.com",
                "email_verified": True,
                **self.userinfo_overrides,
            },
            status=self.userinfo_status,
        )


@pytest.fixture
async def idp(aiohttp_server: AiohttpServer, tmp_path: Path) -> AsyncIterator[IdentityProvider]:
    """Start an identity provider over HTTPS with a certificate only the test session trusts."""
    tls_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(utc() - timedelta(minutes=1))
        .not_valid_after(utc() + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(tls_key, hashes.SHA256())
    )
    certificate_pem = certificate.public_bytes(serialization.Encoding.PEM)
    certificate_path, key_path = tmp_path / "tls.pem", tmp_path / "tls.key"
    certificate_path.write_bytes(certificate_pem)
    key_path.write_bytes(
        tls_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(certificate_path, key_path)
    client_ssl = ssl.create_default_context(cadata=certificate_pem.decode())
    async with ClientSession(connector=TCPConnector(ssl=client_ssl)) as session:
        identity_provider = IdentityProvider(
            session, rsa.generate_private_key(public_exponent=65537, key_size=2048)
        )
        app = web.Application()
        app.router.add_get("/issuer/.well-known/openid-configuration", identity_provider.discovery)
        app.router.add_get("/issuer/jwks", identity_provider.keys)
        app.router.add_post("/issuer/token", identity_provider.token)
        app.router.add_post("/issuer/moved-token", identity_provider.moved_token)
        app.router.add_post("/issuer/unreadable-token", identity_provider.unreadable_token)
        app.router.add_get("/issuer/userinfo", identity_provider.userinfo)
        server = await aiohttp_server(app, ssl=server_ssl)
        identity_provider.issuer = str(server.make_url("/issuer/"))
        yield identity_provider


@pytest.fixture
def client(idp: IdentityProvider) -> OIDCClient:
    """Return a confidential client for the test identity provider."""
    return OIDCClient(idp.session, idp.issuer, CLIENT_ID, CLIENT_SECRET)


async def authenticate(client: OIDCClient, code: str = CODE) -> dict[str, Any]:
    """Complete a sign-in with the values the authorization request was sent with."""
    return await client.authenticate(
        code, redirect_uri=REDIRECT_URI, nonce=NONCE, code_verifier=CODE_VERIFIER
    )


def sign_with(
    idp: IdentityProvider, key: rsa.RSAPrivateKey, *, omit_kid: bool = False, **claims: Any
) -> str:
    """Return the provider's ID token with changed claims, signed with the given key."""
    original = idp.sign_id_token()
    payload = {**jwt.decode(original, options={"verify_signature": False}), **claims}
    headers = jwt.get_unverified_header(original)
    if omit_kid:
        headers.pop("kid")
    return jwt.encode(payload, key, algorithm="RS256", headers=headers)


async def test_authorization_url_carries_pkce_nonce_state_and_scopes(
    idp: IdentityProvider,
) -> None:
    """The authorization request asks for a code with PKCE S256, the nonce and openid."""
    client = OIDCClient(idp.session, idp.issuer, CLIENT_ID, CLIENT_SECRET, scopes="profile email")
    url = URL(
        await client.authorization_url(
            redirect_uri=REDIRECT_URI, state=STATE, nonce=NONCE, code_verifier=CODE_VERIFIER
        )
    )
    assert url.with_query(None) == URL(f"{idp.issuer}authorize")
    assert dict(url.query) == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": "openid profile email",
        "state": STATE,
        "nonce": NONCE,
        "code_challenge": pkce_challenge(CODE_VERIFIER),
        "code_challenge_method": "S256",
    }


async def test_code_exchange_returns_the_verified_claims(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """The code is exchanged with the verifier and Basic credentials, and the claims verify."""
    claims = await authenticate(client)
    assert (claims["sub"], claims["preferred_username"]) == ("subject-1", "listener")
    assert idp.token_form["code"] == CODE
    assert idp.token_authorization == encode_basic_auth(CLIENT_ID, CLIENT_SECRET)
    assert "client_secret" not in idp.token_form
    assert idp.userinfo_requests == 0


@pytest.mark.parametrize("method", ["client_secret_post", "none"])
async def test_registered_client_authentication_methods(idp: IdentityProvider, method: str) -> None:
    """A client authenticates at the token endpoint the way it was registered."""
    secret = "" if method == "none" else CLIENT_SECRET
    client = OIDCClient(idp.session, idp.issuer, CLIENT_ID, secret, client_auth_method=method)
    await authenticate(client)
    assert idp.token_form["client_id"] == CLIENT_ID
    assert ("client_secret" in idp.token_form) == (method == "client_secret_post")
    assert not idp.token_authorization


async def test_basic_credentials_are_form_encoded(idp: IdentityProvider) -> None:
    """Reserved characters in the client ID and secret are encoded before they are sent."""
    idp.claim_overrides["aud"] = "music:assistant"
    client = OIDCClient(idp.session, idp.issuer, "music:assistant", "p+q%r s")
    await authenticate(client)
    assert idp.token_authorization == encode_basic_auth("music%3Aassistant", "p%2Bq%25r+s")


async def test_a_public_client_signs_in_where_discovery_does_not_list_it(
    idp: IdentityProvider,
) -> None:
    """A provider that accepts clients without a secret does not have to say so."""
    idp.metadata_overrides = {"token_endpoint_auth_methods_supported": ["client_secret_basic"]}
    client = OIDCClient(idp.session, idp.issuer, CLIENT_ID, client_auth_method="none")
    assert (await authenticate(client))["sub"] == "subject-1"
    assert idp.token_form["client_id"] == CLIENT_ID
    assert not idp.token_authorization


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("iss", "https://another-issuer.example/"),
        ("aud", "another-client"),
        ("aud", [CLIENT_ID, "another-client"]),
        ("azp", "another-client"),
        ("nonce", "another-nonce"),
        ("nonce", "non-ascii-é"),
        ("sub", ""),
        ("sub", "s" * 256),
        ("exp", 1),
        ("iat", 999999999999),
        ("iat", True),
        ("at_hash", "wrong-hash"),
        ("at_hash", "non-ascii-é"),
        ("c_hash", "wrong-hash"),
    ],
)
async def test_untrusted_id_token_claims_are_rejected(
    client: OIDCClient, idp: IdentityProvider, claim: str, value: Any
) -> None:
    """A correctly signed ID token still has to be for this issuer, client and sign-in."""
    idp.claim_overrides[claim] = value
    with pytest.raises(OIDCError):
        await authenticate(client)


@pytest.mark.parametrize(("expired_for", "accepted"), [(45, True), (90, False)])
async def test_clocks_may_differ_by_a_minute(
    client: OIDCClient, idp: IdentityProvider, expired_for: int, accepted: bool
) -> None:
    """An ID token that expired less than a minute ago is still accepted."""
    idp.claim_overrides["exp"] = utc().timestamp() - expired_for
    if accepted:
        assert (await authenticate(client))["sub"] == "subject-1"
        return
    with pytest.raises(OIDCError, match="expired"):
        await authenticate(client)


@pytest.mark.parametrize("claim", ["iss", "sub", "aud", "exp", "iat", "nonce"])
async def test_required_id_token_claims_cannot_be_left_out(
    client: OIDCClient, idp: IdentityProvider, claim: str
) -> None:
    """Every claim OpenID Connect requires in an ID token must be there."""
    idp.missing_claims.add(claim)
    with pytest.raises(OIDCError):
        await authenticate(client)


async def test_matching_token_hashes_are_accepted(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """The at_hash and c_hash of the real access token and code verify."""
    rs256 = jwt.get_algorithm_by_name("RS256")
    for name, value in (("at_hash", ACCESS_TOKEN), ("c_hash", CODE)):
        digest = rs256.compute_hash_digest(value.encode())
        idp.claim_overrides[name] = jwt.utils.base64url_encode(digest[:16]).decode()
    assert (await authenticate(client))["sub"] == "subject-1"


@pytest.mark.parametrize("algorithm", ["PS256", "ES256"])
async def test_sign_in_with_other_signature_algorithms(
    client: OIDCClient, idp: IdentityProvider, algorithm: str
) -> None:
    """A provider may sign its ID tokens with RSA-PSS or with an elliptic curve key."""
    idp.algorithm = algorithm
    if algorithm == "ES256":
        idp.signing_key = ec.generate_private_key(ec.SECP256R1())
        public_key = jwt.algorithms.ECAlgorithm.to_jwk(idp.signing_key.public_key(), as_dict=True)
        idp.published_keys = {"keys": [{**public_key, "kid": idp.kid, "alg": algorithm}]}
    assert (await authenticate(client))["sub"] == "subject-1"


@pytest.mark.parametrize("algorithm", ["HS256", "none"])
async def test_symmetric_and_unsigned_id_tokens_are_rejected(
    client: OIDCClient, idp: IdentityProvider, algorithm: str
) -> None:
    """Listing HS256 or none in discovery does not make such ID tokens acceptable."""
    claims = jwt.decode(idp.sign_id_token(), options={"verify_signature": False})
    key = "a-shared-secret-of-thirty-two-bytes!" if algorithm == "HS256" else ""
    idp.id_token = jwt.encode(claims, key, algorithm=algorithm, headers={"kid": idp.kid})
    with pytest.raises(OIDCError, match="unsupported algorithm"):
        await authenticate(client)


async def test_a_token_signed_with_another_key_is_rejected(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """A matching key ID and valid claims do not replace a valid signature."""
    idp.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(OIDCError, match="signature"):
        await authenticate(client)


@pytest.mark.parametrize("case", ["algorithm-list", "critical-extension", "malformed"])
async def test_unusable_id_token_headers_are_rejected(
    client: OIDCClient, idp: IdentityProvider, case: str
) -> None:
    """A malformed token, an algorithm that is not a name or a critical extension is refused."""
    headers = {
        "algorithm-list": {"alg": ["RS256"], "kid": idp.kid},
        "critical-extension": {"alg": "RS256", "kid": idp.kid, "crit": ["exp"]},
    }
    if case == "malformed":
        idp.id_token = "not-a-jwt"
    else:
        encoded_header = jwt.utils.base64url_encode(json_dumps(headers[case]).encode()).decode()
        idp.id_token = ".".join([encoded_header, *idp.sign_id_token().split(".")[1:]])
    with pytest.raises(OIDCError):
        await authenticate(client)


async def test_a_signed_critical_extension_is_rejected(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """A valid signature does not make a critical extension acceptable."""
    idp.header_overrides = {"crit": ["exp"]}
    with pytest.raises(OIDCError, match="critical"):
        await authenticate(client)


async def test_a_sign_in_without_a_nonce_is_refused(client: OIDCClient) -> None:
    """An empty nonce or code verifier would turn off the replay checks."""
    with pytest.raises(ValueError, match="nonce"):
        await client.authorization_url(
            redirect_uri=REDIRECT_URI, state=STATE, nonce="", code_verifier=CODE_VERIFIER
        )
    with pytest.raises(ValueError, match="nonce"):
        await client.authenticate(CODE, redirect_uri=REDIRECT_URI, nonce=NONCE, code_verifier="")


@pytest.mark.parametrize(
    "override",
    [
        {"issuer": "https://another-issuer.example/"},
        {"token_endpoint": "http://insecure.example/token"},
        {"jwks_uri": "https://user:secret@example.com/jwks"},
        {"userinfo_endpoint": "http://insecure.example/userinfo"},
        {"response_types_supported": ["token"]},
        {"code_challenge_methods_supported": ["plain"]},
        {"token_endpoint_auth_methods_supported": ["private_key_jwt"]},
        {"id_token_signing_alg_values_supported": ["HS256"]},
    ],
)
async def test_unusable_discovery_documents_are_rejected(
    client: OIDCClient, idp: IdentityProvider, override: dict[str, Any]
) -> None:
    """Discovery cannot switch issuers or turn off TLS, PKCE or the registered client auth."""
    idp.metadata_overrides.update(override)
    with pytest.raises(OIDCError):
        await client.authorization_url(
            redirect_uri=REDIRECT_URI, state=STATE, nonce=NONCE, code_verifier=CODE_VERIFIER
        )
    with pytest.raises(OIDCError):
        await authenticate(client)
    assert idp.token_requests == 0


async def test_pkce_is_sent_to_a_provider_that_names_no_challenge_methods(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """Leaving the challenge methods out of discovery does not turn PKCE off."""
    idp.metadata_overrides = {"code_challenge_methods_supported": None}
    url = URL(
        await client.authorization_url(
            redirect_uri=REDIRECT_URI, state=STATE, nonce=NONCE, code_verifier=CODE_VERIFIER
        )
    )
    assert url.query["code_challenge"] == pkce_challenge(CODE_VERIFIER)
    assert url.query["code_challenge_method"] == "S256"
    assert (await authenticate(client))["sub"] == "subject-1"
    assert idp.token_form["code_verifier"] == CODE_VERIFIER


async def test_discovery_and_keys_are_cached(client: OIDCClient, idp: IdentityProvider) -> None:
    """Sign-ins reuse the discovery document and key set."""
    await authenticate(client)
    await authenticate(client)
    assert (idp.discovery_requests, idp.keys_requests) == (1, 1)


@pytest.mark.parametrize("omit_kid", [False, True])
@pytest.mark.parametrize("new_kid", [False, True])
async def test_a_key_rotation_refreshes_the_key_set_once(
    client: OIDCClient, idp: IdentityProvider, omit_kid: bool, new_kid: bool
) -> None:
    """After a rotation, a token with a new, reused or missing key ID still verifies."""
    await authenticate(client)
    idp.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    if new_kid:
        idp.kid = "rotated-key"
    idp.id_token = sign_with(idp, idp.key, omit_kid=omit_kid)
    assert (await authenticate(client))["sub"] == "subject-1"
    assert (idp.discovery_requests, idp.keys_requests) == (1, 2)


async def test_forged_tokens_cannot_make_every_sign_in_fetch_the_keys(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """Concurrent tokens with bad signatures share one refresh and stay rejected."""
    await authenticate(client)
    idp.id_token = sign_with(idp, rsa.generate_private_key(public_exponent=65537, key_size=2048))
    results = await asyncio.gather(
        *(authenticate(client) for _ in range(6)), return_exceptions=True
    )
    assert all(isinstance(result, OIDCError) for result in results)
    assert idp.keys_requests == 2
    idp.published_keys = {"keys": []}
    idp.kid = "unpublished-key"
    idp.id_token = None
    for _ in range(3):
        with pytest.raises(OIDCError, match="no single key"):
            await authenticate(client)
    assert idp.keys_requests == 2


async def test_invalid_claims_do_not_refresh_the_keys(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """A correctly signed token with a wrong audience fails without fetching the keys again."""
    await authenticate(client)
    idp.claim_overrides["aud"] = "another-client"
    with pytest.raises(OIDCError):
        await authenticate(client)
    assert idp.keys_requests == 1


@pytest.mark.parametrize("published", ["none", "two"])
async def test_a_key_set_without_exactly_one_match_is_rejected(
    client: OIDCClient, idp: IdentityProvider, published: str
) -> None:
    """The key that verifies a token is never guessed from several candidates."""
    public_key = jwt.algorithms.RSAAlgorithm.to_jwk(idp.key.public_key(), as_dict=True)
    public_key.update({"kid": idp.kid, "alg": "RS256", "use": "sig"})
    idp.published_keys = {"keys": [] if published == "none" else [public_key, public_key]}
    with pytest.raises(OIDCError, match="no single key"):
        await authenticate(client)
    assert idp.keys_requests == 2


async def test_a_key_for_another_kind_of_signature_is_not_a_candidate(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """A token without a key ID finds its key next to one that signs in another way."""
    rsa_key = jwt.algorithms.RSAAlgorithm.to_jwk(idp.key.public_key(), as_dict=True)
    ec_key = jwt.algorithms.ECAlgorithm.to_jwk(
        ec.generate_private_key(ec.SECP256R1()).public_key(), as_dict=True
    )
    idp.published_keys = {"keys": [{**rsa_key, "kid": idp.kid}, {**ec_key, "kid": "ec-key"}]}
    idp.id_token = sign_with(idp, idp.key, omit_kid=True)
    assert (await authenticate(client))["sub"] == "subject-1"
    assert idp.keys_requests == 1


@pytest.mark.parametrize("other", [{"use": "enc"}, {"key_ops": ["encrypt"]}, {"alg": "RS512"}])
async def test_a_key_for_another_use_is_not_a_candidate(
    client: OIDCClient, idp: IdentityProvider, other: dict[str, Any]
) -> None:
    """A token without a key ID finds its key next to one that is not for its signature."""
    signing_key = jwt.algorithms.RSAAlgorithm.to_jwk(idp.key.public_key(), as_dict=True)
    other_key = jwt.algorithms.RSAAlgorithm.to_jwk(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key(), as_dict=True
    )
    idp.published_keys = {"keys": [{**other_key, **other}, signing_key]}
    idp.id_token = sign_with(idp, idp.key, omit_kid=True)
    assert (await authenticate(client))["sub"] == "subject-1"


async def test_a_failed_key_refresh_keeps_the_keys_it_has(
    client: OIDCClient, idp: IdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sign-ins verify with the last key set while the provider can not serve a new one."""
    monkeypatch.setattr("music_assistant.helpers.oidc.KEYS_TTL", 0)
    await authenticate(client)
    idp.published_keys = {"keys": "none"}
    assert (await authenticate(client))["sub"] == "subject-1"
    assert (await authenticate(client))["sub"] == "subject-1"
    assert idp.keys_requests == 2


async def test_a_first_sign_in_needs_a_key_set(client: OIDCClient, idp: IdentityProvider) -> None:
    """Without any key set there is nothing to verify an ID token with."""
    idp.published_keys = {"keys": "none"}
    with pytest.raises(OIDCError, match="key set"):
        await authenticate(client)


async def test_userinfo_fills_in_profile_claims_the_id_token_leaves_out(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """Profile claims come from UserInfo only when absent from the signed ID token."""
    idp.missing_claims.add("preferred_username")
    claims = await authenticate(client)
    assert claims["preferred_username"] == "profile-listener"
    assert claims["name"] == "A Listener"
    assert (claims["email"], claims["email_verified"]) == ("listener@example.com", True)
    assert idp.userinfo_requests == 1


async def test_userinfo_for_another_subject_is_rejected(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """UserInfo cannot mix another account's profile into the sign-in."""
    idp.missing_claims.add("preferred_username")
    idp.userinfo_subject = "someone-else"
    with pytest.raises(OIDCError, match="subject"):
        await authenticate(client)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, b'{"error": "invalid_grant"}'),
        (302, b""),
        (200, b"not json"),
        (200, b'["a list"]'),
        (200, b'{"access_token": "only-an-access-token", "token_type": "Bearer"}'),
        (200, b'{"id_token": "x", "access_token": "y", "token_type": "mac"}'),
        (200, b'{"id_token": "x", "access_token": "y", "token_type": "Bearer", "error": "e"}'),
        (200, b'{"padding": "' + b"x" * (1024 * 1024) + b'"}'),
    ],
)
async def test_failed_or_invalid_token_responses_raise(
    client: OIDCClient, idp: IdentityProvider, status: int, body: bytes
) -> None:
    """Every way the token endpoint can fail is reported as a failed sign-in."""
    idp.token_status, idp.token_body = status, body
    with pytest.raises(OIDCError):
        await authenticate(client)


async def test_a_too_large_token_response_is_refused(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """An answer over the size limit is refused, also when the tokens in it are valid."""
    idp.token_body = json_dumps(
        {
            "id_token": idp.sign_id_token(),
            "access_token": ACCESS_TOKEN,
            "token_type": "Bearer",
            "padding": "x" * 1024 * 1024,
        }
    ).encode()
    with pytest.raises(OIDCError, match="more than"):
        await authenticate(client)


async def test_a_redirect_of_the_token_request_is_not_followed(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """The code and the client secret only go to the endpoint that discovery names."""
    idp.metadata_overrides = {"token_endpoint": f"{idp.issuer}moved-token"}
    with pytest.raises(OIDCError, match="HTTP 307"):
        await authenticate(client)
    assert idp.token_requests == 0


async def test_an_unreadable_answer_does_not_expose_the_credentials(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """The error for an answer that can not be read leaves out the request headers."""
    idp.metadata_overrides = {"token_endpoint": f"{idp.issuer}unreadable-token"}
    with pytest.raises(OIDCError, match="could not be reached") as err:
        await authenticate(client)
    assert "Authorization" not in str(err.value)
    assert encode_basic_auth(CLIENT_ID, CLIENT_SECRET) not in str(err.value)


async def test_an_unreachable_provider_raises() -> None:
    """A provider that cannot be reached is reported as a failed sign-in."""
    async with ClientSession() as session:
        client = OIDCClient(session, "https://127.0.0.1:9/issuer/", CLIENT_ID, CLIENT_SECRET)
        with pytest.raises(OIDCError, match="could not be reached") as err:
            await authenticate(client)
        assert err.value.reason is OIDCErrorReason.UNREACHABLE


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        (
            {"token_status": 400, "token_body": b'{"error": "invalid_grant"}'},
            OIDCErrorReason.TOKEN_EXCHANGE,
        ),
        (
            {"token_body": b'{"access_token": "only-an-access-token", "token_type": "Bearer"}'},
            OIDCErrorReason.TOKEN_EXCHANGE,
        ),
        ({"claim_overrides": {"aud": "another-client"}}, OIDCErrorReason.ID_TOKEN),
        ({"published_keys": {"keys": []}}, OIDCErrorReason.ID_TOKEN),
        ({"published_keys": {"keys": "none"}}, OIDCErrorReason.KEYS_UNAVAILABLE),
        (
            {"missing_claims": {"preferred_username"}, "userinfo_subject": "someone-else"},
            OIDCErrorReason.USERINFO,
        ),
        (
            {"missing_claims": {"preferred_username"}, "userinfo_status": 403},
            OIDCErrorReason.USERINFO,
        ),
        (
            {"missing_claims": {"preferred_username"}, "userinfo_status": 503},
            OIDCErrorReason.UNREACHABLE,
        ),
        ({"token_status": 502, "token_body": b"Bad Gateway"}, OIDCErrorReason.UNREACHABLE),
        (
            {"metadata_overrides": {"token_endpoint_auth_methods_supported": ["private_key_jwt"]}},
            OIDCErrorReason.CLIENT_AUTH_UNSUPPORTED,
        ),
        (
            {"metadata_overrides": {"code_challenge_methods_supported": ["plain"]}},
            OIDCErrorReason.NO_PKCE,
        ),
    ],
    ids=[
        "code_refused",
        "no_id_token",
        "id_token_for_another_client",
        "no_matching_key",
        "no_key_set",
        "userinfo_of_another_subject",
        "userinfo_refused",
        "userinfo_failing",
        "token_endpoint_failing",
        "client_auth_not_supported",
        "discovery_changed",
    ],
)
async def test_a_failed_sign_in_tells_why(
    client: OIDCClient, idp: IdentityProvider, changes: dict[str, Any], reason: OIDCErrorReason
) -> None:
    """
    Every way a sign-in can fail has a reason to explain it with.

    :param changes: What the identity provider does differently.
    :param reason: The expected reason.
    """
    for name, value in changes.items():
        setattr(idp, name, value)
    with pytest.raises(OIDCError) as err:
        await authenticate(client)
    assert err.value.reason is reason


async def test_a_refusal_carries_the_error_the_provider_gave(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """What the provider refused the code with is in the message, on one line."""
    idp.token_status = 400
    idp.token_body = json_dumps(
        {"error": "invalid_client", "error_description": "Unknown client\nor secret"}
    ).encode()
    with pytest.raises(OIDCError) as err:
        await authenticate(client)
    message = str(err.value)
    assert "HTTP 400: 'invalid_client'" in message
    assert "Unknown client" in message
    assert "\n" not in message


@pytest.mark.parametrize(
    ("issuer", "secret", "kwargs", "error"),
    [
        ("http://idp.example/", CLIENT_SECRET, {}, "issuer"),
        ("https://idp.example/?tenant=1", CLIENT_SECRET, {}, "issuer"),
        ("https://idp.example/", "", {}, "client secret"),
        (
            "https://idp.example/",
            CLIENT_SECRET,
            {"client_auth_method": "private_key_jwt"},
            "client authentication method",
        ),
        ("https://idp.example/", CLIENT_SECRET, {"scopes": 'profile "email"'}, "scopes"),
    ],
)
def test_invalid_client_configuration_is_rejected(
    issuer: str, secret: str, kwargs: dict[str, Any], error: str
) -> None:
    """A client is only created for an https issuer, a usable auth method and valid scopes."""
    with pytest.raises(ValueError, match=error):
        OIDCClient(None, issuer, CLIENT_ID, secret, **kwargs)  # type: ignore[arg-type]


async def test_extra_claims_are_read_from_userinfo(
    client: OIDCClient, idp: IdentityProvider
) -> None:
    """A claim that was asked for is added, whatever its type; others are left out."""
    idp.userinfo_overrides = {"groups": ["family"], "department": "music"}
    claims = await client.authenticate(
        CODE,
        redirect_uri=REDIRECT_URI,
        nonce=NONCE,
        code_verifier=CODE_VERIFIER,
        extra_claims=("groups", "missing"),
    )
    assert claims["groups"] == ["family"]
    assert claims["preferred_username"] == "listener"
    assert not {"department", "missing"} & claims.keys()


@pytest.mark.parametrize(
    ("id_token_claims", "email", "email_verified"),
    [
        ({}, "listener@example.com", True),
        ({"email": "listener@example.com"}, "listener@example.com", True),
        ({"email": "other@example.com"}, "other@example.com", None),
        ({"email_verified": True}, "listener@example.com", False),
    ],
    ids=["userinfo_only", "same_address", "other_address", "verified_without_address"],
)
async def test_an_address_is_only_verified_by_the_claims_it_came_with(
    client: OIDCClient,
    idp: IdentityProvider,
    id_token_claims: dict[str, Any],
    email: str,
    email_verified: bool | None,
) -> None:
    """
    The email_verified of one address never counts for another one.

    :param id_token_claims: What the ID token says about the address.
    :param email: The expected address.
    :param email_verified: The expected email_verified claim, None for no claim.
    """
    idp.missing_claims = {"preferred_username"}
    idp.claim_overrides = id_token_claims
    if email_verified is False:
        idp.userinfo_overrides = {"email_verified": False}
    claims = await authenticate(client)
    assert claims["email"] == email
    assert claims.get("email_verified") is email_verified


@pytest.mark.parametrize("trailing_slash", [True, False])
async def test_discover_returns_the_issuer_as_published(
    idp: IdentityProvider, trailing_slash: bool
) -> None:
    """
    The document is found with or without the trailing slash of the issuer.

    :param trailing_slash: Whether the issuer is entered with its trailing slash.
    """
    issuer = idp.issuer if trailing_slash else idp.issuer.rstrip("/")
    metadata = await discover(idp.session, issuer)
    assert metadata["issuer"] == idp.issuer


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"issuer": "https://another-issuer.example/"}, OIDCErrorReason.MISMATCH),
        ({"issuer": None}, OIDCErrorReason.MISMATCH),
        ({"token_endpoint": None}, OIDCErrorReason.MISSING_ENDPOINTS),
        ({"jwks_uri": "http://idp.example/jwks"}, OIDCErrorReason.MISSING_ENDPOINTS),
        ({"userinfo_endpoint": "http://idp.example/me"}, OIDCErrorReason.MISSING_ENDPOINTS),
        ({"response_types_supported": ["id_token"]}, OIDCErrorReason.NO_CODE_FLOW),
        ({"code_challenge_methods_supported": ["plain"]}, OIDCErrorReason.NO_PKCE),
        (
            {"id_token_signing_alg_values_supported": ["HS256"]},
            OIDCErrorReason.NO_SIGNING_ALGORITHM,
        ),
    ],
)
async def test_discover_tells_why_a_provider_can_not_be_used(
    idp: IdentityProvider, overrides: dict[str, Any], reason: OIDCErrorReason
) -> None:
    """
    Every unusable discovery document has a reason to show to the user.

    :param overrides: What is different in the discovery document.
    :param reason: The expected reason.
    """
    idp.metadata_overrides = overrides
    with pytest.raises(OIDCError) as err:
        await discover(idp.session, idp.issuer)
    assert err.value.reason is reason


@pytest.mark.parametrize(
    "issuer",
    [
        "https://idp.example:port/",
        "http://idp.example/",
        "https://idp.example/?tenant=home",
        "https://user@idp.example/",
        "idp.example",
        "",
    ],
)
async def test_discover_asks_nothing_of_an_issuer_it_can_not_use(
    idp: IdentityProvider, issuer: str
) -> None:
    """
    An issuer the client would refuse is turned down before anything is requested.

    :param issuer: The issuer as entered.
    """
    with pytest.raises(OIDCError) as err:
        await discover(idp.session, issuer)
    assert err.value.reason is OIDCErrorReason.INVALID_URL
    assert idp.discovery_requests == 0


async def test_discover_needs_a_provider_with_readable_keys(idp: IdentityProvider) -> None:
    """No provider, no document and no key set each have a reason of their own."""
    with pytest.raises(OIDCError) as err:
        await discover(idp.session, "https://127.0.0.1:1/")
    assert err.value.reason is OIDCErrorReason.UNREACHABLE
    with pytest.raises(OIDCError) as err:
        await discover(idp.session, f"{idp.issuer}nothing-here")
    assert err.value.reason is OIDCErrorReason.INVALID_DOCUMENT
    idp.published_keys = {"keys": "none"}
    with pytest.raises(OIDCError) as err:
        await discover(idp.session, idp.issuer)
    assert err.value.reason is OIDCErrorReason.KEYS_UNAVAILABLE


async def test_discover_counts_a_failing_key_endpoint_as_an_unreachable_provider(
    idp: IdentityProvider,
) -> None:
    """A key endpoint that fails says that the provider is down, not that its keys are wrong."""
    idp.keys_status = 503
    with pytest.raises(OIDCError) as err:
        await discover(idp.session, idp.issuer)
    assert err.value.reason is OIDCErrorReason.UNREACHABLE


@pytest.mark.parametrize(
    ("supported", "has_secret", "expected"),
    [
        (["client_secret_post", "client_secret_basic", "none"], True, "client_secret_basic"),
        (["client_secret_post", "none"], True, "client_secret_post"),
        (["private_key_jwt"], True, None),
        (["client_secret_basic", "none"], False, "none"),
        (["client_secret_basic"], False, "none"),
        (None, True, "client_secret_basic"),
        (None, False, "none"),
    ],
)
def test_select_client_auth_method(
    supported: list[str] | None, has_secret: bool, expected: str | None
) -> None:
    """
    The client authenticates in the best way that the provider supports.

    :param supported: The methods in the discovery document, None when it names none.
    :param has_secret: Whether the client has a secret.
    :param expected: The expected method.
    """
    metadata = {} if supported is None else {"token_endpoint_auth_methods_supported": supported}
    assert select_client_auth_method(metadata, has_secret=has_secret) == expected


@pytest.mark.parametrize(
    ("always_sent", "response_issuer", "accepted"),
    [
        (False, None, True),
        (True, None, False),
        (False, "https://another-issuer.example/", False),
        (True, "own", True),
    ],
)
async def test_check_response_issuer(
    client: OIDCClient,
    idp: IdentityProvider,
    always_sent: bool,
    response_issuer: str | None,
    accepted: bool,
) -> None:
    """
    A response of another provider is refused, as is a missing issuer that should be there.

    :param always_sent: Whether the provider says that it always names its issuer.
    :param response_issuer: The issuer in the response, "own" for the right one.
    :param accepted: Whether the response is accepted.
    """
    idp.metadata_overrides = {"authorization_response_iss_parameter_supported": always_sent}
    issuer = idp.issuer if response_issuer == "own" else response_issuer
    if accepted:
        await client.check_response_issuer(issuer)
        return
    with pytest.raises(OIDCError, match="issuer") as err:
        await client.check_response_issuer(issuer)
    assert err.value.reason is OIDCErrorReason.RESPONSE_ISSUER
