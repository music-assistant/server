"""Tests for the setup flow of the OpenID Connect sign-in provider."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.auth import AuthProviderType, Role, UserRole
from music_assistant_models.enums import FlowStepType

from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.helpers.login_flow import ExternalIdentity
from music_assistant.models.setup_flow import SetupFlowContext, SetupFlowError, SetupSession
from music_assistant.providers.oidc import setup_flow
from music_assistant.providers.oidc.setup_flow import _describe_identity, run_setup
from music_assistant.providers.oidc.sign_in import ClaimNames
from tests.helpers.test_oidc import CLIENT_ID, CLIENT_SECRET

if TYPE_CHECKING:
    from music_assistant_models.setup_flow import SetupFlowStep

    from music_assistant.controllers.webserver.auth import AuthenticationManager
    from music_assistant.mass import MusicAssistant
    from tests.helpers.test_oidc import IdentityProvider

EXTERNAL_URL = "https://music.example"
BASE_URL = "http://192.0.2.10:8095"
CLIENT = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
ROLES = [
    Role(role_id="admin", name="Administrator", scopes=[], builtin=True),
    Role(role_id="user", name="User", scopes=[], builtin=True),
]

type StartFlow = Callable[..., "Flow"]


class Flow:
    """A running setup flow that a test answers the forms of."""

    def __init__(self, mass: Any, kind: Literal["setup", "reconfigure"], data: Any) -> None:
        """
        Start the flow.

        :param mass: The (mocked) server.
        :param kind: Whether to set up a new instance or to reconfigure one.
        :param data: The stored setup data of the instance.
        """
        self.finish = AsyncMock(return_value={"instance_id": "oidc--test"})
        self.session = SetupSession(
            mass=mass,
            flow_id="test",
            context=SetupFlowContext(
                kind=kind,
                reason="user",
                domain="oidc",
                instance_id="oidc--test" if kind == "reconfigure" else None,
                setup_data=data,
            ),
            finish_handler=self.finish,
        )
        self.task = asyncio.create_task(run_setup(self.session))

    @property
    def saved(self) -> dict[str, Any]:
        """Return the setup data the flow finished with."""
        self.finish.assert_awaited()
        saved: dict[str, Any] = self.finish.call_args.args[1]
        return saved

    async def step(self) -> SetupFlowStep:
        """Wait for the next form, or for the end of the flow, and return it."""
        async with asyncio.timeout(5):
            while (step := self.session.current_step) is None or step.type is FlowStepType.PROGRESS:
                await self.session._step_changed.wait()
                self.session._step_changed.clear()
                if self.task.done():
                    self.task.result()
        return step

    async def submit(self, **values: Any) -> SetupFlowStep:
        """
        Submit the current form and return the step that follows.

        :param values: The values of the form.
        """
        submitted = await self.step()
        assert self.session.handle_submit(values) is None
        async with asyncio.timeout(5):
            while self.session.current_step is submitted:
                await self.session._step_changed.wait()
                self.session._step_changed.clear()
        return await self.step()

    async def finish_without_test(self) -> SetupFlowStep:
        """Leave what follows the client as it is, without a test, and return the last step."""
        step = await self.step()
        if step.step_id == "provisioning":
            step = await self.submit()
        assert step.step_id == "test"
        return await self.submit(test_sign_in=False)


@pytest.fixture
def flow_mass(idp: IdentityProvider) -> MagicMock:
    """
    Return a server that has an external URL and trusts the identity provider.

    :param idp: The identity provider.
    """
    mass = MagicMock()
    mass.http_session = idp.session
    mass.webserver.external_url = EXTERNAL_URL
    mass.webserver.base_url = BASE_URL
    mass.webserver.auth.get_provisioning_roles.return_value = ROLES
    mass.webserver.get_auth_callback_base = partial(
        WebserverController.get_auth_callback_base, mass.webserver
    )
    mass.config.get_provider_configs = AsyncMock(return_value=[])
    return mass


@pytest.fixture
async def start(flow_mass: MagicMock) -> AsyncGenerator[StartFlow]:
    """
    Return a function that starts a setup flow, which ends with the test.

    :param flow_mass: The server to run the flow on.
    """
    flows: list[Flow] = []

    def _start(setup_data: dict[str, Any] | None = None) -> Flow:
        flows.append(Flow(flow_mass, "reconfigure" if setup_data else "setup", setup_data or {}))
        return flows[-1]

    yield _start
    for flow in flows:
        flow.task.cancel()
    await asyncio.gather(*(flow.task for flow in flows), return_exceptions=True)


async def test_set_up_test_and_sign_in(mass: MusicAssistant, idp: IdentityProvider) -> None:
    """A setup on a real server tests the sign-in, links it, and signs in with what it stored."""
    auth = mass.webserver.auth
    admin = await auth.create_user("admin", role=UserRole.ADMIN)
    set_current_user(admin)
    try:
        step = await mass.config.setup_provider("oidc")
    finally:
        set_current_user(None)
    step = await _submit(mass, step, preset="authelia")
    # the certificate of the identity provider is not one the server trusts
    step = await _submit(mass, step, issuer=idp.issuer, verify_ssl=True)
    assert step.errors == {"issuer": "issuer_unreachable"}
    step = await _submit(mass, step, issuer=idp.issuer, verify_ssl=False)
    assert step.step_id == "client"
    step = await _submit(mass, step, **CLIENT)
    assert step.step_id == "provisioning"
    step = await _submit(mass, step)
    assert step.step_id == "test"

    step = await _submit(mass, step, test_sign_in=True)
    assert step.type is FlowStepType.EXTERNAL
    assert step.url is not None
    response = await _return_from_idp(mass, idp, step.url)
    assert response.status == 200
    assert "The sign-in worked" in (response.text or "")
    step = await _wait_for_step(mass, step, "test_result")
    assert step.translation_params == [
        "- `sub`: `subject-1`\n"
        "- `preferred_username`: `listener`\n"
        "- `name`: `A Listener`\n"
        "- `email`: `listener@example.com`\n"
        "- `email_verified`: `true`\n"
        "- `groups`: -"
    ]
    # the test signs nobody in and stores nothing by itself
    assert await auth.identities.get_identity(idp.issuer, "subject-1") is None
    step = await _submit(mass, step, link_to_my_account=True)
    assert step.type is FlowStepType.FINISH, step
    assert step.step_id == "finish_linked"
    assert step.result is not None
    instance_id = step.result["instance_id"]

    stored = mass.config.get(f"providers/{instance_id}")
    assert CLIENT_SECRET not in str(stored)
    assert stored["values"] == {"scopes": "openid profile email groups"}
    provider = mass.get_provider(instance_id)
    assert provider is not None
    assert provider.name == "OpenID Connect"
    await _wait_for_identity(auth, idp.issuer, "subject-1")
    linked = await auth.identities.get_user_identities(admin.user_id)
    assert [(identity.subject, identity.provider_id) for identity in linked] == [
        ("subject-1", instance_id)
    ]

    # the linked identity signs in the administrator, through the account lookup of the server
    started = await auth.get_authorization_url(instance_id)
    assert started is not None
    with patch.object(auth, "create_token", wraps=auth.create_token) as create_token:
        response = await _return_from_idp(mass, idp, started[0])
    assert response.status == 200
    assert create_token.await_args is not None
    assert create_token.await_args.args[0].user_id == admin.user_id


async def test_a_set_up_that_creates_users_signs_in_a_new_identity(
    mass: MusicAssistant, idp: IdentityProvider
) -> None:
    """What a setup stores about new users gives an identity without a user one, by its group."""
    auth = mass.webserver.auth
    step = await _go_to_the_test(
        mass, idp, create_users=True, default_role="user", role_mapping=["family=Administrator"]
    )
    step = await _submit(mass, step, test_sign_in=False)
    assert step.type is FlowStepType.FINISH, step
    assert step.result is not None
    instance_id = step.result["instance_id"]
    assert mass.config.get(f"providers/{instance_id}")["values"] == {
        "create_users": True,
        "default_role": "user",
        "role_mapping": ["family=Administrator"],
    }
    idp.userinfo_overrides = {"groups": ["family"]}

    started = await auth.get_authorization_url(instance_id)
    assert started is not None
    with patch.object(auth, "create_token", wraps=auth.create_token) as create_token:
        response = await _return_from_idp(mass, idp, started[0])

    assert response.status == 200
    assert create_token.await_args is not None
    user = create_token.await_args.args[0]
    assert (user.username, user.role) == ("listener", UserRole.ADMIN)
    assert [existing.user_id for existing in await auth.list_users()] == [user.user_id]


async def test_a_role_that_is_deleted_keeps_its_entry_when_other_options_are_saved(
    mass: MusicAssistant, idp: IdentityProvider
) -> None:
    """The members of a group whose role is gone get no user, also after a change of the options."""
    auth = mass.webserver.auth
    role = await auth.create_role("Kids", [])
    role_mapping = ["family=Administrator", "kids=Kids"]
    step = await _go_to_the_test(mass, idp, create_users=True, role_mapping=role_mapping)
    step = await _submit(mass, step, test_sign_in=False)
    assert step.result is not None
    instance_id = step.result["instance_id"]
    await auth.delete_role(role.role_id)

    config = await mass.config.save_provider_config(
        "oidc", {"display_name_claim": "nickname"}, instance_id
    )

    assert config.get_value("role_mapping") == role_mapping
    assert mass.config.get(f"providers/{instance_id}")["values"] == {
        "create_users": True,
        "default_role": "user",
        "display_name_claim": "nickname",
        "role_mapping": role_mapping,
    }
    idp.userinfo_overrides = {"groups": ["kids"]}
    started = await auth.get_authorization_url(instance_id)
    assert started is not None
    response = await _return_from_idp(mass, idp, started[0])
    assert response.status == 400
    assert "No account could be created" in (response.text or "")
    assert await auth.list_users() == []


@pytest.mark.parametrize(
    ("failure", "error", "translation_key"),
    [
        (
            "wrong_secret",
            "The identity provider did not accept the sign-in of Music Assistant",
            "token_exchange_failed",
        ),
        (
            "refused",
            "The sign-in was cancelled or refused at the identity provider.",
            "idp_refused",
        ),
        (
            "changed",
            "The identity provider can no longer be used the way it is set up",
            "idp_misconfigured",
        ),
        ("not_returned", "test_timed_out", None),
    ],
)
async def test_a_failed_test_is_shown_and_can_be_left_out(
    mass: MusicAssistant,
    idp: IdentityProvider,
    failure: str,
    error: str,
    translation_key: str | None,
) -> None:
    """
    A test that fails tells why on the form it was started from, and the setup can go on.

    :param failure: What goes wrong with the test.
    :param error: The error the form shows.
    :param translation_key: The key the error is translated with, None for one of the provider.
    """
    step = await _go_to_the_test(mass, idp)

    if failure == "changed":
        # the sign-in can not even be started
        idp.metadata_overrides = {"issuer": "https://another-issuer.example"}
        step = await _submit(mass, step, test_sign_in=True)
    elif failure == "not_returned":
        with patch.object(setup_flow, "PENDING_LOGIN_TTL", 0.05):
            step = await _submit(mass, step, test_sign_in=True)
            step = await _wait_for_step(mass, step, "test")
    else:
        step = await _submit(mass, step, test_sign_in=True)
        assert step.url is not None
        idp.token_status = 400 if failure == "wrong_secret" else 200
        response = await _return_from_idp(mass, idp, step.url, refused=failure == "refused")
        assert response.status == 400
        step = await _wait_for_step(mass, step, "test")

    assert step.step_id == "test"
    assert step.errors == {"base": error}
    assert {name: ref.key for name, ref in step.error_translations.items()} == (
        {"base": translation_key} if translation_key else {}
    )
    auth = mass.webserver.auth
    assert not auth.pending_logins._pending._entries
    assert not auth._sign_in_tests
    step = await _submit(mass, step, test_sign_in=False)
    assert step.type is FlowStepType.FINISH, step
    assert await auth.list_users() == []


async def test_a_test_without_a_user_to_link_to_only_shows_its_result(
    mass: MusicAssistant, idp: IdentityProvider
) -> None:
    """A flow that no user started, or a sign-in another user holds, offers no link."""
    auth = mass.webserver.auth
    holder = await auth.create_user("holder")
    step = await _go_to_the_test(mass, idp)
    step = await _submit(mass, step, test_sign_in=True)
    assert step.url is not None
    await _return_from_idp(mass, idp, step.url)
    step = await _wait_for_step(mass, step, "test_result")

    assert step.entries == []
    step = await _submit(mass, step)
    assert step.type is FlowStepType.FINISH, step
    assert step.step_id == "finish"
    assert await auth.identities.get_user_identities(holder.user_id) == []


async def test_a_set_up_tells_that_the_sign_in_was_not_linked(
    mass: MusicAssistant, idp: IdentityProvider
) -> None:
    """A tested sign-in that the user leaves unlinked ends with a step that says so."""
    auth = mass.webserver.auth
    admin = await auth.create_user("admin", role=UserRole.ADMIN)
    set_current_user(admin)
    try:
        step = await _go_to_the_test(mass, idp)
    finally:
        set_current_user(None)
    step = await _submit(mass, step, test_sign_in=True)
    assert step.url is not None
    await _return_from_idp(mass, idp, step.url)
    step = await _wait_for_step(mass, step, "test_result")

    step = await _submit(mass, step, link_to_my_account=False)

    assert step.type is FlowStepType.FINISH, step
    assert step.step_id == "finish_not_linked"
    assert await auth.identities.get_user_identities(admin.user_id) == []


def test_the_test_shows_that_a_claim_is_cut_off() -> None:
    """A long claim ends in an ellipsis, and the groups have more room than the others."""
    identity = ExternalIdentity(
        AuthProviderType.OIDC, "https://idp.example", "s" * 200, display_name="n" * 201
    )
    many_groups = replace(identity, groups=["g" * 600, "h" * 600])

    short = _describe_identity(replace(identity, groups=["g" * 600]), ClaimNames()).split("\n")
    long = _describe_identity(many_groups, ClaimNames()).split("\n")

    assert short[0] == f"- `sub`: `{'s' * 200}`"
    assert short[2] == f"- `name`: `{'n' * 200}…`"
    assert short[5] == f"- `groups`: `{'g' * 600}`"
    assert long[5] == f"- `groups`: `{'g' * 600}, {'h' * 398}…`"


async def test_new_instance(start: StartFlow, idp: IdentityProvider) -> None:
    """A new instance stores the published issuer and how the client authenticates."""
    flow = start()
    assert (await flow.step()).step_id == "preset"
    step = await flow.submit(preset="keycloak")
    assert step.step_id == "issuer"
    assert step.translation_params == ["https://keycloak.example.com/realms/example"]
    # pasted from the provider, whose issuer has a trailing slash
    step = await flow.submit(issuer=f" {idp.issuer}.well-known/openid-configuration")
    assert step.step_id == "client"
    assert step.translation_params == [
        f"- `{BASE_URL}/auth/callback`\n- `{EXTERNAL_URL}/auth/callback`"
    ]
    assert step.copy_text is None
    step = await flow.submit(client_id=f" {CLIENT_ID} ", client_secret=CLIENT_SECRET)
    assert step.step_id == "provisioning"
    assert [(entry.key, entry.default_value) for entry in step.entries] == [
        ("create_users", False),
        ("default_role", "user"),
        ("role_mapping", []),
    ]
    step = await flow.finish_without_test()

    assert step.type is FlowStepType.FINISH
    assert flow.saved == {
        "preset": "keycloak",
        "issuer": idp.issuer,
        "verify_ssl": True,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "token_endpoint_auth_method": "client_secret_basic",
    }
    assert flow.session.finish_options == {}


async def test_google_needs_an_https_external_url(start: StartFlow, flow_mass: MagicMock) -> None:
    """Google is refused without an https external URL, and its issuer is filled in."""
    flow_mass.webserver.external_url = None
    flow = start()
    step = await flow.submit(preset="google")
    assert step.step_id == "preset"
    assert step.errors == {"preset": "external_url_required"}
    flow_mass.webserver.external_url = EXTERNAL_URL
    step = await flow.submit(preset="google")
    assert step.entries[0].value == "https://accounts.google.com"

    metadata = {"issuer": "https://accounts.google.com"}
    with patch(
        "music_assistant.providers.oidc.setup_flow.discover", AsyncMock(return_value=metadata)
    ):
        step = await flow.submit()
    assert step.translation_params == [
        f"- `{EXTERNAL_URL}/auth/callback`\n- `https://app.music-assistant.io/auth/callback/`"
    ]
    assert step.copy_text is None


async def test_a_single_redirect_uri_can_be_copied(
    start: StartFlow, flow_mass: MagicMock, idp: IdentityProvider
) -> None:
    """A server with one address shows its redirect URI once, to copy."""
    flow_mass.webserver.external_url = None
    flow = start()
    await flow.submit(preset="generic")
    step = await flow.submit(issuer=idp.issuer)
    assert step.translation_params == [""]
    assert step.copy_text == f"{BASE_URL}/auth/callback"


@pytest.mark.parametrize(
    ("issuer", "overrides", "error"),
    [
        ("http://idp.example", {}, "issuer_invalid_url"),
        ("idp.example", {}, "issuer_invalid_url"),
        ("https://idp.example/?tenant=1", {}, "issuer_invalid_url"),
        ("https://127.0.0.1:1", {}, "issuer_unreachable"),
        (None, {"issuer": "https://another-issuer.example"}, "issuer_mismatch"),
        (None, {"code_challenge_methods_supported": ["plain"]}, "issuer_no_pkce"),
    ],
)
async def test_unusable_issuer(
    start: StartFlow, idp: IdentityProvider, issuer: str | None, overrides: Any, error: str
) -> None:
    """
    An issuer that can not be used is explained, and can be corrected.

    :param issuer: The issuer that is entered, None for the one of the identity provider.
    :param overrides: What is different in the discovery document.
    :param error: The expected error.
    """
    idp.metadata_overrides = overrides
    flow = start()
    await flow.submit(preset="generic")
    entered = issuer or idp.issuer
    step = await flow.submit(issuer=entered)
    assert step.errors == {"issuer": error}
    assert step.entries[0].value == entered
    idp.metadata_overrides = {}
    assert (await flow.submit(issuer=idp.issuer)).step_id == "client"


async def test_an_issuer_is_set_up_once(
    start: StartFlow, flow_mass: MagicMock, idp: IdentityProvider
) -> None:
    """A second instance for the same issuer is refused; its own instance is not in the way."""
    config = SimpleNamespace(instance_id="oidc--test")
    flow_mass.config.get_provider_configs.return_value = [config]
    flow_mass.config.get_provider_setup_value.return_value = idp.issuer
    flow = start()
    await flow.submit(preset="generic")
    step = await flow.submit(issuer=idp.issuer.rstrip("/"))
    assert step.errors == {"issuer": "issuer_already_configured"}

    flow = start({"preset": "generic", "issuer": idp.issuer, **CLIENT})
    assert (await flow.submit()).step_id == "client"


async def test_an_issuer_is_set_up_once_by_two_flows(
    start: StartFlow, flow_mass: MagicMock, idp: IdentityProvider
) -> None:
    """The issuer is refused when another setup finished with it while the client was entered."""
    flow = start()
    await flow.submit(preset="generic")
    assert (await flow.submit(issuer=idp.issuer)).step_id == "client"
    config = SimpleNamespace(instance_id="oidc--other")
    flow_mass.config.get_provider_configs.return_value = [config]
    flow_mass.config.get_provider_setup_value.return_value = idp.issuer

    step = await flow.submit(**CLIENT)

    assert step.errors == {"base": "issuer_already_configured"}
    flow.finish.assert_not_awaited()


async def test_a_client_id_of_only_spaces_is_refused(
    start: StartFlow, idp: IdentityProvider
) -> None:
    """A client ID of only spaces is an empty one."""
    flow = start()
    await flow.submit(preset="generic")
    await flow.submit(issuer=idp.issuer)

    step = await flow.submit(client_id="  ", client_secret=CLIENT_SECRET)

    assert step.errors == {"client_id": "required"}
    flow.finish.assert_not_awaited()


@pytest.mark.parametrize(
    ("stored", "submitted", "secret"),
    [
        ({}, {}, CLIENT_SECRET),
        ({}, {"client_secret": "new-secret"}, "new-secret"),
        ({}, {"client_id": "another-client"}, ""),
        ({"issuer": "https://former-idp.example/"}, {}, ""),
    ],
    ids=["kept", "replaced", "other_client", "other_issuer"],
)
async def test_reconfigure_keeps_the_secret_of_the_same_client(
    start: StartFlow, idp: IdentityProvider, stored: Any, submitted: Any, secret: str
) -> None:
    """
    An empty secret keeps the stored one, but never hands it to another provider or client.

    :param stored: The stored setup data that differs.
    :param submitted: The values that are entered in the client form.
    :param secret: The secret that is expected to be stored.
    """
    data = {"preset": "authelia", "issuer": idp.issuer, "verify_ssl": True, **CLIENT, **stored}
    flow = start(data)
    step = await flow.submit(issuer=idp.issuer)
    assert all(entry.value is None for entry in step.entries if entry.key == "client_secret")
    # a reconfigure leaves the options to the settings of the provider
    assert (await flow.submit(**submitted)).step_id == "test"
    await flow.finish_without_test()
    assert flow.saved["client_secret"] == secret
    assert flow.saved["token_endpoint_auth_method"] == ("client_secret_basic" if secret else "none")
    assert flow.session.finish_options == {}


async def test_client_the_provider_does_not_accept(start: StartFlow, idp: IdentityProvider) -> None:
    """A secret the provider has no authentication for is refused, as is a client that fails to load."""
    idp.metadata_overrides = {"token_endpoint_auth_methods_supported": ["private_key_jwt"]}
    flow = start()
    await flow.submit(preset="generic")
    await flow.submit(issuer=idp.issuer)
    step = await flow.submit(**CLIENT)
    assert step.errors == {"base": "client_auth_unsupported"}
    idp.metadata_overrides = {"token_endpoint_auth_methods_supported": ["client_secret_post"]}
    flow = start()
    await flow.submit(preset="generic")
    await flow.submit(issuer=idp.issuer)
    flow.finish.side_effect = SetupFlowError("The provider does not load")
    await flow.submit(**CLIENT)
    step = await flow.finish_without_test()
    assert step.step_id == "test"
    assert step.errors == {"base": "The provider does not load"}
    flow.finish.side_effect = None
    assert (await flow.submit(test_sign_in=False)).type is FlowStepType.FINISH
    assert flow.saved["token_endpoint_auth_method"] == "client_secret_post"


@pytest.mark.parametrize(
    "overrides",
    [
        {"token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"]},
        {"code_challenge_methods_supported": None},
    ],
    ids=["public_client_not_listed", "pkce_not_listed"],
)
async def test_what_a_provider_leaves_out_of_discovery_is_not_in_the_way(
    start: StartFlow, idp: IdentityProvider, overrides: Any
) -> None:
    """
    A public client is set up at a provider that does not list public clients or PKCE.

    :param overrides: What is different in the discovery document.
    """
    idp.metadata_overrides = overrides
    flow = start()
    await flow.submit(preset="generic")
    await flow.submit(issuer=idp.issuer)
    await flow.submit(client_id=CLIENT_ID)
    assert (await flow.finish_without_test()).type is FlowStepType.FINISH
    assert flow.saved["client_secret"] == ""
    assert flow.saved["token_endpoint_auth_method"] == "none"


@pytest.mark.parametrize(
    ("submitted", "error", "options"),
    [
        ({"create_users": False, "role_mapping": ["not a mapping"]}, None, {}),
        (
            {"create_users": True, "default_role": "admin", "role_mapping": []},
            None,
            {"create_users": True, "default_role": "admin", "role_mapping": []},
        ),
        (
            {"create_users": True, "role_mapping": ["family=Administrator", "staff = user"]},
            None,
            {
                "create_users": True,
                "default_role": "user",
                "role_mapping": ["family=Administrator", "staff = user"],
            },
        ),
        ({"create_users": True, "role_mapping": ["family"]}, "role_mapping_invalid", None),
        ({"create_users": True, "role_mapping": ["family=Guest"]}, "role_unknown", None),
        ({"create_users": True, "role_mapping": ["family=service"]}, "role_unknown", None),
    ],
    ids=["off", "default_role", "mapping", "no_role", "guest_role", "service_role"],
)
async def test_provisioning_of_a_new_instance(
    start: StartFlow, idp: IdentityProvider, submitted: Any, error: str | None, options: Any
) -> None:
    """
    A new instance asks whether to create users, and stores that only when it is turned on.

    :param submitted: The values that are entered in the provisioning form.
    :param error: The error of the role mapping, None when it is accepted.
    :param options: The options the flow finishes with, None when it does not go on.
    """
    flow = start()
    await flow.submit(preset="generic")
    await flow.submit(issuer=idp.issuer)
    await flow.submit(**CLIENT)

    step = await flow.submit(**submitted)

    if error:
        assert step.step_id == "provisioning"
        assert step.errors == {"role_mapping": error}
        return
    assert step.step_id == "test"
    await flow.submit(test_sign_in=False)
    assert flow.session.finish_options == options


async def _go_to_the_test(
    mass: MusicAssistant, idp: IdentityProvider, **provisioning: Any
) -> SetupFlowStep:
    """
    Start a setup on a real server and return its last form, which offers the test.

    :param mass: The server the flow runs on.
    :param idp: The identity provider to set up.
    :param provisioning: The values of the provisioning form that differ from its defaults.
    """
    step = await mass.config.setup_provider("oidc")
    step = await _submit(mass, step, preset="generic")
    step = await _submit(mass, step, issuer=idp.issuer, verify_ssl=False)
    step = await _submit(mass, step, **CLIENT)
    step = await _submit(mass, step, **provisioning)
    assert step.step_id == "test"
    return step


async def _submit(mass: MusicAssistant, step: SetupFlowStep, **values: Any) -> SetupFlowStep:
    """
    Submit a form of a flow on a real server and return the step that follows.

    :param mass: The server the flow runs on.
    :param step: The form.
    :param values: The values of the form.
    """
    step = await mass.config.submit_setup_flow(step.flow_id, values)
    async with asyncio.timeout(10):
        while step.type is FlowStepType.PROGRESS:
            await asyncio.sleep(0.01)
            step = await mass.config.get_setup_flow(step.flow_id)
    return step


async def _wait_for_step(mass: MusicAssistant, step: SetupFlowStep, step_id: str) -> SetupFlowStep:
    """
    Wait until a flow on a real server shows a form and return it.

    :param mass: The server the flow runs on.
    :param step: A step of the flow.
    :param step_id: The id of the form to wait for.
    """
    async with asyncio.timeout(10):
        while step.step_id != step_id or step.type is not FlowStepType.FORM:
            await asyncio.sleep(0.01)
            step = await mass.config.get_setup_flow(step.flow_id)
    return step


async def _return_from_idp(
    mass: MusicAssistant, idp: IdentityProvider, authorization_url: str, *, refused: bool = False
) -> web.Response:
    """
    Sign in at the identity provider and return what the callback of the server answers.

    :param mass: The server the browser returns to.
    :param idp: The identity provider.
    :param authorization_url: The URL the browser was sent to.
    :param refused: Whether the identity provider refuses the sign-in.
    """
    callback = idp.authorize(authorization_url)
    if refused:
        callback = {"state": callback["state"], "error": "access_denied"}
    request = make_mocked_request(
        "GET", f"/auth/callback?{urlencode(callback)}", app=web.Application()
    )
    return await mass.webserver._handle_auth_callback(request)


async def _wait_for_identity(auth: AuthenticationManager, issuer: str, subject: str) -> None:
    """
    Wait until an identity is stored, which a flow does right after its last step.

    :param auth: The authentication manager.
    :param issuer: The issuer of the identity.
    :param subject: The subject of the identity.
    """
    async with asyncio.timeout(10):
        while await auth.identities.get_identity(issuer, subject) is None:
            await asyncio.sleep(0.01)
