"""Tests for the auth provider base class and its wiring into the server."""

from __future__ import annotations

import asyncio
import html
import json
import re
from dataclasses import replace
from importlib import resources
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.auth import AuthProviderType, SignInMethod, User, UserRole
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import CoreState, EventType, ProviderType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import CONF_PROVIDERS, HOMEASSISTANT_SYSTEM_USER
from music_assistant.controllers.webserver import WebserverController
from music_assistant.controllers.webserver.controller import SIGN_IN_CONSENT_HEADERS
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    _parse_provider_user_arg,
    set_current_user,
)
from music_assistant.controllers.webserver.helpers.auth_providers import (
    AuthFailure,
    AuthResult,
)
from music_assistant.controllers.webserver.helpers.login_flow import (
    MAX_AUTHORIZATION_CODES,
    AuthTransport,
    ExternalIdentity,
    LoginFlowError,
    PendingLogin,
)
from music_assistant.helpers.pkce import pkce_challenge
from music_assistant.mass import MusicAssistant
from music_assistant.models.auth_provider import AuthProvider, ProvisioningSettings
from music_assistant.testing import full_mass_context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from pathlib import Path

    from music_assistant_models.event import MassEvent

    from music_assistant.controllers.webserver.auth import AuthenticationManager

ISSUER = "https://idp.example"
DOMAIN = "fake_auth"
INSTANCE_ID = f"{DOMAIN}--test"
# the PKCE code verifier of a remote app
CLIENT_VERIFIER = "client-verifier-" + "v" * 40
# where a client on a direct connection returns to: a trusted address, and one of another site
TRUSTED_RETURN_URL = "http://192.168.1.50:8095/?view=login#/home"
APP_RETURN_URL = "musicassistant://auth/callback"
EXTERNAL_RETURN_URL = 'https://other.example.com:8443/app?a=1&b="2"#/home'
# the English texts that translated clients show, which the reason of a refusal has as well
SOURCE_ERRORS: dict[str, str] = json.loads(
    resources.files("music_assistant").joinpath("strings.json").read_text(encoding="utf-8")
)["errors"]
STORED_CONF = {"type": "auth", "domain": DOMAIN, "instance_id": INSTANCE_ID, "enabled": True}


class FakeAuthProvider(AuthProvider):
    """Auth provider that signs nobody in, for tests."""

    state_at_init: CoreState | None = None

    async def handle_async_init(self) -> None:
        """Record the server state the provider is set up in."""
        self.state_at_init = self.mass.state

    async def build_authorization_url(self, pending: PendingLogin) -> str:
        """Return a fixed authorization URL."""
        return f"https://idp.example/authorize?state={pending.state}"

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> ExternalIdentity:
        """Refuse every sign-in."""
        raise LoginFlowError("login_failed")


class UnavailableAuthProvider(FakeAuthProvider):
    """Auth provider that can not be used right now."""

    @property
    def sign_in_available(self) -> bool:
        """Return that the method is not available."""
        return False

    @property
    def unavailable_reason(self) -> str | None:
        """Return why the method is not available."""
        return "idp_unreachable"


class RelabelledAuthProvider(FakeAuthProvider):
    """Auth provider with its own sign-in method id, type and button label."""

    @property
    def sign_in_method_id(self) -> str:
        """Return a fixed sign-in method id."""
        return "fixed_id"

    @property
    def login_provider_type(self) -> str:
        """Return a type that differs from the provider domain."""
        return "fixed_type"

    @property
    def sign_in_label(self) -> str:
        """Return a button label that differs from the provider name."""
        return "Company login"


class HomeAssistantTypeAuthProvider(FakeAuthProvider):
    """Auth provider that clients know as the Home Assistant sign-in."""

    @property
    def login_provider_type(self) -> str:
        """Return the type of the Home Assistant sign-in."""
        return AuthProviderType.HOME_ASSISTANT.value


class IdentityAuthProvider(FakeAuthProvider):
    """Auth provider that signs in the identity a test gives it."""

    identity: ExternalIdentity | None = None
    provisioning_settings: ProvisioningSettings = ProvisioningSettings()

    @property
    def sign_in_method_id(self) -> str:
        """Return a fixed sign-in method id."""
        return "idp"

    @property
    def provisioning(self) -> ProvisioningSettings:
        """Return the provisioning of the test."""
        return self.provisioning_settings

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> ExternalIdentity:
        """Return the identity of the test, or refuse when there is none."""
        if self.identity is None:
            raise LoginFlowError("idp_refused", "The identity provider refused")
        return self.identity


def _manifest() -> ProviderManifest:
    return ProviderManifest.from_dict(
        {
            "type": "auth",
            "domain": DOMAIN,
            "name": "Fake sign-in",
            "description": "Signs nobody in",
            "codeowners": [],
            "icon": "mdi-key",
            "multi_instance": True,
        }
    )


def _conf() -> ProviderConfig:
    return ProviderConfig(
        values={}, type=ProviderType.AUTH, domain=DOMAIN, instance_id=INSTANCE_ID, enabled=True
    )


def _start_pending(mass: MusicAssistant, provider_id: str) -> PendingLogin:
    return mass.webserver.auth.pending_logins.start(
        provider_id, AuthTransport.DIRECT, "http://localhost/callback", "v" * 43
    )


@pytest.fixture
def mass_auth(mass_minimal: MusicAssistant) -> MusicAssistant:
    """Return a minimal server with an auth manager and no library."""
    mass_minimal.webserver = WebserverController(mass_minimal)
    mass_minimal.music = MagicMock(unschedule_provider_sync=AsyncMock())
    mass_minimal.discovery = MagicMock(run_provider_discovery=AsyncMock())
    return mass_minimal


@pytest.fixture
async def idp(mass_auth: MusicAssistant) -> AsyncGenerator[IdentityAuthProvider]:
    """Load an identity provider on a server whose auth manager is set up."""
    webserver = mass_auth.webserver
    webserver.config = await mass_auth.config.get_core_config("webserver")
    webserver._auto_base_url = "{0.scheme}://{0.netloc}".format(urlsplit(TRUSTED_RETURN_URL))
    # creating a user migrates playlog rows through the music controller
    music = MagicMock(unschedule_provider_sync=AsyncMock())
    music.database.execute = AsyncMock()
    music.database.commit = AsyncMock()
    mass_auth.music = music
    await webserver.auth.setup()
    provider = IdentityAuthProvider(mass_auth, _manifest(), _conf())
    provider.available = True
    mass_auth._providers[INSTANCE_ID] = provider
    try:
        yield provider
    finally:
        set_current_user(None)
        mass_auth._providers.pop(INSTANCE_ID, None)
        await webserver.auth.close()


async def test_get_sign_in_method(mass_auth: MusicAssistant) -> None:
    """The base class builds the sign-in method from the provider's members."""
    provider = FakeAuthProvider(mass_auth, _manifest(), _conf())
    assert await provider.get_sign_in_method() == SignInMethod(
        provider_id=INSTANCE_ID,
        provider_type=DOMAIN,
        name="Fake sign-in",
        icon="mdi-key",
        requires_redirect=True,
        available=True,
        unavailable_reason=None,
        supports_remote_app=False,
    )

    unavailable = UnavailableAuthProvider(mass_auth, _manifest(), _conf())
    method = await unavailable.get_sign_in_method()
    assert not method.available
    assert method.unavailable_reason == "idp_unreachable"

    relabelled = RelabelledAuthProvider(mass_auth, _manifest(), _conf())
    method = await relabelled.get_sign_in_method()
    assert method.provider_id == "fixed_id"
    assert method.provider_type == "fixed_type"
    assert method.name == "Company login"


async def test_login_provider_listing_has_the_type_and_the_label(
    idp: IdentityAuthProvider,
) -> None:
    """The login page gets a type that every instance shares, and the label of the button."""
    assert {
        "provider_id": "idp",
        "provider_type": DOMAIN,
        "name": "Fake sign-in",
        "icon": "mdi-key",
        "requires_redirect": True,
        "supports_remote_app": False,
    } in await idp.mass.webserver.auth.get_login_providers()


async def test_login_provider_listing_has_a_stable_order(idp: IdentityAuthProvider) -> None:
    """Home Assistant follows the password sign-in, whatever the order the providers loaded in."""
    for provider_class, instance_id, name in (
        (FakeAuthProvider, "c", "Zulu"),
        (FakeAuthProvider, "b", "alpha"),
        (FakeAuthProvider, "a", "Alpha"),
        (HomeAssistantTypeAuthProvider, "z", "Zulu Home Assistant"),
    ):
        conf = replace(_conf(), instance_id=instance_id, name=name)
        provider = provider_class(idp.mass, _manifest(), conf)
        provider.available = True
        idp.mass._providers[instance_id] = provider

    listed = await idp.mass.webserver.auth.get_login_providers()

    assert [entry["provider_id"] for entry in listed] == ["builtin", "z", "a", "b", "idp", "c"]


async def test_load_and_unload_notify_the_auth_manager(mass_auth: MusicAssistant) -> None:
    """Load and unload fire the event, and unload drops only that provider's sign-ins."""
    mass_auth.config.set(f"{CONF_PROVIDERS}/{INSTANCE_ID}", dict(STORED_CONF))
    events: list[MassEvent] = []
    mass_auth.subscribe(events.append, EventType.AUTH_SIGNIN_METHODS_UPDATED)
    auth = mass_auth.webserver.auth
    provider = FakeAuthProvider(mass_auth, _manifest(), _conf())

    with patch.object(auth, "on_auth_provider_changed", wraps=auth.on_auth_provider_changed) as spy:
        await mass_auth._register_loaded_provider(provider, _conf())
        await mass_auth._tracked_tasks[f"post_load_provider_{INSTANCE_ID}"]
        await asyncio.sleep(0)
        spy.assert_called_once_with(INSTANCE_ID, loaded=True)
        assert len(events) == 1
        assert events[0].data is None

        own = _start_pending(mass_auth, INSTANCE_ID)
        other = _start_pending(mass_auth, "other--provider")
        await mass_auth.unload_provider(INSTANCE_ID)
        await asyncio.sleep(0)
        spy.assert_called_with(INSTANCE_ID, loaded=False)

    assert len(events) == 2
    assert auth.pending_logins.pop(own.state) is None
    assert auth.pending_logins.pop(other.state) is other


@pytest.mark.parametrize("safe_mode", [False, True])
async def test_auth_provider_loads_before_running(tmp_path: Path, safe_mode: bool) -> None:
    """An enabled auth provider is loaded before the server runs, in safe mode too."""
    data_path = tmp_path / "data"
    data_path.mkdir()
    settings = {CONF_PROVIDERS: {INSTANCE_ID: STORED_CONF}}
    (data_path / "settings.json").write_text(json.dumps(settings))
    module = MagicMock()
    module.setup = AsyncMock(
        side_effect=lambda mass, manifest, config: FakeAuthProvider(mass, manifest, config)
    )
    original_load_manifests = MusicAssistant._MusicAssistant__load_provider_manifests  # type: ignore[attr-defined]

    async def load_manifests(self: MusicAssistant) -> None:
        await original_load_manifests(self)
        self._provider_manifests[DOMAIN] = _manifest()

    with (
        patch.object(MusicAssistant, "_MusicAssistant__load_provider_manifests", load_manifests),
        patch("music_assistant.mass.load_provider_module", AsyncMock(return_value=module)),
    ):
        async with full_mass_context(tmp_path, safe_mode=safe_mode) as mass:
            provider = mass.get_provider(INSTANCE_ID)
            assert isinstance(provider, FakeAuthProvider)
            assert provider.state_at_init not in (None, CoreState.RUNNING)


async def test_redirect_sign_in_refuses_an_unknown_method(idp: IdentityAuthProvider) -> None:
    """A sign-in for a method id no loaded auth provider offers is neither started nor completed."""
    auth = idp.mass.webserver.auth
    pending = _start_pending(idp.mass, "unloaded--provider")

    # the instance id is not the sign-in method id
    for method_id in ("unknown", INSTANCE_ID):
        assert await auth.get_authorization_url(method_id) is None
        result = await auth.get_auth_url(method_id)
        assert result["authorization_url"] is None
    callback = await auth.handle_oauth_callback("code", pending.state)

    assert callback == AuthResult(success=False, error="Invalid provider")
    assert not auth.pending_logins._pending._entries


async def test_a_sign_in_that_can_not_start_tells_why(idp: IdentityAuthProvider) -> None:
    """What keeps a provider from starting a sign-in reaches the client."""
    auth = idp.mass.webserver.auth
    refusal = LoginFlowError("idp_unreachable", "The identity provider is not available")
    request = make_mocked_request("GET", "/auth/authorize?provider_id=idp")

    with patch.object(idp, "build_authorization_url", AsyncMock(side_effect=refusal)):
        with pytest.raises(LoginFlowError):
            await auth.get_authorization_url("idp")
        result = await auth.get_auth_url("idp")
        response = await idp.mass.webserver._handle_auth_authorize(request)

    assert result == {
        "authorization_url": None,
        "error": "The identity provider is not available",
        "translation_key": "idp_unreachable",
    }
    assert response.status == 400
    assert response.text == "The identity provider is not available"
    assert not auth.pending_logins._pending._entries


async def test_redirect_sign_in_dispatches_to_the_auth_provider(
    idp: IdentityAuthProvider,
) -> None:
    """A redirect sign-in is started and completed by the auth provider of its method id."""
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice", display_name="Alice")
    idp.identity = _identity("sub-alice", username="alice", display_name="Alice at the IdP")
    # stored by an earlier instance of the provider
    await auth.identities.add_identity(user.user_id, "idp--removed", idp.identity)

    started = await auth.get_authorization_url("idp")
    assert started is not None
    auth_url, pending = started
    assert auth_url == f"https://idp.example/authorize?state={pending.state}"
    assert pending.provider_id == INSTANCE_ID
    assert pending.purpose == "login"
    assert pending.redirect_uri.endswith("/auth/callback")
    result = await auth.handle_oauth_callback("idp_code", pending.state)

    assert result.success
    assert result.provider_id == "idp"
    assert result.user is not None
    assert result.user.user_id == user.user_id
    # the profile of a user is its own, a sign-in only updates what is stored of the identity
    assert result.user.display_name == "Alice"
    stored = await auth.identities.get_identity(ISSUER, "sub-alice")
    assert stored is not None
    assert stored.display_name == "Alice at the IdP"
    assert stored.provider_id == INSTANCE_ID
    assert stored.last_login_at is not None


@pytest.mark.parametrize("query_provider_id", [None, "idp", "other", "stale"])
async def test_callback_completes_with_the_provider_of_its_state(
    idp: IdentityAuthProvider, query_provider_id: str | None
) -> None:
    """
    The callback is completed by the provider its state was started with, never another.

    :param query_provider_id: The provider_id query on the callback, if any.
    """
    mass = idp.mass
    auth = mass.webserver.auth
    user = await auth.create_user(username="alice")
    idp.identity = _identity("sub-alice")
    await auth.identities.add_identity(user.user_id, INSTANCE_ID, idp.identity)
    other = MagicMock(
        spec=AuthProvider,
        instance_id="other--provider",
        sign_in_method_id="other",
        available=True,
        unloading=False,
    )
    other.complete_authorization = AsyncMock(side_effect=LoginFlowError("wrong provider"))
    mass._providers["other--provider"] = other
    started = await auth.get_authorization_url("idp")
    assert started is not None
    query = f"code=idp_code&state={started[1].state}"
    if query_provider_id:
        query += f"&provider_id={query_provider_id}"
    request = make_mocked_request("GET", f"/auth/callback?{query}", app=web.Application())

    try:
        with patch.object(auth, "create_token", AsyncMock(return_value="token")) as create_token:
            response = await mass.webserver._handle_auth_callback(request)
    finally:
        mass._providers.pop("other--provider")

    assert response.status == 200
    other.complete_authorization.assert_not_awaited()
    create_token.assert_awaited_once()
    assert create_token.await_args is not None
    signed_in_user, device_name = create_token.await_args.args
    assert signed_in_user.user_id == user.user_id
    assert device_name == "OAuth (idp)"


async def test_unload_drops_a_sign_in_started_with_the_method_id(
    idp: IdentityAuthProvider,
) -> None:
    """A sign-in a client started with the method id is gone once its provider unloads."""
    mass = idp.mass
    auth = mass.webserver.auth
    mass.config.set(f"{CONF_PROVIDERS}/{INSTANCE_ID}", dict(STORED_CONF))
    started = await auth.get_authorization_url("idp")
    assert started is not None
    auth.authorization_codes.issue(started[1], _identity("sub-1"))

    await mass.unload_provider(INSTANCE_ID)

    assert auth.pending_logins.pop(started[1].state) is None
    assert not auth.authorization_codes._codes._entries


@pytest.mark.parametrize(
    ("identity", "error", "translation_key"),
    [
        (None, "The identity provider refused", "idp_refused"),
        (
            ExternalIdentity(provider_type=AuthProviderType.OIDC, issuer="i", subject="s"),
            SOURCE_ERRORS["login_no_account"],
            "login_no_account",
        ),
    ],
    ids=["provider_refusal", "no_account"],
)
async def test_app_sign_in_passes_on_a_refusal(
    idp: IdentityAuthProvider,
    identity: ExternalIdentity | None,
    error: str,
    translation_key: str,
) -> None:
    """
    A refused remote app sign-in reports why, with the translation key of the reason.

    :param identity: The identity the provider returns, None when it refuses.
    :param error: The expected error.
    :param translation_key: The expected translation key.
    """
    idp.identity = identity
    auth = idp.mass.webserver.auth
    verifier = "client-verifier-" + "v" * 40
    pending = auth.pending_logins.start(
        INSTANCE_ID,
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        "v" * 43,
        redirect_target="app",
        client_code_challenge=pkce_challenge(verifier),
    )

    result = await auth.exchange_authorization_code(pending.state, "idp_code", verifier)

    assert isinstance(result, AuthFailure)
    assert result.error == error
    assert result.translation_key == translation_key
    assert await auth.list_users() == []


@pytest.mark.parametrize(
    "email", [None, "alice@example.com"], ids=["same_username", "unverified_email"]
)
async def test_a_username_or_an_unverified_email_never_links(
    idp: IdentityAuthProvider, email: str | None
) -> None:
    """
    An identity that only shares a username or an unverified email with a user is refused.

    :param email: The email address of the identity, which its provider did not verify.
    """
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    await auth.update_user(user, email="alice@example.com")

    result = await _sign_in(idp, _identity("sub-1", username="alice", email=email))

    assert result == AuthResult(success=False, error=SOURCE_ERRORS["login_no_account"])
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None
    assert len(await auth.list_users()) == 1


async def test_a_verified_email_links_the_identity_to_its_user(idp: IdentityAuthProvider) -> None:
    """The first sign-in links by the verified email address, later ones find the identity."""
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice", display_name="Alice")
    await auth.update_user(user, email="alice@example.com")

    first = await _sign_in(
        idp, _identity("sub-1", email=" Alice@Example.com", email_verified=True, username="al")
    )
    later = await _sign_in(idp, _identity("sub-1", email="other@example.com", email_verified=True))

    assert first.user is not None
    assert later.user is not None
    assert first.user.user_id == later.user.user_id == user.user_id
    assert first.user.username == "alice"
    stored = await auth.identities.get_identity(ISSUER, "sub-1")
    assert stored is not None
    assert stored.user_id == user.user_id
    assert stored.provider_id == INSTANCE_ID
    assert stored.email == "other@example.com"
    assert len(await auth.list_users()) == 1


async def test_a_user_created_without_a_password_signs_in_with_its_verified_email(
    idp: IdentityAuthProvider,
) -> None:
    """The first sign-in finds the user, which then lists the id that sign-in starts with."""
    auth = idp.mass.webserver.auth
    user = await auth.create_user_with_api("alice", email="alice@example.com")

    result = await _sign_in(idp, _identity("sub-1", email="alice@example.com", email_verified=True))

    assert result.user is not None
    assert result.user.user_id == user.user_id
    assert not result.user.has_password
    for login_methods in (["idp"], ["password", "idp"]):
        user_info = await auth.get_user_info(user.user_id)
        assert user_info is not None
        assert user_info.login_methods == login_methods
        assert [listed.login_methods for listed in await auth.list_users()] == [login_methods]
        await auth.link_user_to_provider(user, AuthProviderType.BUILTIN, "password-hash")


@pytest.mark.parametrize("first", ["linked_user", "created_user"])
async def test_a_verified_email_does_not_add_a_second_account_of_an_issuer(
    idp: IdentityAuthProvider, caplog: pytest.LogCaptureFixture, first: str
) -> None:
    """
    A user that signs in with one account of an identity provider is not matched by another.

    :param first: Whether the first account got linked to a user that has the email address, or
        claimed the address with the user that was created for it.
    """
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    if first == "linked_user":
        user = await auth.create_user(username="alice")
        await auth.update_user(user, email="alice@example.com")
    email: dict[str, Any] = {"email": "alice@example.com", "email_verified": True}
    holder = (await _sign_in(idp, _identity("sub-1", username="alice", **email))).user
    assert holder is not None

    result = await _sign_in(idp, _identity("sub-2", username="somebody", **email))

    assert result == AuthResult(success=False, error=SOURCE_ERRORS["login_email_linked_elsewhere"])
    assert "user 'alice' has its email address" in caplog.text
    assert await auth.identities.get_identity(ISSUER, "sub-2") is None
    assert [user.user_id for user in await auth.list_users()] == [holder.user_id]
    # another identity provider is linked as usual
    elsewhere = _identity("sub-2", **email)
    elsewhere.issuer = "https://other-idp.example"
    other = await _sign_in(idp, elsewhere)
    assert other.user is not None
    assert other.user.user_id == holder.user_id


async def test_an_administrator_is_never_linked_by_email(
    idp: IdentityAuthProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """The email address of an administrator signs nobody in until the administrator linked it."""
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    admin = await auth.create_user(username="admin", role=UserRole.ADMIN)
    await auth.update_user(admin, email="admin@example.com")
    identity = _identity("sub-1", email="admin@example.com", email_verified=True)

    refused = await _sign_in(idp, identity)

    assert refused == AuthResult(success=False, error=SOURCE_ERRORS["login_admin_not_linked"])
    assert "administrator 'admin' has its email address" in caplog.text
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None
    assert [user.user_id for user in await auth.list_users()] == [admin.user_id]

    await auth.identities.link_identity(admin.user_id, INSTANCE_ID, identity)
    signed_in = await _sign_in(idp, identity)
    assert signed_in.user is not None
    assert signed_in.user.user_id == admin.user_id


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "matched_by_email"])
async def test_a_disabled_user_is_refused_and_gets_no_second_account(
    idp: IdentityAuthProvider, linked: bool
) -> None:
    """
    The identity of a disabled user signs nobody in, also when the provider creates users.

    :param linked: Whether the identity is linked to the user, else it matches by email.
    """
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    user = await auth.create_user(username="alice")
    await auth.update_user(user, email="alice@example.com")
    identity = _identity("sub-1", email="alice@example.com", email_verified=True)
    if linked:
        await auth.identities.add_identity(user.user_id, INSTANCE_ID, identity)
    await auth.database.update("users", {"user_id": user.user_id}, {"enabled": 0})

    result = await _sign_in(idp, identity)

    assert result == AuthResult(success=False, error="User account is disabled")
    assert len(await auth.list_users()) == 1
    assert (await auth.identities.get_identity(ISSUER, "sub-1") is not None) is linked


async def test_a_provider_that_creates_users_creates_one_for_a_new_identity(
    idp: IdentityAuthProvider,
) -> None:
    """A new identity gets a user with its profile once, and signs that user in from then on."""
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    identity = _identity(
        "sub-1",
        username=" Alice ",
        display_name="Alice A",
        email="Alice@Example.com",
        email_verified=True,
    )
    identity.avatar_url = "https://idp.example/alice.png"

    first = await _sign_in(idp, identity)
    again = await _sign_in(idp, identity)

    assert first.user is not None
    assert again.user is not None
    assert first.user.user_id == again.user.user_id
    assert first.user.username == "alice"
    assert first.user.role == UserRole.USER
    assert first.user.display_name == "Alice A"
    assert first.user.avatar_url == "https://idp.example/alice.png"
    assert await _get_email(auth, first.user) == "alice@example.com"
    stored = await auth.identities.get_identity(ISSUER, "sub-1")
    assert stored is not None
    assert stored.user_id == first.user.user_id
    assert len(await auth.list_users()) == 1


@pytest.mark.parametrize(
    ("username", "email", "expected"),
    [
        ("Alice", None, "alice-2"),
        (None, "bob@example.com", "bob"),
        (None, "alice@example.com", "alice-2"),
        (None, None, "user"),
        ("x", None, "user"),
        (HOMEASSISTANT_SYSTEM_USER, None, f"{HOMEASSISTANT_SYSTEM_USER}-2"),
    ],
    ids=["taken", "email_local_part", "email_local_part_taken", "nothing", "too_short", "reserved"],
)
async def test_a_new_user_gets_a_free_username(
    idp: IdentityAuthProvider, username: str | None, email: str | None, expected: str
) -> None:
    """
    A new user is named after its identity, with a number when the name is not free.

    :param username: The username at the identity provider, if any.
    :param email: The (unverified) email address at the identity provider, if any.
    :param expected: The username the new user gets.
    """
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    existing = await auth.create_user(username="alice")

    result = await _sign_in(idp, _identity("sub-1", username=username, email=email))

    assert result.user is not None
    assert result.user.user_id != existing.user_id
    assert result.user.username == expected
    # an email address the identity provider did not verify is not stored
    assert await _get_email(auth, result.user) is None


async def test_a_new_user_does_not_take_the_email_of_another_user(
    idp: IdentityAuthProvider,
) -> None:
    """A verified email address that a guest account holds neither links nor is stored twice."""
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    guest = await auth.create_user(username="party", role=UserRole.GUEST)
    await auth.update_user(guest, email="party@example.com")

    result = await _sign_in(
        idp, _identity("sub-1", username="alice", email="party@example.com", email_verified=True)
    )

    assert result.user is not None
    assert result.user.username == "alice"
    assert await _get_email(auth, result.user) is None
    assert await auth.identities.get_user_identities(guest.user_id) == []


@pytest.mark.parametrize(
    ("groups", "role"),
    [
        (["staff", "admins"], UserRole.ADMIN),
        (["family", "admins"], "family_role"),
        (["staff"], UserRole.USER),
        ([], UserRole.USER),
    ],
    ids=["mapped", "first_mapping_wins", "unmapped_group", "no_groups"],
)
async def test_a_new_user_gets_the_role_of_its_group(
    idp: IdentityAuthProvider, groups: list[str], role: str
) -> None:
    """
    The first mapping whose group the identity is in decides the role, else the default role.

    :param groups: The groups of the identity.
    :param role: The role the new user gets; family_role stands for a custom role.
    """
    auth = idp.mass.webserver.auth
    family_role = await auth.create_role("Family", [])
    idp.provisioning_settings = ProvisioningSettings(
        create_users=True, role_mapping={"family": family_role.role_id, "admins": UserRole.ADMIN}
    )

    result = await _sign_in(idp, _identity("sub-1", username="alice", groups=groups))

    assert result.user is not None
    assert result.user.role == (family_role.role_id if role == "family_role" else role)
    # the mapping is applied when the user is created, not at later sign-ins
    idp.provisioning_settings = ProvisioningSettings(create_users=True, default_role="admin")
    again = await _sign_in(idp, _identity("sub-1", username="alice"))
    assert again.user is not None
    assert again.user.role == result.user.role


@pytest.mark.parametrize("role", ["service", "guest", "removed_role"])
async def test_no_user_is_created_with_a_role_that_can_not_be_given(
    idp: IdentityAuthProvider, role: str
) -> None:
    """
    A provider set up with a role that sign-ins can not get creates no user.

    :param role: The role of the mapping.
    """
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(
        create_users=True, role_mapping={"staff": role}
    )

    result = await _sign_in(idp, _identity("sub-1", username="alice", groups=["staff"]))

    assert result == AuthResult(
        success=False, error="No account could be created the way this sign-in method is set up"
    )
    assert await auth.list_users() == []
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None


async def test_two_sign_ins_of_a_new_identity_create_one_user(idp: IdentityAuthProvider) -> None:
    """Sign-ins of the same new identity that arrive together end up with the same user."""
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    idp.identity = _identity("sub-1", username="alice")
    pendings = [_start_pending(idp.mass, INSTANCE_ID) for _ in range(3)]

    results = await asyncio.gather(
        *(auth.handle_oauth_callback("idp_code", pending.state) for pending in pendings)
    )

    assert len({result.user.user_id for result in results if result.user}) == 1
    assert len(await auth.list_users()) == 1


async def test_a_sign_in_to_link_adds_the_identity_to_the_user_who_started_it(
    idp: IdentityAuthProvider,
) -> None:
    """A user links a sign-in over its own connection, which signs nobody in."""
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice", display_name="Alice")
    idp.identity = _identity("sub-1", username="someone-else", display_name="Somebody")
    set_current_user(user)

    started = await _start_app_sign_in(idp, purpose="link")
    state = started["state"]
    assert state is not None
    with patch.object(auth, "create_token", AsyncMock(return_value="token")) as create_token:
        result = await auth.exchange_authorization_code(state, "idp_code", CLIENT_VERIFIER)

    assert result == {"success": True}
    create_token.assert_not_awaited()
    assert [
        identity.subject for identity in await auth.identities.get_user_identities(user.user_id)
    ] == ["sub-1"]
    # the profile stays that of the user
    linked_user = await auth.get_user(user.user_id)
    assert linked_user is not None
    assert linked_user.display_name == "Alice"
    signed_in = await _sign_in(idp, idp.identity)
    assert signed_in.user is not None
    assert signed_in.user.user_id == user.user_id


async def test_a_sign_in_to_link_is_not_completed_by_a_browser(
    idp: IdentityAuthProvider,
) -> None:
    """A link needs the connection of its user, so the callback of the server never completes one."""
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    idp.identity = _identity("sub-1")
    set_current_user(user)

    refused = await auth.get_auth_url("idp", purpose="link")
    set_current_user(None)
    started = await auth.get_authorization_url("idp", link_user_id=user.user_id)
    assert started is not None
    result = await auth.handle_oauth_callback("idp_code", started[1].state)

    assert refused == {
        "authorization_url": None,
        "error": "purpose link requires a code_challenge",
    }
    assert not result.success
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None
    assert not auth.pending_logins._pending._entries


@pytest.mark.parametrize("starter", [None, UserRole.GUEST, "unknown_purpose"])
async def test_a_sign_in_to_link_needs_a_user_who_can_link(
    idp: IdentityAuthProvider, starter: str | None
) -> None:
    """
    No sign-in to link is started without a signed-in user, for a guest or for another purpose.

    :param starter: The role of the user on the connection, None without one, or
        unknown_purpose for a purpose that clients can not ask for.
    """
    auth = idp.mass.webserver.auth
    if starter == UserRole.GUEST:
        set_current_user(await auth.create_user(username="party", role=UserRole.GUEST))
    elif starter == "unknown_purpose":
        set_current_user(await auth.create_user(username="alice"))

    started = await _start_app_sign_in(
        idp, purpose="test" if starter == "unknown_purpose" else "link"
    )

    assert started == {
        "authorization_url": None,
        "error": "Invalid purpose"
        if starter == "unknown_purpose"
        else "purpose link requires the connection of a user who can link a sign-in",
    }
    assert not auth.pending_logins._pending._entries


@pytest.mark.parametrize("linked_to", ["another_user", "the_same_user", "a_deleted_user"])
async def test_a_sign_in_to_link_keeps_the_identity_of_another_user(
    idp: IdentityAuthProvider, linked_to: str
) -> None:
    """
    An identity that another user holds is not moved, one of the user itself is kept.

    :param linked_to: Who the identity is linked to before the sign-in to link.
    """
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    other = await auth.create_user(username="bob")
    idp.identity = _identity("sub-1")
    holder = user if linked_to == "the_same_user" else other
    await auth.identities.add_identity(holder.user_id, INSTANCE_ID, idp.identity)
    if linked_to == "a_deleted_user":
        # a user that is gone without its identities, as a restored database can hold
        await auth.database.delete("users", {"user_id": other.user_id})
    set_current_user(user)
    started = await _start_app_sign_in(idp, purpose="link")
    state = started["state"]
    assert state is not None

    result = await auth.exchange_authorization_code(state, "idp_code", CLIENT_VERIFIER)

    stored = await auth.identities.get_identity(ISSUER, "sub-1")
    assert stored is not None
    if linked_to == "another_user":
        assert isinstance(result, AuthFailure)
        assert result.translation_key == "login_identity_linked_elsewhere"
        assert stored.user_id == other.user_id
    else:
        assert result == {"success": True}
        assert stored.user_id == user.user_id


async def test_an_app_sign_in_to_link_is_completed_by_the_user_who_started_it(
    idp: IdentityAuthProvider,
) -> None:
    """The remote app links a sign-in over the connection of its user, and gets no token."""
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    other = await auth.create_user(username="bob")
    idp.identity = _identity("sub-1")
    verifier = "client-verifier-" + "v" * 40

    def start() -> PendingLogin:
        return auth.pending_logins.start(
            INSTANCE_ID,
            AuthTransport.REMOTE,
            "https://app.music-assistant.io/auth/callback/",
            "v" * 43,
            purpose="link",
            link_user_id=user.user_id,
            redirect_target="app",
            client_code_challenge=pkce_challenge(verifier),
        )

    set_current_user(other)
    refused = await auth.exchange_authorization_code(start().state, "idp_code", verifier)
    set_current_user(None)
    anonymous = await auth.exchange_authorization_code(start().state, "idp_code", verifier)
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None
    set_current_user(user)
    linked = await auth.exchange_authorization_code(start().state, "idp_code", verifier)

    assert isinstance(refused, AuthFailure)
    assert isinstance(anonymous, AuthFailure)
    assert linked == {"success": True}
    stored = await auth.identities.get_identity(ISSUER, "sub-1")
    assert stored is not None
    assert stored.user_id == user.user_id


async def test_a_sign_in_test_hands_its_identity_to_the_one_who_started_it(
    idp: IdentityAuthProvider,
) -> None:
    """A test signs nobody in: its identity reaches the waiting caller and nothing is stored."""
    mass = idp.mass
    auth = mass.webserver.auth
    idp.identity = _identity("sub-1", username="alice")
    idp.provisioning_settings = ProvisioningSettings(create_users=True)

    test = await auth.start_sign_in_test(idp)
    assert test.authorization_url == f"https://idp.example/authorize?state={test.state}"
    request = make_mocked_request(
        "GET", f"/auth/callback?code=idp_code&state={test.state}", app=web.Application()
    )
    with patch.object(auth, "create_token", AsyncMock(return_value="token")) as create_token:
        response = await mass.webserver._handle_auth_callback(request)
    identity = await test.identity
    auth.end_sign_in_test(test)

    assert response.status == 200
    assert "The sign-in worked" in (response.text or "")
    assert identity is idp.identity
    create_token.assert_not_awaited()
    assert await auth.list_users() == []
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None
    assert not auth.pending_logins._pending._entries
    assert not auth._sign_in_tests


@pytest.mark.parametrize("failure", ["refused_at_the_idp", "not_verified", "not_waited_for"])
async def test_a_failed_sign_in_test_tells_the_one_who_started_it(
    idp: IdentityAuthProvider, failure: str
) -> None:
    """
    A test that fails at or after the identity provider ends with the reason, once.

    :param failure: What goes wrong with the test.
    """
    mass = idp.mass
    auth = mass.webserver.auth
    test = await auth.start_sign_in_test(idp)
    query = f"state={test.state}&" + (
        "error=access_denied" if failure == "refused_at_the_idp" else "code=idp_code"
    )
    request = make_mocked_request("GET", f"/auth/callback?{query}", app=web.Application())
    if failure == "not_waited_for":
        auth.end_sign_in_test(test)

    response = await mass.webserver._handle_auth_callback(request)

    assert response.status == 400
    if failure == "not_waited_for":
        assert test.identity.cancelled()
    else:
        with pytest.raises(LoginFlowError) as error:
            await test.identity
        assert error.value.translation_key == "idp_refused"
    auth.end_sign_in_test(test)
    assert not auth.pending_logins._pending._entries
    assert not auth._sign_in_tests


async def test_a_sign_in_test_that_is_ended_while_the_identity_provider_answers_is_dropped(
    idp: IdentityAuthProvider,
) -> None:
    """A browser that returns just as the caller stops waiting gets an error, not a crash."""
    mass = idp.mass
    auth = mass.webserver.auth
    test = await auth.start_sign_in_test(idp)
    request = make_mocked_request(
        "GET", f"/auth/callback?code=idp_code&state={test.state}", app=web.Application()
    )

    def end_and_answer(*_: object) -> ExternalIdentity:
        auth.end_sign_in_test(test)
        return _identity("sub-1")

    with patch.object(idp, "complete_authorization", AsyncMock(side_effect=end_and_answer)):
        response = await mass.webserver._handle_auth_callback(request)

    assert response.status == 400
    assert test.identity.cancelled()
    assert not auth._sign_in_tests


async def test_a_sign_in_test_that_breaks_tells_the_one_who_started_it(
    idp: IdentityAuthProvider,
) -> None:
    """An error nobody expected ends the test with a reason the caller can show."""
    mass = idp.mass
    auth = mass.webserver.auth
    test = await auth.start_sign_in_test(idp)
    request = make_mocked_request(
        "GET", f"/auth/callback?code=idp_code&state={test.state}", app=web.Application()
    )

    with patch.object(idp, "complete_authorization", AsyncMock(side_effect=RuntimeError("bug"))):
        response = await mass.webserver._handle_auth_callback(request)

    assert response.status == 500
    with pytest.raises(LoginFlowError) as error:
        await test.identity
    assert error.value.translation_key == "authentication_failed"
    auth.end_sign_in_test(test)
    assert not auth._sign_in_tests


async def test_a_sign_in_test_is_not_completed_as_an_app_sign_in(
    idp: IdentityAuthProvider,
) -> None:
    """The exchange of the remote app refuses the state of a test."""
    auth = idp.mass.webserver.auth
    idp.identity = _identity("sub-1")
    test = await auth.start_sign_in_test(idp)

    result = await auth.exchange_authorization_code(test.state, "idp_code", "v" * 43)
    auth.end_sign_in_test(test)

    assert isinstance(result, AuthFailure)
    assert test.identity.cancelled()


async def test_a_client_trades_its_one_time_code_for_a_token(idp: IdentityAuthProvider) -> None:
    """The callback only hands over a code, the exchange creates the user and its token."""
    auth = idp.mass.webserver.auth
    idp.provisioning_settings = ProvisioningSettings(create_users=True)
    idp.identity = _identity("sub-1", username="alice", display_name="Alice")
    state = await _start_direct_sign_in(idp)

    with patch.object(auth, "create_token", AsyncMock(return_value="token")) as create_token:
        response = await _callback(idp, state, "code=idp_code")

    assert response.status == 302
    location = urlsplit(response.headers["Location"])
    query = parse_qs(location.query)
    code = query["code"][0]
    assert f"{location.scheme}://{location.netloc}{location.path}" == "http://192.168.1.50:8095/"
    assert query == {"view": ["login"], "code": [code], "state": [state]}
    assert location.fragment == "/home"
    create_token.assert_not_awaited()
    assert await auth.list_users() == []
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None
    assert await auth.authenticate_with_token(code) is None

    result = await auth.exchange_authorization_code(state, code, CLIENT_VERIFIER, "Phone")
    again = await auth.exchange_authorization_code(state, code, CLIENT_VERIFIER)

    assert isinstance(result, dict)
    assert result["success"] is True
    assert result["user"]["username"] == "alice"
    user = await auth.authenticate_with_token(result["access_token"])
    assert user is not None
    assert user.user_id == result["user"]["user_id"]
    set_current_user(user)
    assert [token.name for token in await auth.get_user_tokens(user.user_id)] == ["Phone"]
    assert isinstance(again, AuthFailure)
    assert again.translation_key == "sign_in_expired"


@pytest.mark.parametrize("issuer", [None, ISSUER])
async def test_the_callback_passes_its_parameters_to_the_provider(
    idp: IdentityAuthProvider, issuer: str | None
) -> None:
    """
    A sign-in with a one-time code is verified with everything the callback received.

    :param issuer: The issuer the identity provider names itself with, if any.
    """
    state = await _start_direct_sign_in(idp)
    query = "code=idp_code" + (f"&iss={issuer}" if issuer else "")

    with patch.object(
        idp, "complete_authorization", AsyncMock(return_value=_identity("sub-1"))
    ) as complete_authorization:
        response = await _callback(idp, state, query)

    assert response.status == 302
    complete_authorization.assert_awaited_once()
    assert complete_authorization.await_args is not None
    pending, params = complete_authorization.await_args.args
    assert pending.state == state
    assert params == {"code": "idp_code"} | ({"iss": issuer} if issuer else {})


async def test_the_callback_asks_before_it_returns_to_another_site(
    idp: IdentityAuthProvider,
) -> None:
    """A return URL that is not trusted gets a page that names its origin and links to it."""
    idp.identity = _identity("sub-1")
    state = await _start_direct_sign_in(idp, return_url=EXTERNAL_RETURN_URL)

    response = await _callback(idp, state, "code=idp_code")

    assert response.status == 200
    assert "Location" not in response.headers
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"
    page = response.text or ""
    assert ">https://other.example.com:8443</p>" in page
    assert "Your sign-in to Music Assistant goes to:" in page
    assert "Set this address as the External URL" in page
    assert "requesting access" not in page
    assert "uthorize" not in page
    assert "<script" not in page
    links = _get_links(page)
    assert len(links) == 2
    base, code = links[0].split("&code=")
    code = code.split("&", maxsplit=1)[0]
    assert base == 'https://other.example.com:8443/app?a=1&b="2"'
    assert links[0] == f"{base}&code={code}&state={state}#/home"
    assert links[1] == (
        f"{base}&error=access_denied&error_description=The%20sign-in%20was%20cancelled"
        f"&state={state}#/home"
    )
    assert code not in links[1]
    entry = idp.mass.webserver.auth.authorization_codes.redeem(code, state, CLIENT_VERIFIER)
    assert entry is not None


async def test_the_callback_asks_before_it_returns_to_another_private_address(
    idp: IdentityAuthProvider,
) -> None:
    """A client on an address of the local network other than the base URL is asked first."""
    idp.identity = _identity("sub-1")
    state = await _start_direct_sign_in(idp, return_url="http://192.168.1.66:8095/")

    response = await _callback(idp, state, "code=idp_code")

    assert response.status == 200
    assert "Location" not in response.headers
    assert ">http://192.168.1.66:8095</p>" in (response.text or "")


async def test_the_callback_does_not_return_to_a_blocked_address(
    idp: IdentityAuthProvider,
) -> None:
    """A return URL that is not allowed gets the error page and no code."""
    idp.identity = _identity("sub-1")
    pending = idp.mass.webserver.auth.pending_logins.start(
        INSTANCE_ID,
        AuthTransport.DIRECT,
        "http://localhost/callback",
        "v" * 43,
        return_url="javascript:alert(1)",
        client_code_challenge=pkce_challenge(CLIENT_VERIFIER),
    )

    response = await _callback(idp, pending.state, "code=idp_code")

    assert response.status == 400
    assert "Invalid return_url" in (response.text or "")
    assert "javascript:" not in (response.text or "")


@pytest.mark.parametrize("return_url", [TRUSTED_RETURN_URL, EXTERNAL_RETURN_URL])
@pytest.mark.parametrize(
    ("query", "translation_key", "reason", "page_text"),
    [
        (
            "error=access_denied&error_description=idp-text",
            "idp_refused",
            SOURCE_ERRORS["idp_refused"],
            SOURCE_ERRORS["idp_refused"],
        ),
        (
            "code=idp_code",
            "idp_refused",
            "The identity provider refused",
            "The identity provider refused",
        ),
        (
            "code=%01",
            "authentication_failed",
            "Invalid authorization code",
            "Invalid authorization code",
        ),
    ],
    ids=["error_of_the_idp", "not_verified", "malformed_code"],
)
async def test_a_failed_callback_tells_the_client_why(
    idp: IdentityAuthProvider,
    return_url: str,
    query: str,
    translation_key: str,
    reason: str,
    page_text: str,
) -> None:
    """
    The reason of a failure goes to a trusted return URL, any other gets the error page.

    :param return_url: The URL the client returns to.
    :param query: The query the browser returns with, next to the state.
    :param translation_key: The expected translation key.
    :param reason: The expected reason in English.
    :param page_text: The expected text of the error page.
    """
    state = await _start_direct_sign_in(idp, return_url=return_url)

    response = await _callback(idp, state, query)

    if return_url == TRUSTED_RETURN_URL:
        assert response.status == 302
        location = urlsplit(response.headers["Location"])
        assert parse_qs(location.query) == {
            "view": ["login"],
            "error": [translation_key],
            "error_description": [reason],
            "state": [state],
        }
        assert location.fragment == "/home"
    else:
        assert response.status == 400
        assert "Location" not in response.headers
        page = response.text or ""
        assert page_text in page
        assert "Back to https://other.example.com:8443<" in page
        assert _get_links(page) == [EXTERNAL_RETURN_URL]
    assert not idp.mass.webserver.auth.pending_logins._pending._entries
    assert not idp.mass.webserver.auth.authorization_codes._codes._entries


async def test_the_client_is_told_when_too_many_codes_are_open(idp: IdentityAuthProvider) -> None:
    """A sign-in beyond the limit of open codes fails with the reason at its return URL."""
    auth = idp.mass.webserver.auth
    idp.identity = _identity("sub-1")
    for _ in range(MAX_AUTHORIZATION_CODES):
        auth.authorization_codes.issue(_start_pending(idp.mass, INSTANCE_ID), idp.identity)
        auth.pending_logins._pending._entries.clear()
    state = await _start_direct_sign_in(idp)

    response = await _callback(idp, state, "code=idp_code")

    assert response.status == 302
    query = parse_qs(urlsplit(response.headers["Location"]).query)
    assert query["error"] == ["rate_limited"]
    assert "code" not in query


@pytest.mark.parametrize("wrong", ["verifier", "state", "code", "expired"])
async def test_a_one_time_code_that_does_not_match_fails_alike(
    idp: IdentityAuthProvider, wrong: str
) -> None:
    """
    Every mismatch gives the same answer, and presenting the code uses it up.

    :param wrong: What does not match.
    """
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    idp.identity = _identity("sub-1")
    await auth.identities.add_identity(user.user_id, INSTANCE_ID, idp.identity)
    state = await _start_direct_sign_in(idp)
    code = _returned_code(await _callback(idp, state, "code=idp_code"))
    if wrong == "expired":
        next(iter(auth.authorization_codes._codes._entries.values())).expires_at = 0

    failure = await auth.exchange_authorization_code(
        "w.other" if wrong == "state" else state,
        "other-code" if wrong == "code" else code,
        "x" * 43 if wrong == "verifier" else CLIENT_VERIFIER,
    )
    retry = await auth.exchange_authorization_code(state, code, CLIENT_VERIFIER)

    assert failure == AuthFailure("This sign-in is invalid or has expired", "sign_in_expired")
    if wrong == "code":
        assert isinstance(retry, dict)
    else:
        assert retry == failure


async def test_failed_exchanges_of_a_one_time_code_are_throttled(
    idp: IdentityAuthProvider,
) -> None:
    """Repeated failures throttle the client, which leaves its code for a later attempt."""
    auth = idp.mass.webserver.auth
    idp.identity = _identity("sub-1")
    state = await _start_direct_sign_in(idp)
    code = _returned_code(await _callback(idp, state, "code=idp_code"))

    for _ in range(3):
        await auth.exchange_authorization_code(state, "other-code", CLIENT_VERIFIER)
    throttled = await auth.exchange_authorization_code(state, code, CLIENT_VERIFIER)

    assert isinstance(throttled, AuthFailure)
    assert throttled.translation_key == "rate_limited"
    assert auth.authorization_codes.redeem(code, state, CLIENT_VERIFIER) is not None


@pytest.mark.parametrize(
    ("disabled", "translation_key"),
    [(True, "user_account_disabled"), (False, "login_no_account")],
    ids=["disabled_user", "no_account"],
)
async def test_an_exchange_refuses_a_user_who_may_not_sign_in(
    idp: IdentityAuthProvider, disabled: bool, translation_key: str
) -> None:
    """
    The provider decides at the exchange who may sign in, and its reason reaches the client.

    :param disabled: Whether the identity belongs to a user, disabled after the callback.
    :param translation_key: The expected translation key.
    """
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    idp.identity = _identity("sub-1")
    if disabled:
        await auth.identities.add_identity(user.user_id, INSTANCE_ID, idp.identity)
    state = await _start_direct_sign_in(idp)
    code = _returned_code(await _callback(idp, state, "code=idp_code"))
    if disabled:
        await auth.database.update("users", {"user_id": user.user_id}, {"enabled": 0})

    result = await auth.exchange_authorization_code(state, code, CLIENT_VERIFIER)

    assert isinstance(result, AuthFailure)
    assert result.translation_key == translation_key
    assert len(await auth.list_users()) == 1


async def test_an_exchange_needs_the_provider_of_the_sign_in(idp: IdentityAuthProvider) -> None:
    """A code is refused while the provider that verified its sign-in is not available."""
    auth = idp.mass.webserver.auth
    idp.identity = _identity("sub-1")
    state = await _start_direct_sign_in(idp)
    code = _returned_code(await _callback(idp, state, "code=idp_code"))
    idp.available = False

    result = await auth.exchange_authorization_code(state, code, CLIENT_VERIFIER)

    assert isinstance(result, AuthFailure)
    assert result.error == "The login provider of this sign-in is not available"


@pytest.mark.parametrize("connection", ["of_the_user", "of_another_user", "without_a_user"])
async def test_a_one_time_code_links_only_for_the_user_who_started_it(
    idp: IdentityAuthProvider, connection: str
) -> None:
    """
    A sign-in to link is completed by the exchange, on a connection of the user who started it.

    :param connection: Whose connection the exchange comes in on.
    """
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    other = await auth.create_user(username="bob")
    idp.identity = _identity("sub-1")
    set_current_user(user)
    state = await _start_direct_sign_in(idp, return_url=APP_RETURN_URL, purpose="link")
    set_current_user(None)

    code = _returned_code(await _callback(idp, state, "code=idp_code"))
    assert await auth.identities.get_identity(ISSUER, "sub-1") is None
    set_current_user({"of_the_user": user, "of_another_user": other}.get(connection))
    result = await auth.exchange_authorization_code(state, code, CLIENT_VERIFIER)

    stored = await auth.identities.get_identity(ISSUER, "sub-1")
    if connection == "of_the_user":
        assert result == {"success": True}
        assert stored is not None
        assert stored.user_id == user.user_id
    else:
        assert result == AuthFailure(
            "This sign-in was started by another user", "authentication_failed"
        )
        assert stored is None
    assert not auth.authorization_codes._codes._entries


@pytest.mark.parametrize(
    ("return_url", "asks_first"),
    [
        (APP_RETURN_URL, False),
        ("http://192.168.1.10:8095/#/settings", False),
        ("https://ma.example.com/#/settings", False),
        (TRUSTED_RETURN_URL, True),
        ("http://localhost:3000/", True),
    ],
    ids=["mobile_app", "base_url", "external_url", "another_private_address", "localhost"],
)
async def test_a_sign_in_to_link_asks_before_it_returns_to_another_address(
    idp: IdentityAuthProvider, return_url: str, asks_first: bool
) -> None:
    """
    A sign-in to link is redirected to the server itself or the mobile app, any other asks first.

    :param return_url: The URL the client returns to.
    :param asks_first: Whether the callback answers with the page that asks.
    """
    auth = idp.mass.webserver.auth
    set_current_user(await auth.create_user(username="alice"))
    idp.identity = _identity("sub-1")

    with (
        patch.object(
            WebserverController, "base_url", PropertyMock(return_value="http://192.168.1.10:8095")
        ),
        patch.object(
            WebserverController, "external_url", PropertyMock(return_value="https://ma.example.com")
        ),
    ):
        state = await _start_direct_sign_in(idp, return_url=return_url, purpose="link")
        response = await _callback(idp, state, "code=idp_code")

    if asks_first:
        assert response.status == 200
        assert "Location" not in response.headers
        page = response.text or ""
        assert "You are adding the account you just signed in with" in page
        assert "Continue only if you started this yourself" in page
        assert f">{urlsplit(return_url).scheme}://{urlsplit(return_url).netloc}</p>" in page
        assert "Your sign-in to Music Assistant goes to" not in page
        assert "wants to add" not in page
        assert "consent-hint" not in page
        cancel = _get_links(page)[1]
        assert parse_qs(urlsplit(cancel).query)["error"] == ["access_denied"]
        assert "code=" not in cancel
    else:
        assert response.status == 302
        assert _returned_code(response)


@pytest.mark.parametrize("sign_in", ["without_a_challenge", "of_the_remote_app"])
async def test_a_refused_sign_in_without_a_one_time_code_gets_the_error_page(
    idp: IdentityAuthProvider, sign_in: str
) -> None:
    """
    Only a sign-in that returns to the server with a one-time code is told why at its return URL.

    :param sign_in: The sign-in the identity provider returns an error for.
    """
    auth = idp.mass.webserver.auth
    if sign_in == "without_a_challenge":
        started = await auth.get_auth_url("idp", TRUSTED_RETURN_URL)
        state = started["state"]
        assert state is not None
    else:
        state = auth.pending_logins.start(
            INSTANCE_ID,
            AuthTransport.REMOTE,
            "https://app.music-assistant.io/auth/callback/",
            "v" * 43,
            redirect_target="app",
            return_url=TRUSTED_RETURN_URL,
            client_code_challenge=pkce_challenge(CLIENT_VERIFIER),
        ).state

    response = await _callback(idp, state, "error=access_denied")

    assert response.status == 400
    assert "Location" not in response.headers
    assert "The sign-in was cancelled or refused" in (response.text or "")
    assert _get_links(response.text or "") == [TRUSTED_RETURN_URL]
    assert not auth.pending_logins._pending._entries


@pytest.mark.parametrize(
    "return_url",
    [
        "https://my.home-assistant.io/redirect/oauth?state=abc%2B1&x=2",
        APP_RETURN_URL,
        TRUSTED_RETURN_URL,
        EXTERNAL_RETURN_URL,
    ],
    ids=["home_assistant", "mobile_app", "private_address", "address_that_is_asked_about"],
)
async def test_a_sign_in_started_on_the_sign_in_page_leads_back_there_when_it_fails(
    idp: IdentityAuthProvider, return_url: str
) -> None:
    """
    The error page of a sign-in that the sign-in page started leads back to that page.

    :param return_url: The URL the client that opened the sign-in page returns to.
    """
    query = urlencode({"provider_id": "idp", "return_url": return_url})
    request = make_mocked_request("GET", f"/auth/authorize?{query}", app=web.Application())
    started = await idp.mass.webserver._handle_auth_authorize(request)
    assert started.status == 200
    authorization_url = json.loads(started.text or "")["authorization_url"]
    (state,) = parse_qs(urlsplit(authorization_url).query)["state"]

    response = await _callback(idp, state, "error=access_denied")

    assert response.status == 400
    page = response.text or ""
    assert ">Back to the sign-in page<" in page
    assert _get_sign_in_page_return_url(page) == return_url


@pytest.mark.parametrize("fails", [False, True], ids=["signed_in", "refused"])
@pytest.mark.parametrize(
    "return_url", [TRUSTED_RETURN_URL, EXTERNAL_RETURN_URL], ids=["trusted", "asked_about"]
)
async def test_a_client_with_a_challenge_on_the_sign_in_page_gets_the_outcome(
    idp: IdentityAuthProvider, return_url: str, fails: bool
) -> None:
    """
    The code or the reason goes to the client, by the rules of auth/authorization_url.

    :param return_url: The URL the client that opened the sign-in page returns to.
    :param fails: Whether the identity provider refuses the sign-in.
    """
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    idp.identity = _identity("sub-1")
    await auth.identities.add_identity(user.user_id, INSTANCE_ID, idp.identity)
    query = urlencode(
        {
            "provider_id": "idp",
            "return_url": return_url,
            "code_challenge": pkce_challenge(CLIENT_VERIFIER),
            "code_challenge_method": "S256",
        }
    )
    request = make_mocked_request("GET", f"/auth/authorize?{query}", app=web.Application())
    started = await idp.mass.webserver._handle_auth_authorize(request)
    authorization_url = json.loads(started.text or "")["authorization_url"]
    (state,) = parse_qs(urlsplit(authorization_url).query)["state"]

    with patch.object(auth, "create_token", AsyncMock(return_value="token")) as create_token:
        response = await _callback(idp, state, "error=access_denied" if fails else "code=idp_code")

    create_token.assert_not_awaited()
    page = response.text or ""
    if fails and return_url == EXTERNAL_RETURN_URL:
        assert response.status == 400
        assert "Back to https://other.example.com:8443<" in page
        assert _get_links(page) == [EXTERNAL_RETURN_URL]
        return
    if return_url == TRUSTED_RETURN_URL:
        assert response.status == 302
        location = response.headers["Location"]
    else:
        assert response.status == 200
        assert 'id="consentCard"' in page
        location = _get_links(page)[0]
    returned = parse_qs(urlsplit(location).query)
    assert returned["state"] == [state]
    if fails:
        assert "error" in returned
        assert "code" not in returned
    else:
        redeemed = await auth.redeem_sign_in_code(state, returned["code"][0], CLIENT_VERIFIER)
        assert redeemed.user_id == user.user_id


@pytest.mark.parametrize("with_challenge", [True, False], ids=["one_time_code", "token"])
@pytest.mark.parametrize(
    ("return_url", "has_hint"),
    [
        (EXTERNAL_RETURN_URL, True),
        ("http://musicassistant.local:8095/", False),
        ("http://100.64.0.5:8095/", False),
    ],
    ids=["public_address", "local_name", "local_ip_address"],
)
async def test_the_page_that_asks_names_the_external_url_only_for_an_address_it_accepts(
    idp: IdentityAuthProvider, return_url: str, has_hint: bool, with_challenge: bool
) -> None:
    """
    Both pages that ask point at the External URL setting only for a public address.

    :param return_url: The URL the client returns to.
    :param has_hint: Whether the page points at the setting.
    :param with_challenge: Whether the client gets a one-time code, else a token.
    """
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    idp.identity = _identity("sub-1")
    await auth.identities.add_identity(user.user_id, INSTANCE_ID, idp.identity)
    if with_challenge:
        state = await _start_direct_sign_in(idp, return_url=return_url)
    else:
        started = await auth.get_auth_url("idp", return_url)
        assert started["state"] is not None
        state = started["state"]

    page = (await _callback(idp, state, "code=idp_code")).text or ""

    assert 'id="consentCard"' in page
    assert ("const requiresConsent = true;" in page) is not with_challenge
    assert ("Set this address as the External URL" in page) is has_hint
    assert ("consent-hint" in page) is has_hint
    assert "{HINT}" not in page


@pytest.mark.parametrize("outcome", ["asks", "does_not_ask", "refused"])
async def test_a_sign_in_without_a_challenge_asks_like_one_with_a_challenge(
    idp: IdentityAuthProvider, outcome: str
) -> None:
    """
    The page that carries the token asks first for an address the server does not know.

    :param outcome: What the callback answers the sign-in with.
    """
    auth = idp.mass.webserver.auth
    idp.identity = _identity("sub-1")
    if outcome != "refused":
        user = await auth.create_user(username="alice")
        await auth.identities.add_identity(user.user_id, INSTANCE_ID, idp.identity)
    return_url = TRUSTED_RETURN_URL if outcome == "does_not_ask" else EXTERNAL_RETURN_URL
    state = (await auth.get_auth_url("idp", return_url))["state"]
    assert state is not None

    with patch.object(auth, "create_token", AsyncMock(return_value="the-token")):
        response = await _callback(idp, state, "code=idp_code")

    page = response.text or ""
    links = _get_links(page)
    if outcome == "does_not_ask":
        assert response.status == 200
        assert not response.headers.keys() & SIGN_IN_CONSENT_HEADERS.keys()
        assert "const requiresConsent = false;" in page
        assert links == []
        assert "consent-card" not in page
    elif outcome == "asks":
        assert response.status == 200
        assert SIGN_IN_CONSENT_HEADERS.items() <= response.headers.items()
        assert "const requiresConsent = true;" in page
        assert ">https://other.example.com:8443</p>" in page
        assert "Your sign-in to Music Assistant goes to:" in page
        assert "requesting access" not in page
        base = 'https://other.example.com:8443/app?a=1&b="2"'
        assert links == [
            f"{base}&code=the-token#/home",
            f"{base}&error=access_denied&error_description=The%20sign-in%20was%20cancelled"
            f"&state={state}#/home",
        ]
    else:
        assert response.status == 400
        assert SOURCE_ERRORS["login_no_account"] in page
        assert "Back to https://other.example.com:8443<" in page
        assert links == [EXTERNAL_RETURN_URL]


@pytest.mark.parametrize("failure", ["unknown_state", "blocked_address", "unexpected_error"])
async def test_a_failed_sign_in_without_a_usable_address_leads_to_the_start_page(
    idp: IdentityAuthProvider, failure: str
) -> None:
    """
    The error page leads to the server itself when the client has no address to return to.

    :param failure: Why there is no address.
    """
    pending = idp.mass.webserver.auth.pending_logins.start(
        INSTANCE_ID,
        AuthTransport.DIRECT,
        "http://localhost/callback",
        "v" * 43,
        return_url="javascript:alert(1)",
        client_code_challenge=pkce_challenge(CLIENT_VERIFIER),
    )
    error = RuntimeError("bug") if failure == "unexpected_error" else LoginFlowError("key", "<b>")
    state = "unknown" if failure == "unknown_state" else pending.state

    with patch.object(idp, "complete_authorization", AsyncMock(side_effect=error)):
        response = await _callback(idp, state, "code=idp_code")

    page = response.text or ""
    assert response.status == (500 if failure == "unexpected_error" else 400)
    assert "Sign-in failed" in page
    assert ">Back to Music Assistant<" in page
    assert _get_links(page) == ["/"]
    assert "javascript:" not in page
    assert "<b>" not in page
    if failure == "unknown_state":
        assert SOURCE_ERRORS["sign_in_expired"] in page


async def test_a_malformed_code_never_reaches_the_provider(idp: IdentityAuthProvider) -> None:
    """A code that no identity provider would issue fails before the provider is asked."""
    state = await _start_direct_sign_in(idp)

    with patch.object(idp, "complete_authorization", AsyncMock()) as complete_authorization:
        response = await _callback(idp, state, "code=%01")

    complete_authorization.assert_not_awaited()
    assert response.status == 302
    assert "code" not in parse_qs(urlsplit(response.headers["Location"]).query)


async def _start_direct_sign_in(
    idp: IdentityAuthProvider, *, return_url: str = TRUSTED_RETURN_URL, purpose: str = "login"
) -> str:
    """
    Start a sign-in with a code challenge as a client on a direct connection, return its state.

    :param idp: The identity provider.
    :param return_url: The URL the client returns to.
    :param purpose: What the sign-in is for.
    """
    started = await idp.mass.webserver.auth.get_auth_url(
        "idp",
        return_url,
        code_challenge=pkce_challenge(CLIENT_VERIFIER),
        code_challenge_method="S256",
        purpose=purpose,
    )
    assert started["authorization_url"]
    state = started["state"]
    assert state is not None
    return state


async def _callback(idp: IdentityAuthProvider, state: str, query: str) -> web.Response:
    """
    Return the response to the browser that comes back from the identity provider.

    :param idp: The identity provider.
    :param state: The state of the sign-in.
    :param query: The query the browser returns with, next to the state.
    """
    webserver = idp.mass.webserver
    # the browser comes back on the callback address the sign-in was started with
    pending = webserver.auth.pending_logins._pending._entries.get(state)
    callback_url = pending.redirect_uri if pending else webserver.base_url
    request = make_mocked_request(
        "GET",
        f"/auth/callback?{query}&state={state}",
        headers={"Host": urlsplit(callback_url).netloc},
        app=web.Application(),
    )
    return await webserver._handle_auth_callback(request)


def _get_links(page: str) -> list[str]:
    """
    Return the addresses the links of a page lead to.

    :param page: The HTML of the page.
    """
    return [html.unescape(link) for link in re.findall(r'<a [^>]*href="([^"]*)"', page)]


def _get_sign_in_page_return_url(page: str) -> str:
    """
    Return the return_url of the sign-in page that the only link of a page leads to.

    :param page: The HTML of the page.
    """
    (link,) = _get_links(page)
    parts = urlsplit(link)
    assert (parts.scheme, parts.netloc, parts.path, parts.fragment) == ("", "", "/login", "")
    query = parse_qs(parts.query)
    assert query.keys() == {"return_url"}
    return query["return_url"][0]


def _returned_code(response: web.Response) -> str:
    """
    Return the one-time code a callback sends the client back with.

    :param response: The response of the callback.
    """
    return parse_qs(urlsplit(response.headers["Location"]).query)["code"][0]


async def _sign_in(idp: IdentityAuthProvider, identity: ExternalIdentity) -> AuthResult:
    """
    Sign in at the identity provider of the test and return what the callback makes of it.

    :param idp: The identity provider.
    :param identity: The identity the provider verifies.
    """
    idp.identity = identity
    pending = _start_pending(idp.mass, INSTANCE_ID)
    return await idp.mass.webserver.auth.handle_oauth_callback("idp_code", pending.state)


async def _start_app_sign_in(idp: IdentityAuthProvider, purpose: str) -> dict[str, str | None]:
    """
    Start a sign-in as the remote app does, over the connection of the current user.

    :param idp: The identity provider.
    :param purpose: What the sign-in is for.
    """
    auth = idp.mass.webserver.auth
    client = MagicMock(auth_transport=AuthTransport.REMOTE, request_host="127.0.0.1:8095")
    with (
        patch.object(auth, "_get_calling_client", return_value=client),
        patch.object(idp, "supports_remote_app", AsyncMock(return_value=True)),
    ):
        return await auth.get_auth_url(
            "idp",
            code_challenge=pkce_challenge(CLIENT_VERIFIER),
            code_challenge_method="S256",
            redirect_target="app",
            purpose=purpose,
        )


async def _get_email(auth: AuthenticationManager, user: User) -> str | None:
    """
    Return the email address stored for a user.

    :param auth: The authentication manager.
    :param user: The user.
    """
    row = await auth.database.get_row("users", {"user_id": user.user_id})
    assert row is not None
    return cast("str | None", row["email"])


def _identity(
    subject: str,
    *,
    username: str | None = None,
    display_name: str | None = None,
    email: str | None = None,
    email_verified: bool = False,
    groups: list[str] | None = None,
) -> ExternalIdentity:
    """
    Return an identity as an OpenID Connect provider verifies it.

    :param subject: The id of the account at the identity provider.
    :param username: The username at the identity provider, if any.
    :param display_name: The name at the identity provider, if any.
    :param email: The email address at the identity provider, if any.
    :param email_verified: Whether the identity provider verified the email address.
    :param groups: The groups of the account at the identity provider.
    """
    return ExternalIdentity(
        provider_type=AuthProviderType.OIDC,
        issuer=ISSUER,
        subject=subject,
        username=username,
        display_name=display_name,
        email=email,
        email_verified=email_verified,
        groups=groups or [],
    )


@pytest.mark.parametrize("provider", ["unknown", "not_a_provider", None])
def test_impersonation_refuses_unknown_provider_type(provider: Any) -> None:
    """The impersonation argument never resolves to the UNKNOWN provider type."""
    with pytest.raises(InvalidDataError, match="Invalid auth provider type"):
        _parse_provider_user_arg({"provider": provider, "user_id": "someone"})
