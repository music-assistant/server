"""Tests for the AirPlay interactive setup (pairing) flow."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.enums import ConfigEntryType, FlowStepType
from music_assistant_models.errors import PlayerCommandFailed
from pyatv.const import Protocol

from music_assistant.constants import CONF_PASSWORD
from music_assistant.models.setup_flow import AbortFlow, SetupFlowContext, SetupSession
from music_assistant.providers.airplay.constants import (
    AIRPLAY_DISCOVERY_TYPE,
    COMPANION_DISCOVERY_TYPE,
    CONF_AIRPLAY_CREDENTIALS,
    CONF_COMPANION_CREDENTIALS,
    CONF_COMPANION_PAIRING_PIN,
    CONF_MRP_CREDENTIALS,
    CONF_MRP_PAIRING_PIN,
    CONF_PAIR_NOW,
    CONF_PAIRING_PASSWORD,
    CONF_PAIRING_PIN,
    CONF_RAOP_CREDENTIALS,
)
from music_assistant.providers.airplay.control_player import AirPlayControlPlayer
from music_assistant.providers.airplay.player import AirPlayPlayer

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.setup_flow import SetupFlowStep

# _airplay._tcp features bitmask with the AirPlay 2 feature bits set (bit 38/48).
AP2_FEATURES = "0x4A7FDFD5,0x3C177FDE"
# 192 hex chars, as produced by cliairplay --pair-setup
FAKE_AP2_CREDS = "ab" * 96
FAKE_RAOP_CREDS = "clientid:secret"
_PAIRING_TARGET = "music_assistant.providers.airplay.pairing.AirPlayPairing"
_PYATV_PAIR_TARGET = "music_assistant.providers.airplay.control_player.pyatv.pair"


# --------------------------------------------------------------------------------------
# Harness (direct-drive: run run_setup_flow as a task and pump the session by hand)
# --------------------------------------------------------------------------------------


def _make_session(
    finish_handler: Any, *, player_id: str = "test_player"
) -> tuple[SetupSession, MagicMock]:
    """Build a real SetupSession backed by a Mock mass for driving run_setup_flow directly."""
    mass = MagicMock()
    context = SetupFlowContext(kind="setup", reason="user", domain="airplay", player_id=player_id)
    return SetupSession(mass, "flow-test", context, finish_handler), mass


def _published_steps(mass: MagicMock) -> list[SetupFlowStep]:
    """Return the flow steps pushed through mass.signal_event, in order."""
    return [call.kwargs["data"] for call in mass.signal_event.call_args_list]


async def _wait_for(predicate: Callable[[], Any], timeout: float = 5.0) -> Any:
    """Wait until the predicate returns a truthy value (or fail the test)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


async def _pump(
    session: SetupSession,
    task: asyncio.Task[None],
    responder: Callable[[SetupFlowStep], dict[str, Any]],
    *,
    timeout: float = 5.0,
) -> None:
    """Answer each published FORM step via ``responder`` until the flow ends, then await it."""
    handled: SetupFlowStep | None = None
    while True:

        def _ready(after: SetupFlowStep | None = handled) -> bool:
            step = session.current_step
            if task.done() or session.finished:
                return True
            return step is not None and step is not after and step.type == FlowStepType.FORM

        await _wait_for(_ready, timeout)
        if task.done() or session.finished:
            break
        handled = session.current_step
        assert handled is not None
        session.handle_submit(responder(handled))
    await task


def _pyatv_pairing(credentials: str) -> MagicMock:
    """Return a mock pyatv PairingHandler that completes with the given credentials."""
    pairing = MagicMock()
    pairing.begin = AsyncMock()
    pairing.finish = AsyncMock()
    pairing.close = AsyncMock()
    pairing.has_paired = True
    pairing.service.credentials = credentials
    return pairing


def _service_info(
    service_type: str,
    properties: dict[str, str],
    *,
    address: str = "192.168.1.10",
    port: int = 7000,
) -> MagicMock:
    """Create an mDNS service-info mock usable by the control-player pairing helpers."""
    info = MagicMock()
    info.type = service_type
    info.name = f"test.{service_type}"
    info.port = port
    info.decoded_properties = dict(properties)
    info.properties = {key.encode(): value.encode() for key, value in properties.items()}
    info.addresses = [b"\xc0\xa8\x01\x0a"]
    info.parsed_addresses.return_value = [address]
    return info


def _stub_setup_data(provider: MagicMock, protocol_id: str, setup_data: dict[str, Any]) -> None:
    """Route the protocol's setup_data through its config and the mocked mass.config setter."""

    def _set_setup_value(stored_protocol_id: str, key: str, value: Any, **_kwargs: object) -> None:
        assert stored_protocol_id == protocol_id
        setup_data[key] = value

    provider.mass.config.set_protocol_setup_value.side_effect = _set_setup_value
    provider.mass.config.decrypt_string.side_effect = lambda value: value
    provider.mass.config.encrypt_string.side_effect = lambda value: value
    # Raw player config values (device password, password-invalid marker) come from
    # their own store; without this they would read back as (truthy) mocks. The
    # player's config reads from the same store so a stored password is observed.
    raw_values: dict[str, Any] = {}
    provider.mass.config.get_player_value.side_effect = lambda _player_id, key, default=None: (
        raw_values.get(key, default)
    )
    provider.mass.config.get_protocol_value.side_effect = lambda _player_id, key, default=None: (
        raw_values.get(key, default)
    )
    provider.mass.config.set_protocol_value.side_effect = lambda _player_id, key, value: (
        raw_values.__setitem__(key, value)
    )
    config = MagicMock()
    config.get_value.side_effect = lambda key, default=None: raw_values.get(key, default)
    config.setup_data = setup_data
    provider.mass.config.get_base_protocol_config.return_value = config


def _streaming_player(
    *,
    player_id: str = "test_player",
    raop: bool = False,
    setup_data: dict[str, Any] | None = None,
    flags: str = "0x8",
) -> AirPlayPlayer:
    """Create a base AirPlay player; the default flags (0x8) require PIN pairing."""
    provider = MagicMock()
    provider.dacp_id = "0123456789ABCDEF"
    _stub_setup_data(provider, player_id, setup_data or {})
    if raop:
        raop_info = _service_info("_raop._tcp.local.", {"sf": "0x200"}, port=5000)
        airplay_info = None
    else:
        raop_info = None
        airplay_info = _service_info(
            AIRPLAY_DISCOVERY_TYPE, {"features": AP2_FEATURES, "flags": flags}
        )
    return AirPlayPlayer(
        provider=provider,
        protocol_id=player_id,
        display_name="Test Player",
        address="127.0.0.1",
        manufacturer="Apple" if not raop else "Denon",
        model="Apple TV" if not raop else "AVR",
        raop_discovery_info=raop_info,
        airplay_discovery_info=airplay_info,
    )


def _control_player(
    *, player_id: str = "apctl", setup_data: dict[str, Any] | None = None
) -> AirPlayControlPlayer:
    """Create a control-capable Apple TV requiring streaming PIN + Companion/MRP pairing."""
    provider = MagicMock()
    provider.instance_id = "airplay"
    provider.dacp_id = "0123456789ABCDEF"
    provider.logger = logging.getLogger("test.airplay.flow")
    _stub_setup_data(provider, player_id, setup_data or {})
    airplay_info = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        {
            "deviceid": "AA:BB:CC:DD:EE:FF",
            "features": AP2_FEATURES,
            "model": "AppleTV11,1",
            "osvers": "26.0",
            "flags": "0x8",  # require streaming PIN pairing
        },
    )
    companion_info = _service_info(COMPANION_DISCOVERY_TYPE, {"rpFl": "0x367A2"}, port=49152)
    return AirPlayControlPlayer(
        provider=provider,
        protocol_id=player_id,
        raop_discovery_info=None,
        airplay_discovery_info=airplay_info,
        companion_discovery_info=companion_info,
        mrp_discovery_info=None,
        address="192.168.1.10",
        display_name="Test Apple Device",
        manufacturer="Apple",
        model="Apple TV 4K",
        initial_volume=25,
    )


# --------------------------------------------------------------------------------------
# Streaming (base player) pairing
# --------------------------------------------------------------------------------------


async def test_streaming_pin_pairing_persists_airplay_credentials() -> None:
    """The AirPlay 2 PIN happy path finishes with the credentials under the AirPlay key."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _streaming_player()
    pairing = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)

    with patch(_PAIRING_TARGET, return_value=pairing):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PIN: "1234"})

    assert collected == {CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS}
    pairing.start_pairing_session.assert_awaited_once()
    pairing.start_pin_pairing.assert_awaited_once()
    pairing.finish_pairing.assert_awaited_once_with(pin="1234")
    pairing.close.assert_awaited()
    forms = [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert forms[0].step_id == "pair_pin"
    # steps localize under the provider's own namespace
    assert forms[0].translation_owner == "provider.airplay"
    # the PIN renders as a 4-digit code input
    pin_entry = next(entry for entry in forms[0].entries if entry.key == CONF_PAIRING_PIN)
    assert pin_entry.type is ConfigEntryType.PAIRING_CODE
    assert pin_entry.format == "####"


async def test_streaming_pin_pairing_uses_raop_credentials_key() -> None:
    """A legacy RAOP device stores its pairing secret under the RAOP-specific key."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "test_player"}

    session, _mass = _make_session(finish)
    player = _streaming_player(raop=True)
    pairing = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=FAKE_RAOP_CREDS)

    with patch(_PAIRING_TARGET, return_value=pairing):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PIN: "4321"})

    assert collected == {CONF_RAOP_CREDENTIALS: FAKE_RAOP_CREDS}


async def test_streaming_pin_pairing_retries_on_wrong_pin() -> None:
    """A rejected PIN re-renders the form (with an error) and a fresh pairing is started."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _streaming_player()
    rejected = AsyncMock()
    rejected.finish_pairing = AsyncMock(side_effect=PlayerCommandFailed("wrong pin"))
    accepted = AsyncMock()
    accepted.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)
    attempts = [rejected, accepted]
    pins = iter(["0000", "1234"])

    # snapshot each step's errors at publish time: a successful submit later clears
    # them on the (same) step object, so the live object cannot be inspected afterwards
    published: list[tuple[str, dict[str, str]]] = []
    mass.signal_event.side_effect = lambda *_a, **kwargs: published.append(
        (kwargs["data"].step_id, dict(kwargs["data"].errors))
    )

    with patch(_PAIRING_TARGET, side_effect=lambda **_kwargs: attempts.pop(0)):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PIN: next(pins)})

    assert collected == {CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS}
    # each attempt uses (and tears down) its own live pairing session
    rejected.close.assert_awaited()
    accepted.close.assert_awaited()
    pin_form_errors = [errors for step_id, errors in published if step_id == "pair_pin"]
    assert len(pin_form_errors) == 2
    # first attempt shows a clean form, the retry surfaces the failure
    assert pin_form_errors[0] == {}
    assert pin_form_errors[1].get("base")


async def test_streaming_repair_offer_declined_keeps_stored_pairing() -> None:
    """Re-running the flow when already paired offers re-pairing; declining changes nothing."""
    finished_values: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        finished_values.update({"values": values})
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _streaming_player(setup_data={CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS})

    with patch(_PAIRING_TARGET) as pairing_cls:
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIR_NOW: False})

    pairing_cls.assert_not_called()
    assert finished_values["values"] == {}
    forms = [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert [step.step_id for step in forms] == ["streaming_repair_offer"]


async def test_streaming_repair_offer_accepted_replaces_credentials() -> None:
    """Accepting the re-pair offer runs a fresh pairing and stores the new credentials."""
    new_creds = "cd" * 96
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "test_player"}

    session, _mass = _make_session(finish)
    player = _streaming_player(setup_data={CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS})
    pairing = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=new_creds)
    responses: dict[str, dict[str, Any]] = {
        "streaming_repair_offer": {CONF_PAIR_NOW: True},
        "pair_pin": {CONF_PAIRING_PIN: "1234"},
    }

    with patch(_PAIRING_TARGET, return_value=pairing):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda step: responses[step.step_id])

    assert collected == {CONF_AIRPLAY_CREDENTIALS: new_creds}
    pairing.finish_pairing.assert_awaited_once_with(pin="1234")


async def test_stale_credentials_cleared_when_pairing_not_required() -> None:
    """
    A device that (no longer) requires pairing gets its leftover credentials cleared.

    Covers the HomePod trap: credentials stored while a password was set keep forcing
    the pair-verify route after the password is removed again, which the device may
    accept without actually outputting audio. Re-running the flow must reset this.
    """
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    # flags without the PIN/legacy/password bits: no pairing required
    player = _streaming_player(setup_data={CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS}, flags="0x4")

    with patch(_PAIRING_TARGET) as pairing_cls:
        task = asyncio.create_task(player.run_setup_flow(session))
        await _wait_for(lambda: session.finished)
        await task

    pairing_cls.assert_not_called()
    assert collected == {CONF_AIRPLAY_CREDENTIALS: None}
    # nothing to ask: the flow finishes without publishing any form
    assert not [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]


async def test_abort_mid_pairing_closes_session() -> None:
    """Cancelling the flow while awaiting the PIN tears the live pairing session down."""

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, _mass = _make_session(finish)
    player = _streaming_player()
    pairing = AsyncMock()

    with patch(_PAIRING_TARGET, return_value=pairing):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _wait_for(
            lambda: session.current_step is not None and session.current_step.step_id == "pair_pin"
        )
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    pairing.close.assert_awaited()


async def test_pairing_start_failure_aborts_with_reason() -> None:
    """
    A failure starting the pairing session aborts cleanly, not as a raw crash.

    The engine turns an uncaught exception into a generic ``internal_error``; the flow
    instead raises ``AbortFlow("pairing_failed")`` so the user sees an actionable reason,
    and the half-started session is still torn down.
    """

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, _mass = _make_session(finish)
    player = _streaming_player()
    pairing = AsyncMock()
    # a device/binary/system failure surfaces from starting the session, not from finish
    pairing.start_pairing_session = AsyncMock(
        side_effect=RuntimeError("Unable to locate cliairplay binary")
    )

    with patch(_PAIRING_TARGET, return_value=pairing), pytest.raises(AbortFlow) as exc:
        await player.run_setup_flow(session)

    assert exc.value.reason == "pairing_failed"
    # the half-started session is still torn down
    pairing.close.assert_awaited()


# --------------------------------------------------------------------------------------
# Control player: streaming + optional Companion/MRP
# --------------------------------------------------------------------------------------


async def test_single_offer_pairs_companion_and_mrp_after_streaming() -> None:
    """A controlled device pairs the streaming PIN, then Companion and MRP behind one offer."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "apctl"}

    session, mass = _make_session(finish, player_id="apctl")
    player = _control_player()
    streaming = AsyncMock()
    streaming.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)
    companion = _pyatv_pairing("companion-creds")
    mrp = _pyatv_pairing("mrp-creds")
    responses: dict[str, dict[str, Any]] = {
        "pair_pin": {CONF_PAIRING_PIN: "1234"},
        "control_offer": {CONF_PAIR_NOW: True},
        "pair_companion": {CONF_COMPANION_PAIRING_PIN: "5678"},
        "pair_mrp": {CONF_MRP_PAIRING_PIN: "9012"},
    }

    with (
        patch(_PAIRING_TARGET, return_value=streaming),
        patch(_PYATV_PAIR_TARGET, side_effect=[companion, mrp]) as pyatv_pair,
    ):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda step: responses[step.step_id])

    assert collected[CONF_AIRPLAY_CREDENTIALS] == FAKE_AP2_CREDS
    assert collected[CONF_COMPANION_CREDENTIALS] == "companion-creds"
    assert collected[CONF_MRP_CREDENTIALS] == "mrp-creds"
    companion.pin.assert_called_once_with(5678)
    mrp.pin.assert_called_once_with(9012)
    assert [call.args[1] for call in pyatv_pair.call_args_list] == [
        Protocol.Companion,
        Protocol.AirPlay,
    ]
    step_ids = [step.step_id for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert step_ids == ["pair_pin", "control_offer", "pair_companion", "pair_mrp"]
    # every PIN renders as a 4-digit code input
    pin_entries = [
        entry
        for step in _published_steps(mass)
        if step.type == FlowStepType.FORM
        for entry in step.entries
        if entry.key in (CONF_PAIRING_PIN, CONF_COMPANION_PAIRING_PIN, CONF_MRP_PAIRING_PIN)
    ]
    assert len(pin_entries) == 3
    assert all(entry.type is ConfigEntryType.PAIRING_CODE for entry in pin_entries)
    assert all(entry.format == "####" for entry in pin_entries)


async def test_control_offer_skipped_without_control_pairing() -> None:
    """A controlled device without Companion or MRP pairing gets no remote control offer."""

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "apctl"}

    session, mass = _make_session(finish, player_id="apctl")
    player = _control_player()
    streaming = AsyncMock()
    streaming.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)

    with (
        patch(_PAIRING_TARGET, return_value=streaming),
        patch.object(
            AirPlayControlPlayer, "companion_pairing_supported", new_callable=PropertyMock
        ) as companion_supported,
        patch.object(
            AirPlayControlPlayer, "mrp_pairing_supported", new_callable=PropertyMock
        ) as mrp_supported,
    ):
        companion_supported.return_value = False
        mrp_supported.return_value = False
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PIN: "1234"})

    step_ids = [step.step_id for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert step_ids == ["pair_pin"]


async def test_all_pairings_reoffered_and_skippable_when_already_paired() -> None:
    """
    A fully paired device re-offers every pairing on a re-run; declining all is a no-op.

    Previously stored credentials silently skipped their steps, leaving no way to
    redo a stale pairing from the player settings.
    """
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "apctl"}

    session, mass = _make_session(finish, player_id="apctl")
    player = _control_player(
        setup_data={
            CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS,
            CONF_COMPANION_CREDENTIALS: "companion-creds",
        }
    )
    responses: dict[str, dict[str, Any]] = {
        "streaming_repair_offer": {CONF_PAIR_NOW: False},
        "control_offer": {CONF_PAIR_NOW: False},
    }

    with (
        patch(_PAIRING_TARGET) as pairing_cls,
        patch(_PYATV_PAIR_TARGET) as pyatv_pair,
    ):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda step: responses[step.step_id])

    assert collected == {}
    pairing_cls.assert_not_called()
    pyatv_pair.assert_not_called()
    step_ids = [step.step_id for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert step_ids == ["streaming_repair_offer", "control_offer"]


async def test_a_homeview_is_offered_its_streaming_pairing_only() -> None:
    """A HomeView pairs its streaming PIN only: its MRP tunnel reuses that pairing."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "aphv"}

    session, mass = _make_session(finish, player_id="aphv")
    provider = MagicMock()
    provider.dacp_id = "0123456789ABCDEF"
    provider.logger = logging.getLogger("test.airplay.flow")
    _stub_setup_data(provider, "aphv", {})
    player = AirPlayControlPlayer(
        provider=provider,
        protocol_id="aphv",
        raop_discovery_info=None,
        airplay_discovery_info=_service_info(
            AIRPLAY_DISCOVERY_TYPE,
            {
                "deviceid": "AA:BB:CC:DD:EE:01",
                "features": "0x4A7FDE55,0x3C177BDE",
                "model": "HomeAccessory17,1",
                "pi": "2e388006-13ba-4041-9a67-25dd4a43d536",
                "flags": "0x8",  # require streaming PIN pairing
            },
        ),
        companion_discovery_info=None,
        mrp_discovery_info=None,
        address="192.168.1.11",
        display_name="Test HomeView",
        manufacturer="Apple",
        model="HomeView",
        initial_volume=25,
    )
    streaming = AsyncMock()
    streaming.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)

    with (
        patch(_PAIRING_TARGET, return_value=streaming),
        patch(_PYATV_PAIR_TARGET) as pyatv_pair,
    ):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PIN: "1234"})

    assert collected[CONF_AIRPLAY_CREDENTIALS] == FAKE_AP2_CREDS
    pyatv_pair.assert_not_called()
    step_ids = [step.step_id for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert step_ids == ["pair_pin"]


async def test_cancelled_pairing_closes_the_session_it_starts() -> None:
    """A cancelled pairing start still closes the session it ends up with."""
    player = _control_player()
    pairing = _pyatv_pairing("companion-creds")
    started = asyncio.Event()
    paired = asyncio.Event()

    async def _pair(*_args: Any, **_kwargs: Any) -> MagicMock:
        started.set()
        await paired.wait()
        return pairing

    player.mass.create_task = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda coro, *_args, **_kwargs: asyncio.get_running_loop().create_task(coro)
    )

    with patch(_PYATV_PAIR_TARGET, side_effect=_pair):
        task = asyncio.create_task(
            player._begin_pyatv_pairing(player.companion_discovery_info, Protocol.Companion)
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        paired.set()
        await asyncio.sleep(0.01)

    pairing.begin.assert_not_awaited()
    pairing.close.assert_awaited_once()


def _password_player(
    *, player_id: str = "test_player", setup_data: dict[str, Any] | None = None
) -> AirPlayPlayer:
    """Create an AirPlay 2 player that announces password protection (flags bit 0x80)."""
    provider = MagicMock()
    provider.dacp_id = "0123456789ABCDEF"
    _stub_setup_data(provider, player_id, setup_data or {})
    return AirPlayPlayer(
        provider=provider,
        protocol_id=player_id,
        display_name="Test HomePod",
        address="127.0.0.1",
        manufacturer="Apple",
        model="HomePod mini",
        raop_discovery_info=None,
        airplay_discovery_info=_service_info(
            AIRPLAY_DISCOVERY_TYPE, {"features": AP2_FEATURES, "flags": "0x80"}
        ),
    )


def _raop_password_player(*, player_id: str = "test_player") -> AirPlayPlayer:
    """Create a legacy RAOP receiver that publishes the classic ``pw=true`` boolean."""
    provider = MagicMock()
    provider.dacp_id = "0123456789ABCDEF"
    _stub_setup_data(provider, player_id, {})
    return AirPlayPlayer(
        provider=provider,
        protocol_id=player_id,
        display_name="Test Speaker",
        address="127.0.0.1",
        manufacturer="Denon",
        model="AVR",
        raop_discovery_info=_service_info("_raop._tcp.local.", {"pw": "true"}, port=5000),
        airplay_discovery_info=None,
    )


async def test_streaming_password_pairing_persists_the_device_password() -> None:
    """The entered password is stored as player config, not discarded with the form."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "test_player"}

    session, _mass = _make_session(finish)
    player = _password_player()
    pairing = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)

    with patch(_PAIRING_TARGET, return_value=pairing):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PASSWORD: "hunter2"})

    # the pairing credentials still go to setup_data...
    assert collected == {CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS}
    # ...and the password itself is persisted so every stream can present it
    player.mass.config.set_protocol_value.assert_called_once_with(  # type: ignore[attr-defined]
        "test_player", CONF_PASSWORD, "hunter2"
    )


async def test_streaming_password_pairing_uses_a_password_form() -> None:
    """A password-protected device is asked for a password instead of a PIN."""

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _password_player()
    pairing = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)

    with patch(_PAIRING_TARGET, return_value=pairing):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PASSWORD: "hunter2"})

    forms = [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert [step.step_id for step in forms] == ["pair_password"]
    # the device shows no PIN in this flow, so no PIN pairing is started
    pairing.start_pin_pairing.assert_not_awaited()


async def test_password_wins_over_pin_when_a_device_announces_both() -> None:
    """A Mac that requires a password also announces PIN pairing; it still gets the password form."""

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _password_player()
    # PIN_REQUIRED (0x8) on top of the password bit (0x80)
    player.airplay_discovery_info = _service_info(
        AIRPLAY_DISCOVERY_TYPE, {"features": AP2_FEATURES, "flags": "0x88"}
    )
    pairing = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)

    with patch(_PAIRING_TARGET, return_value=pairing):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PASSWORD: "not-a-pin"})

    forms = [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert [step.step_id for step in forms] == ["pair_password"]
    pairing.finish_pairing.assert_awaited_once_with(pin="not-a-pin")


async def test_password_of_set_speakers_does_not_replace_pin_pairing() -> None:
    """An Apple TV without a password of its own still pairs by PIN when its speakers have one."""

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _password_player()
    player.airplay_discovery_info = _service_info(
        AIRPLAY_DISCOVERY_TYPE, {"features": AP2_FEATURES, "flags": "0x8"}
    )
    pairing = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=FAKE_AP2_CREDS)

    with (
        patch.object(
            AirPlayPlayer,
            "speakers",
            new_callable=PropertyMock,
            return_value=[MagicMock(password_required=True)],
        ),
        patch(_PAIRING_TARGET, return_value=pairing),
    ):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PIN: "1234"})

    forms = [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert forms[0].step_id == "pair_pin"
    pairing.start_pin_pairing.assert_awaited_once()


async def test_raop_password_device_is_asked_for_its_password_without_pairing() -> None:
    """A legacy RAOP receiver has no pairing to do, but still needs its password."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _raop_password_player()
    assert player.needs_setup is True
    assert player.setup_reason == "password_required"

    with patch(_PAIRING_TARGET) as pairing_cls:
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda _step: {CONF_PAIRING_PASSWORD: "hunter2"})

    forms = [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert [step.step_id for step in forms] == ["pair_password"]
    # no pairing session is ever built for a device that has nothing to pair
    pairing_cls.assert_not_called()
    assert collected == {}
    player.mass.config.set_protocol_value.assert_any_call(  # type: ignore[attr-defined]
        "test_player", CONF_PASSWORD, "hunter2"
    )
    assert player.needs_setup is False


async def test_paired_device_with_a_rejected_password_is_asked_for_it_again() -> None:
    """
    Stored credentials must not skip the password step.

    This is the device that gained password protection after it was set up: it is
    already paired, so there is nothing to pair, yet it cannot stream until the
    (new) password is entered.
    """

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _password_player(setup_data={CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS})
    player.set_password_invalid(True)
    assert player.needs_setup is True

    responses: dict[str, dict[str, Any]] = {
        "streaming_repair_offer": {CONF_PAIR_NOW: False},
        "pair_password": {CONF_PAIRING_PASSWORD: "hunter2"},
    }
    with patch(_PAIRING_TARGET) as pairing_cls:
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda step: responses[step.step_id])

    forms = [step.step_id for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    # skipping the optional re-pair still leads to the password step
    assert forms == ["streaming_repair_offer", "pair_password"]
    pairing_cls.assert_not_called()
    # storing a fresh password clears the reject marker, so the player is ready again
    assert player.password_invalid is False
    assert player.needs_setup is False


async def test_ready_player_is_not_asked_for_a_password() -> None:
    """A paired device with a working password only gets the optional re-pair offer."""

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    player = _password_player(setup_data={CONF_AIRPLAY_CREDENTIALS: FAKE_AP2_CREDS})
    player._store_device_password("hunter2")

    responses: dict[str, dict[str, Any]] = {
        "streaming_repair_offer": {CONF_PAIR_NOW: False},
    }
    with patch(_PAIRING_TARGET) as pairing_cls:
        task = asyncio.create_task(player.run_setup_flow(session))
        await _pump(session, task, lambda step: responses[step.step_id])

    forms = [step.step_id for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    # no password form for a ready player - only the skippable re-pair offer
    assert forms == ["streaming_repair_offer"]
    pairing_cls.assert_not_called()


async def test_stored_password_of_an_unprotected_device_is_removed() -> None:
    """Running the setup drops a password stored for a device that announces none."""

    async def finish(_session: SetupSession, _values: dict[str, Any]) -> dict[str, str]:
        return {"player_id": "test_player"}

    session, mass = _make_session(finish)
    # flags without the PIN/legacy/password bits: no pairing or password required
    player = _streaming_player(flags="0x4")
    player._store_device_password("hunter2")

    with patch(_PAIRING_TARGET):
        task = asyncio.create_task(player.run_setup_flow(session))
        await _wait_for(lambda: session.finished)
        await task

    assert not [step for step in _published_steps(mass) if step.type == FlowStepType.FORM]
    assert player.device_password is None
