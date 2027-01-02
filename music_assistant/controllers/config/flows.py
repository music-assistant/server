"""Setup flow engine: registry and API commands for interactive provider/player setup."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from aiohttp import (
    ClientConnectionError,
    ClientConnectorCertificateError,
    ClientConnectorError,
    ClientConnectorSSLError,
    ClientError,
    ClientResponseError,
    InvalidURL,
    NonHttpUrlClientError,
)
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    EventType,
    FlowStepType,
    MediaType,
    ProviderStage,
)
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidDataError,
    SetupFailedError,
)
from music_assistant_models.setup_flow import SetupFlowStep

from music_assistant.constants import CONF_IP_ADDRESS, CONF_PLAYER_PROTOCOLS, CONF_PROVIDERS
from music_assistant.controllers.config.helpers import _AUTH_ERROR_CODES
from music_assistant.controllers.config.troubleshoot import (
    AREA_PLAYER,
    AREA_PROVIDER,
    may_troubleshoot_players,
    run_troubleshooter,
)
from music_assistant.controllers.config.troubleshoot.helpers import (
    PLAYER_SAVED_STEP_ID,
    PROVIDER_SAVED_STEP_ID,
    STREAMS_SAVED_STEP_ID,
    TRANSLATION_OWNER,
)
from music_assistant.controllers.config.troubleshoot.player import get_group_leader_values
from music_assistant.helpers.api import api_command
from music_assistant.helpers.util import (
    import_module_in_thread,
    is_public_url,
    load_provider_module,
)
from music_assistant.models.setup_flow import (
    AbortFlow,
    FlowReason,
    SetupFlowContext,
    SetupFlowError,
    SetupSession,
    StepExpiredError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol

LOGGER = logging.getLogger(__name__)

# a flow with no client interaction or step changes for this long is garbage collected
IDLE_FLOW_TTL = 15 * 60
FLOW_SWEEP_INTERVAL = 60
# how long start/submit wait for the flow coroutine to produce the (next) step;
# generous because finish() may install requirements and load the provider
NEXT_STEP_TIMEOUT = 120
# bound on waiting for a cancelled flow's cleanup (author finally-blocks)
FLOW_ABORT_CLEANUP_TIMEOUT = 10


@dataclass(frozen=True)
class SetupFlowAccess:
    """Who may receive the steps of a setup flow and interact with it."""

    # required_scope: the scope the starting command required, or the scopes of which it
    # required one
    required_scope: Scope | tuple[Scope, ...]
    # owner_user_id: the user who started the flow; None when the server started it
    owner_user_id: str | None = None

    def allows(self, user: User) -> bool:
        """
        Return whether the given user may receive the flow's steps and interact with it.

        :param user: The user to check.
        """
        # imported here: the webserver helpers pull in the full auth stack,
        # which must not be imported with the config controller at startup
        from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
            has_scope,
        )

        if not has_scope(user, self.required_scope):
            return False
        # a flow is private to the user who started it; a user that manages
        # every music source sees them all
        return (
            self.owner_user_id is None
            or self.owner_user_id == user.user_id
            or has_scope(user, Scope.CONFIG_PROVIDERS_WRITE)
        )


@dataclass
class ActiveSetupFlow:
    """Registry record for a running setup flow."""

    session: SetupSession
    # target_key: identifies what the flow is (re)configuring; one flow per target
    target_key: str
    # access: who may receive and interact with the flow; re-checked on
    # every flows/* continuation command
    access: SetupFlowAccess
    task: asyncio.Task[None] | None = None


class SetupFlowMixin:
    """Mixin providing the setup flow engine for the ConfigController."""

    # registry of running flows, keyed by flow_id (lazily created per instance)
    _flows: dict[str, ActiveSetupFlow] | None = None
    _flow_sweep_handle: asyncio.TimerHandle | None = None
    # access records of recently finished flows: terminal steps can publish after
    # the registry pop (cancel-driven aborts), and the event filter still
    # needs to resolve them; bounded FIFO
    _finished_flow_access: dict[str, SetupFlowAccess] | None = None

    # Type hints for attributes/methods provided by the class this mixin is used with
    if TYPE_CHECKING:
        mass: MusicAssistant

        @property
        def onboard_done(self) -> bool: ...  # noqa: D102

        def get(self, key: str, default: Any = None) -> Any: ...  # noqa: D102

        def set(self, key: str, value: Any, immediate: bool = False) -> None: ...  # noqa: D102

        def set_protocol_setup_data(  # noqa: D102
            self, protocol_id: str, setup_data: dict[str, Any]
        ) -> None: ...

        def encrypt_string(self, str_value: str) -> str: ...  # noqa: D102

        def decrypt_string(self, encrypted_str: str) -> str: ...  # noqa: D102

        async def get_provider_configs(  # noqa: D102
            self, provider_type: Any = None, provider_domain: str | None = None
        ) -> list[ProviderConfig]: ...

        async def get_provider_config(self, instance_id: str) -> ProviderConfig: ...  # noqa: D102

        def update_provider_last_error(self, instance_id: str, error: Any) -> None: ...  # noqa: D102

        async def get_player_config(self, player_id: str) -> Any: ...  # noqa: D102

        async def save_player_config(  # noqa: D102
            self, player_id: str, values: dict[str, ConfigValueType]
        ) -> Any: ...

        async def save_provider_config(  # noqa: D102
            self,
            provider_domain: str,
            values: dict[str, ConfigValueType],
            instance_id: str | None = None,
        ) -> ProviderConfig: ...

        async def save_core_config(  # noqa: D102
            self, domain: str, values: dict[str, ConfigValueType]
        ) -> Any: ...

        async def _create_provider_instance(
            self,
            provider_domain: str,
            values: dict[str, ConfigValueType],
            setup_data: dict[str, Any] | None = None,
        ) -> ProviderConfig: ...

        def _access_caller(self) -> tuple[User | None, bool]: ...

        def _check_provider_setup_permission(self, manifest: ProviderManifest) -> None: ...

        def _check_provider_manage_permission(self, instance_id: str) -> None: ...

    @api_command("config/providers/setup", required_scope=Scope.CONFIG_PROVIDERS_OWN)
    async def setup_provider(self, provider_domain: str) -> SetupFlowStep:
        """
        Start the setup flow to add a new instance of the given provider.

        For a provider without a setup flow (no user input needed) the instance is
        created right away and a FINISH step is returned, so the add-provider path
        is uniform for all providers.

        A caller that does not manage every music source may only add a music service
        that allows more than one account; the new instance is then its own.

        :param provider_domain: Domain of the provider to add an instance of.
        """
        for manifest in self.mass.get_provider_manifests():
            if manifest.domain == provider_domain:
                break
        else:
            msg = f"Unknown provider domain: {provider_domain}"
            raise KeyError(msg)
        self._check_provider_setup_permission(manifest)
        owner = f"provider.{provider_domain}"
        # fail fast on conditions that would otherwise only surface at save
        if manifest.stage == ProviderStage.DEPRECATED:
            # a retired provider can never be set up again; its own strings explain
            # what to use instead
            return self._synthesized_step(FlowStepType.ABORT, owner, reason="provider_retired")
        existing = await self.get_provider_configs(provider_domain=provider_domain)
        if existing and not manifest.multi_instance:
            return self._synthesized_step(FlowStepType.ABORT, owner, reason="already_configured")
        if manifest.depends_on:
            dep_configs = await self.get_provider_configs(provider_domain=manifest.depends_on)
            if not any(dep_conf.enabled for dep_conf in dep_configs):
                return self._synthesized_step(
                    FlowStepType.ABORT, owner, reason="missing_dependency"
                )
        flow_module = await self._get_setup_flow_module(manifest)
        if flow_module is None:
            # zero-input provider: create the instance immediately and report it
            # as an (already) finished flow
            config = await self._create_provider_instance(provider_domain, {})
            return self._synthesized_step(
                FlowStepType.FINISH,
                owner,
                step_id=self._provider_finish_step_id(config.instance_id),
                result={"instance_id": config.instance_id},
            )
        target_key = f"provider_setup:{provider_domain}"
        user, manages_all_sources = self._access_caller()
        if manifest.multi_instance and user is not None:
            # users add their own account of a multi-account service side by side,
            # so each user's add flow is its own target
            target_key = f"{target_key}:{user.user_id}"
        context = SetupFlowContext(
            kind="setup",
            reason="user",
            domain=provider_domain,
            manages_all_sources=manages_all_sources,
            user=user,
        )
        return await self._start_flow(
            flow_coro=flow_module.run_setup,
            context=context,
            target_key=target_key,
            required_scope=Scope.CONFIG_PROVIDERS_OWN,
            finish_handler=self._finish_provider_setup,
        )

    @api_command("config/providers/reconfigure", required_scope=Scope.CONFIG_PROVIDERS_OWN)
    async def reconfigure_provider(self, instance_id: str) -> SetupFlowStep:
        """
        Start the reconfigure flow on an existing provider instance (covers reauth).

        A caller that does not manage every music source may only reconfigure a music
        source it owns, of a provider that members may set up themselves.

        :param instance_id: The provider instance to reconfigure.
        """
        raw_conf = self.get(f"{CONF_PROVIDERS}/{instance_id}")
        if not raw_conf:
            msg = f"No config found for provider id {instance_id}"
            raise KeyError(msg)
        self._check_provider_manage_permission(instance_id)
        domain: str = raw_conf["domain"]
        manifest = self.mass.get_provider_manifest(domain)
        if not manifest.self_service:
            # reconfiguring such a provider picks what it reads from, as setting it up does
            self._check_provider_setup_permission(manifest)
        owner = f"provider.{domain}"
        flow_module = await self._get_setup_flow_module(manifest)
        if flow_module is None:
            # flow-less providers have nothing to reconfigure;
            # their failures are environmental (reload/retry covers them)
            return self._synthesized_step(FlowStepType.ABORT, owner, reason="nothing_to_configure")
        user, manages_all_sources = self._access_caller()
        context = SetupFlowContext(
            kind="reconfigure",
            reason=self._reconfigure_reason(raw_conf.get("last_error")),
            domain=domain,
            instance_id=instance_id,
            setup_data=self._decrypt_values(raw_conf.get("setup_data") or {}),
            values=self._decrypt_values(raw_conf.get("values") or {}),
            manages_all_sources=manages_all_sources,
            user=user,
        )
        return await self._start_flow(
            flow_coro=flow_module.run_setup,
            context=context,
            target_key=f"provider_reconfigure:{instance_id}",
            required_scope=Scope.CONFIG_PROVIDERS_OWN,
            finish_handler=self._finish_provider_reconfigure,
        )

    @api_command("config/players/setup", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def setup_player(self, player_id: str) -> SetupFlowStep:
        """
        Start the setup flow for a player (e.g. pairing).

        The flow is that of one of the protocols of the player and persists to that
        protocol's own config. The player's own protocol comes first when it has a flow;
        else the single audio protocol that needs setup runs directly, or - when more than
        one does - a form lets the user pick which protocol to set up.

        Also serves on-demand re-runs: when nothing needs setup (anymore), the choice
        falls back to any protocol that merely has a flow, so a step the user skipped
        earlier - an optional pairing, say - remains reachable.

        :param player_id: The player to set up.
        """
        # deliberately no raise_unavailable: a player that needs setup is serialized
        # as unavailable, and that is exactly the player this command targets
        player = self.mass.players.get_player(player_id)
        if player is None:
            msg = f"Player {player_id} not found"
            raise KeyError(msg)
        target_key = f"player_setup:{player_id}"
        own = player.own_protocol
        if own is not None and own.implements_setup_flow:
            # the player's own protocol implements a setup flow: run it directly
            return await self._start_flow(
                flow_coro=own.run_setup_flow,
                context=self._protocol_flow_context(own),
                target_key=target_key,
                required_scope=Scope.CONFIG_PLAYERS_WRITE,
                finish_handler=self._finish_player_setup,
            )
        # no direct setup: hand over to the audio protocol(s), preferring the ones
        # that actually need setup and falling back to any that can re-run their flow
        protocols = self._audio_protocols_with_setup_flow(player, needing_only=True)
        if not protocols:
            protocols = self._audio_protocols_with_setup_flow(player, needing_only=False)
        if len(protocols) == 1:
            protocol = protocols[0]
            return await self._start_flow(
                flow_coro=protocol.run_setup_flow,
                context=self._protocol_flow_context(protocol),
                # key on the protocol: a direct setup of it must replace this flow
                target_key=f"player_setup:{protocol.protocol_id}",
                required_scope=Scope.CONFIG_PLAYERS_WRITE,
                finish_handler=self._finish_player_setup,
            )
        if protocols:
            return await self._start_flow(
                flow_coro=partial(self._run_protocol_selection_flow, protocols),
                context=self._protocol_flow_context(protocols[0]),
                target_key=target_key,
                required_scope=Scope.CONFIG_PLAYERS_WRITE,
                finish_handler=self._finish_player_setup,
            )
        # nothing on this player (or its protocols) to configure
        return self._synthesized_step(
            FlowStepType.ABORT, player.translation_owner, reason="nothing_to_configure"
        )

    @api_command(
        "config/troubleshoot",
        required_scope=(Scope.CONFIG_PROVIDERS_OWN, Scope.CONFIG_PLAYERS_WRITE),
    )
    async def troubleshoot(
        self,
        player_id: str | None = None,
        instance_id: str | None = None,
        area: str | None = None,
    ) -> SetupFlowStep:
        """
        Start the troubleshooter, which helps the user with a problem.

        Without a target or area it first asks what the problem is about: a player, a provider
        the caller may manage, or something else. It then asks what the user notices and offers
        what helps, which with an AI engine set up includes asking that engine about the problem
        in the user's own words. The flow finishes on one of these steps:

        - ``saved`` or ``provider_saved``: the chosen settings of the player or provider are
          saved; the result holds its ``player_id`` or ``instance_id``.
        - ``streams_saved``: the chosen settings of the stream server are saved, such as the
          address players fetch the audio from; the result holds the ``player_id``.
        - ``reconfigure``: the provider needs the user to sign in again; the result holds the
          ``instance_id`` to start ``config/providers/reconfigure`` for.
        - the step a problem of a player protocol hands over on, such as ``sendspin_sync``:
          something outside the troubleshooter helps, with nothing saved; the result holds the
          ``player_id``.
        - ``fixed``, ``rate_limited``, ``sync_retried`` or ``sync_running``: how things stand
          for the provider, with nothing saved; the result holds its ``instance_id``.
        - ``ai_answered``: the answer of the AI engine helped, with nothing saved and an empty
          result.
        - ``helped``: what the troubleshooter told the user to check helped, with nothing saved
          and an empty result.
        - ``delivery_options_tried`` or ``delivery_options_reset``: the player gets its audio by
          the delivery options the user picked to try until the server restarts, or by its own
          ones again, with nothing saved; the result holds the ``player_id``.
        - ``report_issue``: nothing helped, with nothing saved; the result holds the
          ``player_id``, the ``domain`` and ``instance_id`` of the provider the report is about
          (each empty when it does not apply), the ``problem``, its English ``summary``, the
          English ``details`` to report, the ``description`` of the problem in the user's own
          words and the ``ai_analysis`` of the AI engine, in English where the engine wrote one
          (both empty without one).

        :param player_id: The player to start at, which needs the scope to change its settings.
        :param instance_id: The provider instance to start at, which the caller must manage.
        :param area: The area to start at, where the user picks the player (``player``, which
            needs the scope to change the settings of players) or the provider (``provider``).
        """
        player: Player | None = None
        # a flow at a target asks the scope of that target, which a client may hold alone
        required_scope: Scope | tuple[Scope, ...] = (
            Scope.CONFIG_PROVIDERS_OWN,
            Scope.CONFIG_PLAYERS_WRITE,
        )
        if sum(arg is not None for arg in (player_id, instance_id, area)) > 1:
            raise InvalidDataError("Pass only one of player_id, instance_id and area")
        if area not in (None, AREA_PLAYER, AREA_PROVIDER):
            raise InvalidDataError(f"Unknown troubleshooter area: {area}")
        if (player_id is not None or area == AREA_PLAYER) and not may_troubleshoot_players():
            raise InsufficientPermissions(
                f"The {Scope.CONFIG_PLAYERS_WRITE.value} scope is required to troubleshoot a player"
            )
        if player_id is not None:
            if (player := self.mass.players.get_player(player_id)) is None:
                msg = f"Player {player_id} not found"
                raise KeyError(msg)
            target_key = f"player_troubleshoot:{player_id}"
            required_scope = Scope.CONFIG_PLAYERS_WRITE
        elif instance_id is not None:
            if not self.get(f"{CONF_PROVIDERS}/{instance_id}"):
                msg = f"No config found for provider id {instance_id}"
                raise KeyError(msg)
            self._check_provider_manage_permission(instance_id)
            target_key = f"provider_troubleshoot:{instance_id}"
            required_scope = Scope.CONFIG_PROVIDERS_OWN
        else:
            user, _ = self._access_caller()
            # one troubleshooter per user that is not at a target yet
            target_key = f"troubleshoot:{user.user_id if user else ''}"
            if area == AREA_PLAYER:
                required_scope = Scope.CONFIG_PLAYERS_WRITE
            elif area == AREA_PROVIDER:
                required_scope = Scope.CONFIG_PROVIDERS_OWN
        return await self._start_flow(
            flow_coro=partial(
                run_troubleshooter, player=player, instance_id=instance_id, area=area
            ),
            context=SetupFlowContext(kind="troubleshoot", reason="user", domain=""),
            target_key=target_key,
            required_scope=required_scope,
            finish_handler=self._finish_troubleshoot,
            translation_owner=TRANSLATION_OWNER,
        )

    @api_command(
        "config/players/troubleshoot", required_scope=Scope.CONFIG_PLAYERS_WRITE, alias=True
    )
    async def troubleshoot_player(self, player_id: str) -> SetupFlowStep:
        """
        Start the troubleshooter at a player, as ``config/troubleshoot`` with a ``player_id``.

        :param player_id: The player to troubleshoot.
        """
        return await self.troubleshoot(player_id=player_id)

    @api_command("config/flows/submit")
    async def submit_setup_flow(
        self, flow_id: str, values: dict[str, ConfigValueType]
    ) -> SetupFlowStep:
        """
        Submit the user's values for the flow's pending FORM step.

        Returns the flow's next step, or the same FORM step (with per-field errors
        set) when validation failed.

        :param flow_id: The id of the running flow.
        :param values: The raw values for the form's config entries.
        """
        flow = self._get_flow(flow_id)
        self._check_flow_permission(flow)
        if (error_step := flow.session.handle_submit(values)) is not None:
            return error_step
        # wait (bounded) for the coroutine to produce the next step
        submitted_step = flow.session.current_step
        await flow.session.wait_for_step_change(NEXT_STEP_TIMEOUT)
        step = flow.session.current_step
        assert step is not None  # an accepted submit implies a published FORM step
        if step is submitted_step:
            # rare: the coroutine is still working on the next step. The submitted
            # form's input future is already consumed, so re-serving the form would
            # invite a doomed resubmit - publish a progress step (so flows/get agrees)
            # and let the coroutine's next publish deliver the real step
            flow.session.progress("working")
            step = flow.session.current_step
            assert step is not None
        return step

    @api_command("config/flows/get")
    async def get_setup_flow(self, flow_id: str) -> SetupFlowStep:
        """
        Return the current step of a running flow (idempotent re-render, never advances).

        :param flow_id: The id of the running flow.
        """
        flow = self._get_flow(flow_id)
        self._check_flow_permission(flow)
        flow.session.last_activity = time.monotonic()
        if (step := flow.session.current_step) is None:
            raise ActionUnavailable("The setup flow has not produced a step yet")
        return step

    @api_command("config/flows/abort")
    async def abort_setup_flow(self, flow_id: str) -> None:
        """
        Abort a running flow (user cancelled).

        :param flow_id: The id of the running flow.
        """
        flow = self._get_flow(flow_id)
        self._check_flow_permission(flow)
        await self._abort_flow(flow, reason="aborted")

    def get_setup_flow_access(self, flow_id: str) -> SetupFlowAccess | None:
        """
        Return who may receive the steps of the given setup flow and interact with it.

        Also resolves recently finished flows (their terminal step can publish
        just after the registry pop). Returns None when the flow is unknown.

        :param flow_id: The id of the flow.
        """
        if flow := self._setup_flows.get(flow_id):
            return flow.access
        if self._finished_flow_access:
            return self._finished_flow_access.get(flow_id)
        return None

    def _pop_flow(self, flow: ActiveSetupFlow) -> None:
        """Remove a flow from the registry, retaining its access record for late events."""
        self._setup_flows.pop(flow.session.flow_id, None)
        if self._finished_flow_access is None:
            self._finished_flow_access = {}
        finished = self._finished_flow_access
        finished[flow.session.flow_id] = flow.access
        while len(finished) > 64:
            finished.pop(next(iter(finished)))

    async def _start_flow(
        self,
        *,
        flow_coro: Callable[[SetupSession], Awaitable[Any]],
        context: SetupFlowContext,
        target_key: str,
        required_scope: Scope | tuple[Scope, ...],
        finish_handler: Callable[
            [SetupSession, dict[str, ConfigValueType]], Awaitable[dict[str, str]]
        ],
        translation_owner: str | None = None,
    ) -> SetupFlowStep:
        """Register and start a new flow, returning its first published step."""
        # imported here: the webserver helpers pull in the full auth stack,
        # which must not be imported with the config controller at startup
        from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
            get_current_user,
        )

        # the flow belongs to the user starting it; no user context means the
        # server itself started it
        user = get_current_user()
        access = SetupFlowAccess(required_scope, user.user_id if user else None)
        # one flow per target: starting anew replaces (aborts) a lingering previous flow.
        # re-scan after every await: the abort yields, so a concurrent start for the same
        # target may have registered a new flow in the meantime
        while existing_flow := next(
            (f for f in self._setup_flows.values() if f.target_key == target_key), None
        ):
            await self._abort_flow(existing_flow, reason="replaced")
        flow_id = uuid4().hex
        server_url, remote_id = self._get_addresses_for_user()
        session = SetupSession(
            self.mass,
            flow_id,
            context,
            finish_handler,
            translation_owner,
            server_url=server_url,
            remote_id=remote_id,
        )
        flow = ActiveSetupFlow(session=session, target_key=target_key, access=access)
        self._setup_flows[flow_id] = flow
        LOGGER.debug("Starting setup flow %s for %s", flow_id, target_key)
        flow.task = self.mass.create_task(self._run_flow(flow, flow_coro))
        self._schedule_flow_sweep()
        if session.current_step is None:
            await session.wait_for_step_change(NEXT_STEP_TIMEOUT)
        if (step := session.current_step) is None:
            await self._abort_flow(flow, reason="internal_error")
            raise SetupFailedError("Setup flow did not produce a first step")
        return step

    def _get_addresses_for_user(self) -> tuple[str | None, str | None]:
        """
        Return the server URL and the Remote ID that work from where the calling user is.

        Each is None when it does not apply, as both are for a flow the server starts itself.
        """
        # imported here for the same reason as in _start_flow
        from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
            get_current_client_id,
        )
        from music_assistant.controllers.webserver.helpers.login_flow import (  # noqa: PLC0415
            AuthTransport,
        )

        if not get_current_client_id():
            return None, None
        webserver = self.mass.webserver
        if not (client := webserver.auth.get_calling_client()):
            return None, None
        transport = client.auth_transport
        remote_id: str | None = None
        if transport is AuthTransport.REMOTE:
            remote_id = webserver.remote_access.remote_id
        # Home Assistant opened on an internet address says nothing about where the user is, so
        # use an address that works anywhere
        elif transport is AuthTransport.INGRESS and is_public_url(f"https://{client.request_host}"):
            transport = AuthTransport.REMOTE
            if webserver.remote_access.is_connected:
                remote_id = webserver.remote_access.remote_id
        server_url = webserver.get_auth_callback_base(transport, request_host=client.request_host)
        return server_url, remote_id

    async def _run_flow(
        self, flow: ActiveSetupFlow, flow_coro: Callable[[SetupSession], Awaitable[Any]]
    ) -> None:
        """Drive the flow coroutine and convert its outcome into a terminal step."""
        session = flow.session
        try:
            await flow_coro(session)
        except AbortFlow as err:
            session.publish_abort(err.reason)
        except StepExpiredError:
            session.publish_abort("timed_out")
        except SetupFlowError as err:
            # the author did not catch a finish failure: end with the failure message
            session.publish_abort(err)
        except asyncio.CancelledError:
            # abort/replace/shutdown: the author's cleanup (finally blocks) has run;
            # the canceller publishes the ABORT step. Never swallow the cancellation.
            raise
        except Exception:
            LOGGER.exception("Unhandled error in setup flow for %s", session.context.domain)
            session.publish_abort("internal_error")
        else:
            if not session.finished:
                LOGGER.error(
                    "Setup flow for %s returned without calling finish()", session.context.domain
                )
                session.publish_abort("internal_error")
        finally:
            LOGGER.debug("Setup flow %s ended", session.flow_id)
            session.close()
            self._pop_flow(flow)

    async def _abort_flow(self, flow: ActiveSetupFlow, reason: str) -> None:
        """
        Abort the given flow with the given reason and clean it up.

        Cancelling raises CancelledError inside the flow coroutine so the author's
        cleanup (try/finally around pairing sessions etc.) runs before the terminal
        ABORT step goes out.
        """
        if flow.task is not None and not flow.task.done():
            flow.task.cancel()
            # wait() shields us from the task's CancelledError without
            # masking a cancellation of the caller itself; the timeout keeps a
            # wedged author cleanup (e.g. a hanging pairing teardown) from
            # stalling the abort and any replacement flow indefinitely
            _, pending = await asyncio.wait([flow.task], timeout=FLOW_ABORT_CLEANUP_TIMEOUT)
            if pending:
                LOGGER.warning(
                    "Setup flow for %s did not clean up within %ss after cancellation",
                    flow.session.context.domain,
                    FLOW_ABORT_CLEANUP_TIMEOUT,
                )
                # the wedged task never reaches _run_flow's finally: close the
                # session here so the unauthenticated callback route is dropped
                flow.session.close()
        self._pop_flow(flow)
        current_step = flow.session.current_step
        if current_step is None or current_step.type not in (
            FlowStepType.FINISH,
            FlowStepType.ABORT,
        ):
            flow.session.publish_abort(reason)

    async def _finish_provider_setup(
        self, session: SetupSession, values: dict[str, ConfigValueType]
    ) -> dict[str, str]:
        """Finish handler for provider setup flows: create, persist and load the instance."""
        try:
            config = await self._create_provider_instance(
                session.context.domain,
                session.finish_options,
                setup_data=self._encrypt_values(values),
            )
        except Exception as err:
            raise _provider_setup_error(err, session, values) from err
        # a flow that chose its own ending keeps it
        if session.finish_step_id == "finish":
            session.finish_step_id = self._provider_finish_step_id(config.instance_id)
        return {"instance_id": config.instance_id}

    async def _finish_provider_reconfigure(
        self, session: SetupSession, values: dict[str, ConfigValueType]
    ) -> dict[str, str]:
        """Finish handler for provider reconfigure flows: merge setup_data and options, reload."""
        instance_id = session.context.instance_id
        assert instance_id is not None  # always set for reconfigure flows
        conf_key = f"{CONF_PROVIDERS}/{instance_id}"
        raw_conf = self.get(conf_key)
        if not raw_conf:
            raise SetupFlowError(f"Provider {instance_id} no longer exists")
        snapshot = dict(raw_conf.get("setup_data") or {})
        values_snapshot = dict(raw_conf.get("values") or {})
        self.set(f"{conf_key}/setup_data", {**snapshot, **self._encrypt_values(values)})
        self.set(f"{conf_key}/values", {**values_snapshot, **session.finish_options})
        try:
            config = await self.get_provider_config(instance_id)
            await self.mass.load_provider_config(config)
        except asyncio.CancelledError:
            self.set(f"{conf_key}/setup_data", snapshot)
            self.set(f"{conf_key}/values", values_snapshot)
            raise
        except Exception as err:
            # reloading with the new values failed: restore the previous setup_data and options
            # and bring the instance back up on them before the flow can retry
            self.set(f"{conf_key}/setup_data", snapshot)
            self.set(f"{conf_key}/values", values_snapshot)
            await self.mass.load_provider(instance_id)
            raise _provider_setup_error(err, session, values) from err
        self.update_provider_last_error(instance_id, None)
        return {"instance_id": instance_id}

    async def _finish_player_setup(
        self, session: SetupSession, values: dict[str, ConfigValueType]
    ) -> dict[str, str]:
        """Finish handler for player setup flows: persist and apply the collected setup data."""
        if session.finish_options:
            msg = "A player setup flow can not store option values"
            raise NotImplementedError(msg)
        # the flow of a player is that of one of its protocols, which the context names
        protocol_id = session.context.player_id
        assert protocol_id is not None  # always set for player flows
        protocol = self.mass.players.get_protocol(protocol_id)
        if protocol is None:
            raise SetupFlowError(f"Player {protocol_id} is not available")
        snapshot = dict(protocol.config.setup_data)
        self.set_protocol_setup_data(protocol_id, {**snapshot, **self._encrypt_values(values)})
        try:
            changed_keys = {f"setup_data/{key}" for key in values}
            await self.mass.players.on_protocol_config_change(protocol_id, changed_keys)
        except asyncio.CancelledError:
            self.set_protocol_setup_data(protocol_id, snapshot)
            raise
        except Exception as err:
            # applying the updated config failed: restore the previous setup_data
            self.set_protocol_setup_data(protocol_id, snapshot)
            raise _setup_flow_error(err) from err
        player_id = protocol.player.player_id if protocol.player else protocol_id
        if protocol.player is not None:
            self.mass.signal_event(
                EventType.PLAYER_CONFIG_UPDATED,
                object_id=player_id,
                data=await self.get_player_config(player_id),
            )
        return {"player_id": player_id}

    async def _finish_troubleshoot(
        self, session: SetupSession, values: dict[str, ConfigValueType]
    ) -> dict[str, str]:
        """
        Finish handler for troubleshoot flows: save the chosen settings, or hand over the result.

        On the saved step of a player the values are keyed like the config of the player, and a
        player synced to a group leader gets them saved on the leader as well, which fetches the
        audio for the group. On the saved step of a provider they are keyed like the config of
        the provider. On the saved step of the stream server they are keyed like its config. Any
        other step saves nothing: its values are the result for the client.
        """
        if session.finish_step_id == PLAYER_SAVED_STEP_ID:
            return await self._save_troubleshoot_player_values(session, values)
        if session.finish_step_id == STREAMS_SAVED_STEP_ID:
            try:
                await self.save_core_config(self.mass.streams.domain, values)
            except Exception as err:
                raise _setup_flow_error(err) from err
            return {"player_id": str(session.context.player_id)}
        if session.finish_step_id == PROVIDER_SAVED_STEP_ID:
            instance_id = session.context.instance_id
            assert instance_id is not None  # set once the flow is at a provider
            try:
                await self.save_provider_config(
                    session.context.domain, values, instance_id=instance_id
                )
            except Exception as err:
                raise _setup_flow_error(err) from err
            return {"instance_id": instance_id}
        return {key: str(value) for key, value in values.items()}

    async def _save_troubleshoot_player_values(
        self, session: SetupSession, values: dict[str, ConfigValueType]
    ) -> dict[str, str]:
        """Save the settings a troubleshoot flow chose for a player, and for its group leader."""
        player_id = session.context.player_id
        assert player_id is not None  # set once the flow is at a player
        player = self.mass.players.get_player(player_id)
        if player is None:
            raise SetupFlowError(f"Player {player_id} is not available")
        values_by_player = {player_id: values}
        if (leader_values := await get_group_leader_values(self.mass, player, values)) is not None:
            leader, values_for_leader = leader_values
            values_by_player[leader.player_id] = values_for_leader
        for target_id, target_values in values_by_player.items():
            try:
                await self.save_player_config(target_id, target_values)
            except Exception as err:
                raise _setup_flow_error(err) from err
        return {"player_id": player_id}

    def _protocol_flow_context(self, protocol: PlayerProtocol) -> SetupFlowContext:
        """Build the setup flow context (with decrypted prefill) for the given protocol."""
        raw_conf = self.get(f"{CONF_PLAYER_PROTOCOLS}/{protocol.protocol_id}") or {}
        return SetupFlowContext(
            kind="setup",
            reason="user",
            domain=protocol.provider.domain,
            instance_id=protocol.provider.instance_id,
            player_id=protocol.protocol_id,
            setup_data=self._decrypt_values(protocol.config.setup_data),
            values=self._decrypt_values(raw_conf.get("values") or {}),
        )

    def _audio_protocols_with_setup_flow(
        self, player: Player, *, needing_only: bool
    ) -> list[PlayerProtocol]:
        """
        Return the player's audio protocols whose setup flow is available.

        Covers the player whose own protocol has no setup of its own (or that has none),
        but whose audio protocols still require pairing/credentials.

        :param player: The player whose audio protocols to inspect.
        :param needing_only: Only return protocols that currently need setup.
        """
        return [
            protocol
            for protocol in player.audio_protocols
            if protocol.has_setup_flow and (protocol.needs_setup or not needing_only)
        ]

    async def _run_protocol_selection_flow(
        self, protocols: list[PlayerProtocol], session: SetupSession
    ) -> None:
        """
        Run the flow that lets the user pick which protocol of a player to set up.

        Once a protocol is picked the session is re-pointed at it, so its flow's steps
        localize and its ``finish()`` persists under the protocol's own config.
        """
        options = [
            ConfigValueOption(
                value=protocol.protocol_id,
                title=f"{protocol.display_name} ({protocol.provider.name})",
            )
            for protocol in protocols
        ]
        values = await session.form(
            [
                ConfigEntry(
                    key="child",
                    type=ConfigEntryType.STRING,
                    required=True,
                    default_value=protocols[0].protocol_id,
                    options=options,
                )
            ],
            step_id="select_child",
        )
        protocol_id = str(values["child"])
        protocol = next(
            (candidate for candidate in protocols if candidate.protocol_id == protocol_id), None
        )
        if protocol is None:
            raise AbortFlow("nothing_to_configure")
        context = self._protocol_flow_context(protocol)
        session.retarget(
            domain=context.domain,
            instance_id=context.instance_id,
            player_id=protocol_id,
            setup_data=context.setup_data,
            values=context.values,
        )
        await protocol.run_setup_flow(session)

    async def _get_setup_flow_module(self, manifest: ProviderManifest) -> Any | None:
        """
        Import (lazily) the provider's setup_flow module, or None when it has none.

        A provider without a setup_flow module needs no setup input at all.
        """
        # ensure the provider's requirements are installed and its package imports
        # cleanly first: the setup_flow submodule may rely on those requirements
        await load_provider_module(manifest)
        module_path = f"music_assistant.providers.{manifest.domain}.setup_flow"
        try:
            return await import_module_in_thread(module_path)
        except ModuleNotFoundError as err:
            if err.name == module_path:
                # the provider ships no setup_flow module: it needs no setup input
                return None
            # an import *inside* setup_flow.py failed: an actual bug, surface it
            raise

    @property
    def _setup_flows(self) -> dict[str, ActiveSetupFlow]:
        """Return the registry of running flows (created lazily)."""
        if self._flows is None:
            self._flows = {}
        return self._flows

    def _get_flow(self, flow_id: str) -> ActiveSetupFlow:
        """Return the running flow for the given id."""
        if flow := self._setup_flows.get(flow_id):
            return flow
        msg = f"Unknown (or finished) setup flow: {flow_id}"
        raise KeyError(msg)

    def _check_flow_permission(self, flow: ActiveSetupFlow) -> None:
        """Verify the calling user may interact with the flow (scope and ownership)."""
        # imported here: the webserver helpers pull in the full auth stack,
        # which must not be imported with the config controller at startup
        from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
            get_current_user,
            has_scope,
        )

        user = get_current_user()
        # no user context means an internal (server-side) caller, which is trusted
        if user is None:
            return
        if not has_scope(user, flow.access.required_scope):
            scopes = flow.access.required_scope
            names = " or ".join(
                scope.value for scope in (scopes if isinstance(scopes, tuple) else (scopes,))
            )
            raise InsufficientPermissions(f"This action requires the {names} scope")
        if not flow.access.allows(user):
            raise InsufficientPermissions(
                "Only the user who started this setup flow may interact with it"
            )

    def _synthesized_step(
        self,
        step_type: FlowStepType,
        translation_owner: str,
        *,
        step_id: str | None = None,
        result: dict[str, str] | None = None,
        reason: str | None = None,
    ) -> SetupFlowStep:
        """
        Return a terminal step for a flow that ended before a session was needed.

        :param step_type: The terminal step type (FINISH or ABORT).
        :param translation_owner: The namespace the step's strings resolve under.
        :param step_id: Slug to serve the step's strings under; defaults to the one
            implied by the step type.
        :param result: Reference to the created/updated object (FINISH).
        :param reason: Slug describing why the flow was aborted (ABORT).
        """
        default_step_id = "finish" if step_type == FlowStepType.FINISH else "abort"
        return SetupFlowStep(
            flow_id=uuid4().hex,
            step_id=step_id or default_step_id,
            type=step_type,
            result=result,
            reason=reason,
            translation_owner=translation_owner,
        )

    def _provider_finish_step_id(self, instance_id: str) -> str:
        """
        Return the i18n slug of the FINISH step for a newly set up provider instance.

        :param instance_id: The provider instance the flow just created.
        """
        # a provider that imports a library gets the variant explaining that the first import
        # runs in the background, so a library that still looks empty right after setup does
        # not read as a failed setup
        provider = self.mass.get_provider(instance_id, return_unavailable=True)
        if provider is not None and any(
            self.mass.music.library_supported(provider, media_type) for media_type in MediaType.ALL
        ):
            return "finish_library_sync"
        return "finish"

    def _reconfigure_reason(self, last_error: Any) -> FlowReason:
        """Derive the reconfigure flow reason from the provider's stored last_error."""
        if not last_error:
            return "user"
        # legacy settings may still hold a plain string last_error
        error_code = last_error.get("error_code") if isinstance(last_error, dict) else None
        if error_code in _AUTH_ERROR_CODES:
            return "auth"
        return "error"

    def _encrypt_values(self, values: dict[str, ConfigValueType]) -> dict[str, Any]:
        """Return a copy of the values with all string values encrypted (at-rest form)."""
        return {
            key: self.encrypt_string(value) if isinstance(value, str) else value
            for key, value in values.items()
        }

    def _decrypt_values(self, values: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of the values with all (encrypted) string values decrypted."""
        return {
            key: self.decrypt_string(value) if isinstance(value, str) else value
            for key, value in values.items()
        }

    def _schedule_flow_sweep(self) -> None:
        """Arm the periodic idle-flow sweeper (idempotent)."""
        if self._flow_sweep_handle is not None:
            return
        self._flow_sweep_handle = self.mass.loop.call_later(
            FLOW_SWEEP_INTERVAL, self._sweep_idle_flows
        )

    def _sweep_idle_flows(self) -> None:
        """Abort flows that have been idle for longer than the TTL."""
        self._flow_sweep_handle = None
        if self.mass.closing:
            return
        now = time.monotonic()
        for flow in list(self._setup_flows.values()):
            current_step = flow.session.current_step
            if (
                current_step is not None
                and current_step.expires_at is not None
                and current_step.expires_at > time.time()
            ):
                # the step advertises a (longer) countdown to the user; the step
                # deadline machinery guarantees the flow terminates on its own
                continue
            if now - flow.session.last_activity >= IDLE_FLOW_TTL:
                self.mass.create_task(self._abort_flow(flow, "timed_out"))
        if self._setup_flows:
            self._schedule_flow_sweep()


def _setup_flow_error(err: Exception) -> SetupFlowError:
    """
    Return the setup error for a failure to apply the values of a flow, keeping its translation.

    :param err: The failure.
    """
    return SetupFlowError(
        str(err) or err.__class__.__name__,
        translation_key=getattr(err, "translation_key", None),
        translation_args=getattr(err, "translation_args", None),
        translation_owner=getattr(err, "translation_owner", None),
    )


def _provider_setup_error(
    err: Exception, session: SetupSession, values: dict[str, ConfigValueType]
) -> SetupFlowError:
    """Return the setup error for a failed load, saying what to check when its server is the cause."""
    flow_error = _setup_flow_error(err)
    if flow_error.translation_owner is not None or (
        flow_error.translation_key != getattr(type(err), "translation_key", None)
    ):
        # the provider has a text of its own for this
        return flow_error
    cause: BaseException | None = err
    while cause is not None and not isinstance(cause, ClientError | TimeoutError):
        cause = cause.__cause__
    if cause is None:
        return flow_error
    translation_key = _server_error_key(cause)
    if translation_key in ("login_failed", "rate_limited"):
        # what the provider made of it says more
        translation_key = flow_error.translation_key or translation_key
    elif translation_key != "server_address_invalid" and not _has_server_address(
        session.context.setup_data | values
    ):
        return flow_error
    if translation_key in (None, flow_error.translation_key):
        return flow_error
    flow_error.translation_key = translation_key
    # most errors hold the requested url in their text, which can carry credentials
    details = cause.__class__.__name__
    if isinstance(cause, ClientConnectorError):
        details = str(cause)
    elif isinstance(cause, ClientResponseError):
        details = f"{details}, HTTP status {cause.status}"
    LOGGER.warning("Setup of %s failed: %s (%s)", session.context.domain, translation_key, details)
    return flow_error


def _server_error_key(err: ClientError | TimeoutError) -> str | None:
    """Return the translation key that says what to check for a failed request, if there is one."""
    match err:
        case InvalidURL() | NonHttpUrlClientError():
            return "server_address_invalid"
        case ClientConnectorCertificateError():
            return None
        case ClientConnectorSSLError():
            return "server_secure_connection_failed"
        case ClientConnectionError() | TimeoutError():
            return "server_not_responding"
        case ClientResponseError(status=401 | 403):
            return "login_failed"
        case ClientResponseError(status=429):
            return "rate_limited"
        case ClientResponseError():
            return "server_unexpected_answer"
    return None


def _has_server_address(setup_data: dict[str, ConfigValueType]) -> bool:
    """Return True if the user entered the address of a server, unlike for an online service."""
    # a field for just a hostname or ip address holds no http://
    return any(
        key in ("host", CONF_IP_ADDRESS)
        or (isinstance(value, str) and value.startswith(("http://", "https://")))
        for key, value in setup_data.items()
    )
