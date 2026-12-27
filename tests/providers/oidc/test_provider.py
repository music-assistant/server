"""Tests for signing in with an OpenID Connect identity provider."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.auth import AuthProviderType, UserRole
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import EventType, ProviderType
from music_assistant_models.errors import SetupFailedError
from music_assistant_models.provider import ProviderManifest
from yarl import URL

from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers.auth_providers import AuthResult
from music_assistant.controllers.webserver.helpers.login_flow import (
    AuthTransport,
    ExternalIdentity,
    LoginFlowError,
)
from music_assistant.mass import MusicAssistant
from music_assistant.models.auth_provider import ProvisioningSettings
from music_assistant.providers import oidc
from music_assistant.providers.oidc import OIDCAuthProvider
from tests.helpers.test_oidc import CLIENT_ID, CLIENT_SECRET

if TYPE_CHECKING:
    from music_assistant.controllers.webserver.auth import AuthenticationManager
    from tests.helpers.test_oidc import IdentityProvider

INSTANCE_ID = "oidc--test"


@pytest.fixture
async def auth_manager(
    mass_minimal: MusicAssistant, idp: IdentityProvider
) -> AsyncGenerator[AuthenticationManager]:
    """
    Provide the authentication manager of a server that trusts the identity provider.

    :param mass_minimal: The minimal server to set up the authentication manager on.
    :param idp: The identity provider.
    """
    webserver = WebserverController(mass_minimal)
    mass_minimal.webserver = webserver
    webserver.config = await mass_minimal.config.get_core_config("webserver")
    mass_minimal.music = MagicMock()
    mass_minimal.music.database.execute = AsyncMock()
    mass_minimal.music.database.commit = AsyncMock()
    await webserver.auth.setup()
    try:
        with patch.object(
            MusicAssistant, "http_session", new_callable=PropertyMock, return_value=idp.session
        ):
            yield webserver.auth
    finally:
        mass_minimal._providers.pop(INSTANCE_ID, None)
        await webserver.auth.close()


@pytest.fixture
async def provider(auth_manager: AuthenticationManager, idp: IdentityProvider) -> OIDCAuthProvider:
    """
    Load the sign-in with the identity provider.

    :param auth_manager: The authentication manager the provider signs users in with.
    :param idp: The identity provider.
    """
    return await _load(auth_manager.mass, issuer=idp.issuer)


@pytest.mark.usefixtures("provider")
async def test_sign_in_returns_the_identity(
    auth_manager: AuthenticationManager, idp: IdentityProvider
) -> None:
    """A sign-in that core starts and completes ends with the identity of the user."""
    idp.metadata_overrides = {"authorization_response_iss_parameter_supported": True}
    idp.userinfo_overrides = {"groups": ["family"]}
    started = await auth_manager.get_authorization_url(INSTANCE_ID)
    assert started is not None
    callback = idp.authorize(started[0])

    identity = await _complete(auth_manager, callback)

    assert identity is not None
    assert identity.provider_type is AuthProviderType.OIDC
    assert (identity.issuer, identity.subject) == (idp.issuer, "subject-1")
    assert (identity.username, identity.display_name) == ("listener", "A Listener")
    assert (identity.email, identity.email_verified) == ("listener@example.com", True)
    assert identity.groups == ["family"]
    assert "nonce" not in identity.claims


@pytest.mark.usefixtures("provider")
async def test_every_sign_in_has_its_own_nonce(
    auth_manager: AuthenticationManager, idp: IdentityProvider
) -> None:
    """An ID token that was issued for another sign-in is refused."""
    first = await auth_manager.get_authorization_url(INSTANCE_ID)
    second = await auth_manager.get_authorization_url(INSTANCE_ID)
    assert first is not None
    assert second is not None
    assert URL(first[0]).query["nonce"] != URL(second[0]).query["nonce"]
    idp.authorize(first[0])
    replayed_token = idp.sign_id_token()
    callback = idp.authorize(second[0])
    idp.id_token = replayed_token

    assert await _complete(auth_manager, callback) is None
    assert idp.token_requests == 1


@pytest.mark.usefixtures("provider")
@pytest.mark.parametrize("issuer", ["https://another-issuer.example/", None])
async def test_the_response_must_name_its_issuer(
    auth_manager: AuthenticationManager,
    idp: IdentityProvider,
    issuer: str | None,
) -> None:
    """
    A response from another provider is refused before the code is sent anywhere.

    :param issuer: The issuer in the response, None when it is missing.
    """
    idp.metadata_overrides = {"authorization_response_iss_parameter_supported": True}
    started = await auth_manager.get_authorization_url(INSTANCE_ID)
    assert started is not None
    callback = idp.authorize(started[0])
    del callback["iss"]
    if issuer:
        callback["iss"] = issuer

    assert await _complete(auth_manager, callback) is None
    assert idp.token_requests == 0


async def test_app_sign_in_names_no_issuer(
    auth_manager: AuthenticationManager, provider: OIDCAuthProvider, idp: IdentityProvider
) -> None:
    """The remote app only hands over the code, which is enough to sign in."""
    idp.metadata_overrides = {"authorization_response_iss_parameter_supported": True}
    pending = auth_manager.pending_logins.start(
        INSTANCE_ID,
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        "v" * 64,
        redirect_target="app",
        nonce="nonce",
    )
    callback = idp.authorize(await provider.build_authorization_url(pending))

    identity = await provider.complete_authorization(pending, {"code": callback["code"]})

    assert identity.subject == "subject-1"
    with pytest.raises(LoginFlowError):
        await provider.complete_authorization(
            pending, {"code": "c", "iss": "https://other.example"}
        )


@pytest.mark.parametrize(
    ("changes", "dropped", "translation_key"),
    [
        (
            {"metadata_overrides": {"authorization_response_iss_parameter_supported": True}},
            "iss",
            "idp_iss_mismatch",
        ),
        (
            {"token_status": 400, "token_body": b'{"error": "invalid_client"}'},
            None,
            "token_exchange_failed",
        ),
        ({"token_status": 503, "token_body": b"Service Unavailable"}, None, "idp_unreachable"),
        ({"claim_overrides": {"aud": "another-client"}}, None, "id_token_invalid"),
        (
            {"missing_claims": {"preferred_username"}, "userinfo_subject": "someone-else"},
            None,
            "userinfo_failed",
        ),
        ({"published_keys": {"keys": "none"}}, None, "idp_misconfigured"),
    ],
    ids=[
        "response_without_issuer",
        "client_refused",
        "token_endpoint_failing",
        "id_token_for_another_client",
        "userinfo_of_another_subject",
        "no_key_set",
    ],
)
async def test_a_refused_sign_in_tells_which_step_failed(
    auth_manager: AuthenticationManager,
    provider: OIDCAuthProvider,
    idp: IdentityProvider,
    changes: dict[str, Any],
    dropped: str | None,
    translation_key: str,
) -> None:
    """
    A sign-in that fails names the step that failed, and keeps the details for the log.

    :param changes: What the identity provider does differently.
    :param dropped: The callback parameter that does not arrive, if any.
    :param translation_key: The expected translation key.
    """
    for name, value in changes.items():
        setattr(idp, name, value)
    started = await auth_manager.get_authorization_url(INSTANCE_ID)
    assert started is not None
    url, pending = started
    callback = idp.authorize(url)
    if dropped:
        del callback[dropped]

    with pytest.raises(LoginFlowError) as err:
        await provider.complete_authorization(pending, callback)

    assert err.value.translation_key == translation_key
    assert idp.issuer not in str(err.value)


async def test_an_identity_provider_that_is_down_is_not_available(
    auth_manager: AuthenticationManager,
) -> None:
    """A provider that can not be reached is told apart from one that changed its setup."""
    provider = await _load(auth_manager.mass, issuer="https://127.0.0.1:1/")

    await provider._check_availability()

    assert (await provider.get_sign_in_method()).unavailable_reason == "idp_unreachable"


async def test_unavailable_identity_provider(
    auth_manager: AuthenticationManager, provider: OIDCAuthProvider, idp: IdentityProvider
) -> None:
    """A provider that is not available is listed as such, until a later listing finds it."""
    mass = auth_manager.mass
    events: list[EventType] = []
    mass.subscribe(lambda event: events.append(event.event), EventType.AUTH_SIGNIN_METHODS_UPDATED)
    idp.metadata_overrides = {"issuer": "https://another-issuer.example/"}

    await provider._check_availability()

    method = await provider.get_sign_in_method()
    assert not method.available
    assert method.unavailable_reason == "idp_misconfigured"
    assert INSTANCE_ID not in {
        listed["provider_id"] for listed in await auth_manager.get_login_providers()
    }
    with pytest.raises(LoginFlowError) as err:
        await auth_manager.get_authorization_url(INSTANCE_ID)
    assert err.value.translation_key == "idp_misconfigured"
    await asyncio.sleep(0)  # subscribers are called in the next round of the event loop
    assert events == [EventType.AUTH_SIGNIN_METHODS_UPDATED]

    # back again, but it was tried less than a minute ago
    idp.metadata_overrides = {}
    requests = idp.discovery_requests
    assert not provider.sign_in_available
    assert provider._availability_task_id not in mass._tracked_tasks
    assert idp.discovery_requests == requests

    provider._next_check_at = 0
    assert not provider.sign_in_available
    await mass._tracked_tasks[provider._availability_task_id]
    method = await provider.get_sign_in_method()
    assert method.available
    assert method.unavailable_reason is None
    await asyncio.sleep(0)
    assert len(events) == 2


async def test_unload_stops_the_availability_check(
    auth_manager: AuthenticationManager, provider: OIDCAuthProvider
) -> None:
    """Nothing keeps looking for the identity provider once the provider is unloaded."""
    with patch.object(provider, "_check_availability", AsyncMock()):
        await provider.loaded_in_mass()
    tasks = auth_manager.mass._tracked_tasks
    await provider.unload()
    assert provider._availability_task_id not in tasks


@pytest.mark.parametrize(
    ("preset", "issuer", "name", "label", "icon"),
    [
        ("generic", "https://sso.example.com/realm", None, "sso.example.com", "mdi-openid"),
        ("pocket_id", "https://id.example.com", None, "Pocket ID", "pocket_id"),
        ("pocket_id", "https://id.example.com", "Family", "Family", "pocket_id"),
        ("gone", "https://id.example.com", None, "id.example.com", "mdi-openid"),
    ],
)
async def test_sign_in_button(
    auth_manager: AuthenticationManager,
    preset: str,
    issuer: str,
    name: str | None,
    label: str,
    icon: str,
) -> None:
    """
    The button has the name the user gave, else the one of the identity provider.

    :param preset: The preset that was chosen.
    :param issuer: The issuer.
    :param name: The name the user gave to the instance, if any.
    :param label: The expected label.
    :param icon: The expected icon.
    """
    provider = await _load(auth_manager.mass, name=name, issuer=issuer, preset=preset)
    method = await provider.get_sign_in_method()
    assert (method.name, method.icon) == (label, icon)
    assert method.requires_redirect
    listed = {entry["provider_id"]: entry for entry in await auth_manager.get_login_providers()}
    entry = listed[INSTANCE_ID]
    assert (entry["provider_type"], entry["name"], entry["icon"]) == ("oidc", label, icon)


@pytest.mark.parametrize(
    ("issuer", "supported"),
    [
        ("https://accounts.google.com", True),
        ("https://auth.home.arpa", False),
        ("https://192.168.1.5", False),
    ],
)
async def test_remote_app_needs_a_public_identity_provider(
    auth_manager: AuthenticationManager, issuer: str, supported: bool
) -> None:
    """
    The remote app only offers an identity provider that it can reach.

    :param issuer: The issuer.
    :param supported: Whether the remote app can use it.
    """
    provider = await _load(auth_manager.mass, issuer=issuer)
    assert (await provider.get_sign_in_method()).supports_remote_app is supported


@pytest.mark.parametrize(
    ("preset", "callback_base"),
    [("google", "https://music.example"), ("generic", "http://192.168.1.5:8095")],
)
async def test_google_returns_to_the_https_external_url(
    auth_manager: AuthenticationManager, idp: IdentityProvider, preset: str, callback_base: str
) -> None:
    """
    A sign-in from an http address returns to an address Google accepts.

    :param preset: The preset that was chosen.
    :param callback_base: The address of the server the browser is expected to return to.
    """
    await _load(auth_manager.mass, issuer=idp.issuer, preset=preset)
    urls = {"external_url": "https://music.example", "base_url": "http://192.168.1.5:8095"}
    with patch.multiple(
        WebserverController,
        **{name: PropertyMock(return_value=url) for name, url in urls.items()},
    ):
        started = await auth_manager.get_authorization_url(
            INSTANCE_ID, "http://127.0.0.1:8095/#/home"
        )

    assert started is not None
    assert URL(started[0]).query["redirect_uri"] == f"{callback_base}/auth/callback"


@pytest.mark.usefixtures("provider")
async def test_a_sign_in_without_a_user_is_refused_unless_users_are_created(
    auth_manager: AuthenticationManager, idp: IdentityProvider
) -> None:
    """By default a sign-in that no user is linked to signs nobody in and creates nobody."""
    result = await _sign_in(auth_manager, idp)

    assert not result.success
    assert result.error is not None
    assert result.error.startswith("No Music Assistant account belongs to this sign-in.")
    assert await auth_manager.list_users() == []
    assert await auth_manager.identities.get_identity(idp.issuer, "subject-1") is None


async def test_a_sign_in_creates_a_user_with_the_role_of_its_group(
    auth_manager: AuthenticationManager, idp: IdentityProvider
) -> None:
    """A provider that creates users gives a new identity a user once, by the role mapping."""
    await _load(
        auth_manager.mass,
        issuer=idp.issuer,
        options={
            "create_users": True,
            "role_mapping": ["staff=User", "family = administrator"],
        },
    )
    idp.userinfo_overrides = {"groups": ["family", "friends"]}

    first = await _sign_in(auth_manager, idp)
    again = await _sign_in(auth_manager, idp)

    assert first.user is not None
    assert again.user is not None
    assert first.user.user_id == again.user.user_id
    assert first.user.username == "listener"
    assert first.user.display_name == "A Listener"
    assert first.user.role == UserRole.ADMIN
    stored = await auth_manager.identities.get_identity(idp.issuer, "subject-1")
    assert stored is not None
    assert (stored.user_id, stored.provider_id) == (first.user.user_id, INSTANCE_ID)
    assert stored.email == "listener@example.com"
    assert len(await auth_manager.list_users()) == 1


async def test_a_verified_email_signs_in_the_user_that_holds_it(
    auth_manager: AuthenticationManager, idp: IdentityProvider
) -> None:
    """An identity whose verified email address a user holds signs that user in."""
    await _load(auth_manager.mass, issuer=idp.issuer)
    user = await auth_manager.create_user("somebody")
    await auth_manager.update_user(user, email="Listener@example.com")

    result = await _sign_in(auth_manager, idp)

    assert result.user is not None
    assert result.user.user_id == user.user_id
    idp.userinfo_overrides = {"email_verified": False}
    other = await auth_manager.create_user("another")
    await auth_manager.update_user(other, email="other@example.com")
    idp.claim_overrides = {"sub": "subject-2"}
    idp.userinfo_subject = "subject-2"
    idp.userinfo_overrides = {"email": "other@example.com", "email_verified": False}
    assert not (await _sign_in(auth_manager, idp)).success


@pytest.mark.usefixtures("provider")
async def test_an_email_is_verified_by_the_profile_when_the_id_token_does_not_say(
    auth_manager: AuthenticationManager, idp: IdentityProvider
) -> None:
    """An ID token that has the email address but not whether it is verified reads the profile."""
    idp.claim_overrides = {"email": "listener@example.com", "groups": ["family"]}
    started = await auth_manager.get_authorization_url(INSTANCE_ID)
    assert started is not None

    identity = await _complete(auth_manager, idp.authorize(started[0]))

    assert identity is not None
    assert idp.userinfo_requests == 1
    assert (identity.email, identity.email_verified) == ("listener@example.com", True)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ProvisioningSettings()),
        (
            {
                "create_users": True,
                "default_role": "admin",
                "role_mapping": ["staff=user", "family=Family", "a=b=Administrator", "old=Gone"],
            },
            ProvisioningSettings(
                create_users=True,
                default_role="admin",
                role_mapping={"staff": "user", "family": "<family>", "a=b": "admin", "old": "Gone"},
            ),
        ),
    ],
    ids=["defaults", "roles_by_id_and_name"],
)
async def test_provisioning_follows_the_options(
    auth_manager: AuthenticationManager,
    idp: IdentityProvider,
    options: dict[str, Any],
    expected: ProvisioningSettings,
) -> None:
    """
    The options decide whether users are created, with roles named by their id or name.

    A role that no longer exists stays in the mapping as it was entered, so that its group
    does not fall back to the default role.

    :param options: The stored options.
    :param expected: The provisioning of the provider, with <family> for the custom role.
    """
    family = await auth_manager.create_role("Family", [])
    await auth_manager.create_role("Gone", [])
    provider = await _load(auth_manager.mass, issuer=idp.issuer, options=options)
    auth_manager._custom_roles = {family.role_id: family}

    provisioning = provider.provisioning

    expected.role_mapping = {
        group: family.role_id if role == "<family>" else role
        for group, role in expected.role_mapping.items()
    }
    assert provisioning == expected


@pytest.mark.parametrize(
    ("role_mapping", "valid"),
    [
        (["family=User", "staff = admin"], True),
        ([], True),
        (["family"], False),
        (["=User"], False),
        (["family="], False),
        (["family=Nobody"], False),
        (["family=Guest"], False),
        (["family=service"], False),
    ],
)
async def test_the_role_mapping_option_only_takes_roles_a_new_user_can_get(
    provider: OIDCAuthProvider, role_mapping: list[str], valid: bool
) -> None:
    """
    The role mapping is stored only when each entry gives a group a role sign-ins can get.

    :param role_mapping: The entries of the option.
    :param valid: Whether the option accepts them.
    """
    entry = next(e for e in await provider.get_config_entries() if e.key == "role_mapping")
    assert entry.validate is not None

    assert entry.validate(role_mapping) is valid


async def test_a_role_mapping_that_can_not_be_read_creates_nobody(
    auth_manager: AuthenticationManager, idp: IdentityProvider
) -> None:
    """A mapping that was not stored through the options turns creating users off."""
    provider = await _load(auth_manager.mass, issuer=idp.issuer, options={"create_users": True})
    provider.config.values["role_mapping"].value = ["family"]

    assert provider.provisioning == ProvisioningSettings()
    assert not (await _sign_in(auth_manager, idp)).success
    assert await auth_manager.list_users() == []


async def test_invalid_settings_fail_the_load(auth_manager: AuthenticationManager) -> None:
    """Settings the client refuses fail the load with a clear error."""
    with pytest.raises(SetupFailedError, match="settings are not valid"):
        await _load(auth_manager.mass, issuer="http://idp.example")


async def _load(
    mass: MusicAssistant,
    *,
    name: str | None = None,
    options: dict[str, Any] | None = None,
    **setup_data: Any,
) -> OIDCAuthProvider:
    """
    Load the provider, without looking for the identity provider.

    :param mass: The server to load the provider on.
    :param name: The name the user gave to the instance, if any.
    :param options: The options that differ from their defaults.
    :param setup_data: The setup data that differs from a confidential generic client.
    """
    manifest = ProviderManifest.from_dict(
        json.loads((Path(oidc.__file__).parent / "manifest.json").read_text())
    )
    config = ProviderConfig(
        values={},
        type=ProviderType.AUTH,
        domain="oidc",
        instance_id=INSTANCE_ID,
        enabled=True,
        name=name,
    )
    values = {
        "preset": "generic",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "token_endpoint_auth_method": "client_secret_basic",
        "verify_ssl": True,
        **setup_data,
    }
    raw_config = {**config.to_raw(), "values": options or {}, "setup_data": values}
    mass.config.set(f"providers/{INSTANCE_ID}", raw_config)
    provider = OIDCAuthProvider(mass, manifest, config)
    provider.config = cast(
        "ProviderConfig", ProviderConfig.parse(await provider.get_config_entries(), raw_config)
    )
    await provider.handle_async_init()
    provider.available = True
    mass._providers[INSTANCE_ID] = provider
    return provider


async def _sign_in(auth_manager: AuthenticationManager, idp: IdentityProvider) -> AuthResult:
    """
    Sign in at the identity provider and return what core makes of it, with its own lookup.

    :param auth_manager: The authentication manager to sign in with.
    :param idp: The identity provider.
    """
    started = await auth_manager.get_authorization_url(INSTANCE_ID)
    assert started is not None
    callback = idp.authorize(started[0])
    return await auth_manager.handle_oauth_callback(
        callback["code"], callback["state"], callback.get("iss")
    )


async def _complete(
    auth_manager: AuthenticationManager, callback: dict[str, str]
) -> ExternalIdentity | None:
    """
    Complete a sign-in through core and return the identity it gets, None when refused.

    :param auth_manager: The authentication manager the sign-in was started with.
    :param callback: The parameters the browser returns with.
    """
    provider = auth_manager.mass._providers[INSTANCE_ID]
    with patch.object(provider, "resolve_user", AsyncMock()) as get_user:
        result = await auth_manager.handle_oauth_callback(
            callback["code"], callback["state"], callback.get("iss")
        )
    assert result.success is get_user.called
    if not get_user.called:
        return None
    identity = get_user.call_args.args[0]
    assert isinstance(identity, ExternalIdentity)
    return identity
