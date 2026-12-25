"""Tests for the setup flow of the OpenID Connect sign-in provider."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import FlowStepType

from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.models.setup_flow import (
    AbortFlow,
    SetupFlowContext,
    SetupFlowError,
    SetupSession,
)
from music_assistant.providers.oidc.setup_flow import run_setup
from tests.helpers.test_oidc import CLIENT_ID, CLIENT_SECRET

if TYPE_CHECKING:
    from music_assistant_models.setup_flow import SetupFlowStep

    from music_assistant.mass import MusicAssistant
    from tests.helpers.test_oidc import IdentityProvider

EXTERNAL_URL = "https://music.example"
BASE_URL = "http://192.0.2.10:8095"
CLIENT = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}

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


async def test_set_up_and_sign_in(mass: MusicAssistant, idp: IdentityProvider) -> None:
    """What the setup flow stores on a real server is enough to sign in with."""

    async def _submit(step: SetupFlowStep, **values: Any) -> SetupFlowStep:
        step = await mass.config.submit_setup_flow(step.flow_id, values)
        async with asyncio.timeout(10):
            while step.type is FlowStepType.PROGRESS:
                await asyncio.sleep(0.01)
                step = await mass.config.get_setup_flow(step.flow_id)
        return step

    mass.dev_mode = True
    step = await mass.config.setup_provider("oidc")
    step = await _submit(step, preset="authelia")
    # the certificate of the identity provider is not one the server trusts
    step = await _submit(step, issuer=idp.issuer, verify_ssl=True)
    assert step.errors == {"issuer": "issuer_unreachable"}
    step = await _submit(step, issuer=idp.issuer, verify_ssl=False)
    assert step.step_id == "client"
    step = await _submit(step, **CLIENT)
    assert step.type is FlowStepType.FINISH, step
    assert step.result is not None
    instance_id = step.result["instance_id"]

    stored = mass.config.get(f"providers/{instance_id}")
    assert CLIENT_SECRET not in str(stored)
    assert stored["values"] == {"scopes": "openid profile email groups"}
    provider = mass.get_provider(instance_id)
    assert provider is not None
    assert provider.name == "OpenID Connect"

    auth = mass.webserver.auth
    user = await auth.create_user("listener")
    started = await auth.get_authorization_url(instance_id)
    assert started is not None
    callback = idp.authorize(started[0])
    request = make_mocked_request(
        "GET", f"/auth/callback?{urlencode(callback)}", app=web.Application()
    )
    with patch.object(provider, "resolve_user", AsyncMock(return_value=user)) as resolve:
        response = await mass.webserver._handle_auth_callback(request)
    assert response.status == 200
    assert resolve.call_args.args[0].subject == "subject-1"


async def test_only_a_development_server_sets_it_up(start: StartFlow, flow_mass: MagicMock) -> None:
    """Nobody can sign in with the provider yet, so an ordinary server refuses to set it up."""
    flow_mass.dev_mode = False
    flow = start()

    with pytest.raises(AbortFlow, match="sign_in_not_supported"):
        async with asyncio.timeout(5):
            await flow.task

    flow.finish.assert_not_awaited()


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
    """A server with one address offers its redirect URI to copy."""
    flow_mass.webserver.external_url = None
    flow = start()
    await flow.submit(preset="generic")
    step = await flow.submit(issuer=idp.issuer)
    assert step.translation_params == [f"- `{BASE_URL}/auth/callback`"]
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
    await flow.submit(**submitted)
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
    step = await flow.submit(**CLIENT)
    assert step.errors == {"base": "The provider does not load"}
    flow.finish.side_effect = None
    assert (await flow.submit(**CLIENT)).type is FlowStepType.FINISH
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
    assert (await flow.submit(client_id=CLIENT_ID)).type is FlowStepType.FINISH
    assert flow.saved["client_secret"] == ""
    assert flow.saved["token_endpoint_auth_method"] == "none"
