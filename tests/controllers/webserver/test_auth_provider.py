"""Tests for the auth provider base class and its wiring into the server."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.auth import AuthProviderType, SignInMethod, User
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import CoreState, EventType, ProviderType
from music_assistant_models.errors import AuthenticationFailed, InvalidDataError
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.controllers.webserver import WebserverController
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    _parse_provider_user_arg,
)
from music_assistant.controllers.webserver.helpers.auth_providers import (
    AuthFailure,
    AuthResult,
)
from music_assistant.controllers.webserver.helpers.login_flow import (
    AuthTransport,
    ExternalIdentity,
    LoginFlowError,
    PendingLogin,
)
from music_assistant.helpers.pkce import pkce_challenge
from music_assistant.mass import MusicAssistant
from music_assistant.models.auth_provider import AuthProvider
from music_assistant.testing import full_mass_context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from pathlib import Path

    from music_assistant_models.event import MassEvent

DOMAIN = "fake_auth"
INSTANCE_ID = f"{DOMAIN}--test"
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

    async def resolve_user(self, identity: ExternalIdentity, pending: PendingLogin) -> User:
        """Refuse every identity."""
        raise AuthenticationFailed("Nobody signs in with this provider")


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

    @property
    def sign_in_method_id(self) -> str:
        """Return a fixed sign-in method id."""
        return "idp"

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> ExternalIdentity:
        """Return the identity of the test, or refuse when there is none."""
        if self.identity is None:
            raise LoginFlowError("idp_refused", "The identity provider refused")
        return self.identity

    async def resolve_user(self, identity: ExternalIdentity, pending: PendingLogin) -> User:
        """Return the user whose id is the subject of the identity."""
        user = await self.mass.webserver.auth.get_user(identity.subject)
        assert user is not None
        return user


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
    assert not auth.pending_logins._pending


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
    assert not auth.pending_logins._pending


async def test_redirect_sign_in_dispatches_to_the_auth_provider(
    idp: IdentityAuthProvider,
) -> None:
    """A redirect sign-in is started and completed by the auth provider of its method id."""
    auth = idp.mass.webserver.auth
    user = await auth.create_user(username="alice")
    idp.identity = ExternalIdentity(
        provider_type=AuthProviderType.OIDC, issuer="https://idp.example", subject=user.user_id
    )

    started = await auth.get_authorization_url("idp")
    assert started is not None
    auth_url, pending = started
    assert auth_url == f"https://idp.example/authorize?state={pending.state}"
    assert pending.provider_id == INSTANCE_ID
    assert pending.redirect_uri.endswith("/auth/callback")
    result = await auth.handle_oauth_callback("idp_code", pending.state)

    assert result.success
    assert result.provider_id == "idp"
    assert result.user is not None
    assert result.user.user_id == user.user_id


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
    idp.identity = ExternalIdentity(
        provider_type=AuthProviderType.OIDC, issuer="https://idp.example", subject=user.user_id
    )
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

    await mass.unload_provider(INSTANCE_ID)

    assert auth.pending_logins.pop(started[1].state) is None


async def test_app_sign_in_passes_on_a_refusal(idp: IdentityAuthProvider) -> None:
    """A refused remote app sign-in reports why, with the translation key of the reason."""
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
    assert result.error == "The identity provider refused"
    assert result.translation_key == "idp_refused"


@pytest.mark.parametrize("provider", ["unknown", "not_a_provider", None])
def test_impersonation_refuses_unknown_provider_type(provider: Any) -> None:
    """The impersonation argument never resolves to the UNKNOWN provider type."""
    with pytest.raises(InvalidDataError, match="Invalid auth provider type"):
        _parse_provider_user_arg({"provider": provider, "user_id": "someone"})
