"""Unit tests for the Sonos S1 player provider."""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import CoreState

from music_assistant.constants import CONF_ENTRY_MANUAL_DISCOVERY_IPS
from music_assistant.mass import MusicAssistant
from music_assistant.providers.sonos_s1.constants import DISCOVERY_INTERVAL
from music_assistant.providers.sonos_s1.provider import SonosPlayerProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable


@dataclass
class DiscoveryHarness:
    """A bare MusicAssistant together with the timers armed on its event loop."""

    mass: MusicAssistant
    scheduled: list[asyncio.TimerHandle]

    @property
    def armed_reschedules(self) -> list[asyncio.TimerHandle]:
        """
        Return the discovery reschedules still armed, however they were scheduled.

        The reschedule is the only timer these tests arm for the long haul, so the
        delay tells it apart from the short-lived handles asyncio arms internally.
        """
        now = self.mass.loop.time()
        return [
            handle
            for handle in self.scheduled
            if not handle.cancelled() and handle.when() - now > DISCOVERY_INTERVAL / 2
        ]

    def make_provider(self) -> SonosPlayerProvider:
        """Create a SonosPlayerProvider bound to this MusicAssistant."""
        provider = object.__new__(SonosPlayerProvider)
        provider.mass = self.mass
        provider.logger = MagicMock()
        provider.config = MagicMock()
        provider.config.instance_id = "sonos_s1--abc"
        provider.config.get_value.side_effect = lambda key, *_args, **_kwargs: (
            [] if "ip" in key else False
        )
        provider._discovery_task_id = "sonos_s1_discovery_test"
        provider._unloaded = False
        return provider


@pytest.fixture
async def harness() -> AsyncGenerator[DiscoveryHarness]:
    """Create a bare MusicAssistant exposing the real task/timer machinery."""
    mass = object.__new__(MusicAssistant)
    loop = asyncio.get_running_loop()
    mass.loop = loop
    mass.loop_thread_id = threading.get_ident()
    mass._tracked_timers = {}
    mass._tracked_tasks = {}
    mass._state = CoreState.RUNNING
    mass.streams = MagicMock(get_source_ips=AsyncMock(return_value=[]))
    scheduled: list[asyncio.TimerHandle] = []
    original_call_later = loop.call_later

    # record every handle armed on the loop, so a reschedule that bypasses the
    # tracked timers is still visible to the assertions
    def _recording_call_later(
        delay: float, callback: Callable[..., object], *args: Any, **kwargs: Any
    ) -> asyncio.TimerHandle:
        handle = original_call_later(delay, callback, *args, **kwargs)
        scheduled.append(handle)
        return handle

    loop.call_later = _recording_call_later  # type: ignore[assignment,method-assign]
    harness = DiscoveryHarness(mass, scheduled)
    yield harness
    loop.call_later = original_call_later  # type: ignore[method-assign]
    # only the reschedules are ours to disarm: the rest of the recorded handles
    # belong to asyncio itself
    for handle in harness.armed_reschedules:
        handle.cancel()
    for task in mass._tracked_tasks.values():
        task.cancel()


async def test_repeated_discovery_arms_a_single_reschedule(harness: DiscoveryHarness) -> None:
    """Every load runs discovery twice, which must not leave a second reschedule armed."""
    provider = harness.make_provider()

    with patch("music_assistant.providers.sonos_s1.provider.discover", return_value=set()):
        await provider.discover_players()
        await provider.discover_players()

    assert len(harness.armed_reschedules) == 1


@pytest.mark.parametrize(
    ("source_ips", "interface_addr", "networks_to_scan"),
    [
        (["192.168.20.5"], "192.168.20.5", ["192.168.20.5/24"]),
        # searches every network by itself
        (["192.168.1.10", "192.168.20.5"], None, None),
        ([], None, None),
    ],
)
async def test_speakers_are_searched_on_the_network_of_the_players(
    harness: DiscoveryHarness,
    source_ips: list[str],
    interface_addr: str | None,
    networks_to_scan: list[str] | None,
) -> None:
    """
    The search stays on the network the players are on when there is only one.

    :param harness: The bare MusicAssistant to run the discovery with.
    :param source_ips: The address of this host on each network players can be on.
    :param interface_addr: The address the search is limited to.
    :param networks_to_scan: The networks the optional network scan is limited to.
    """
    harness.mass.streams.get_source_ips.return_value = source_ips  # type: ignore[attr-defined]
    provider = harness.make_provider()

    with patch("music_assistant.providers.sonos_s1.provider.discover", return_value=None) as search:
        await provider.discover_players()

    assert search.call_args.kwargs["interface_addr"] == interface_addr
    assert search.call_args.kwargs["networks_to_scan"] == networks_to_scan


async def test_the_household_is_looked_up_on_the_network_of_the_players(
    harness: DiscoveryHarness,
) -> None:
    """A household of another network must not become the default, nor be remembered as such."""
    cache: dict[str, list[str]] = {}
    harness.mass.cache = MagicMock(
        get=AsyncMock(side_effect=cache.get),
        set=AsyncMock(side_effect=lambda key, value, _expiration: cache.update({key: value})),
    )
    households = {"192.168.20.5": "Sonos_picked", "192.168.1.10": "Sonos_other"}
    provider = harness.make_provider()
    found: dict[str, list[str]] = {}

    for source_ip, household in households.items():
        harness.mass.streams.get_source_ips.return_value = [source_ip]  # type: ignore[attr-defined]
        response = AsyncMock(status=200)
        response.text.return_value = f"<HouseholdControlID>{household}</HouseholdControlID>"
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = response
        harness.mass._http_session = session
        with patch(
            "music_assistant.providers.sonos_s1.provider.scan_network",
            return_value={MagicMock(ip_address="192.0.2.1")},
        ) as scan:
            found[source_ip] = await provider._discover_household_ids()
        assert scan.call_args.kwargs["networks_to_scan"] == [f"{source_ip}/24"]

    assert found == {source_ip: [household] for source_ip, household in households.items()}


def test_another_network_is_searched_at_once() -> None:
    """A reload on a network change saves the wait for the next periodic search."""
    assert SonosPlayerProvider.reload_on_streams_network_change is True


async def test_unusable_manual_ip_is_logged(harness: DiscoveryHarness) -> None:
    """A manual IP address the speaker cannot be created for is logged and skipped."""
    provider = harness.make_provider()
    config = MagicMock()
    config.get_value.side_effect = lambda key, *_args, **_kwargs: (
        ["not-an-ip"] if key == CONF_ENTRY_MANUAL_DISCOVERY_IPS.key else False
    )
    provider.config = config
    logger = MagicMock()
    provider.logger = logger

    with (
        patch("music_assistant.providers.sonos_s1.provider.SoCo", side_effect=ValueError),
        patch("music_assistant.providers.sonos_s1.provider.discover", return_value=set()),
    ):
        await provider.discover_players()

    assert "not-an-ip" in logger.warning.call_args.args


async def test_unload_disarms_the_reschedule(harness: DiscoveryHarness) -> None:
    """An unloaded provider must not keep a discovery reschedule armed."""
    provider = harness.make_provider()

    with patch("music_assistant.providers.sonos_s1.provider.discover", return_value=set()):
        await provider.discover_players()
        await provider.discover_players()
        with patch("music_assistant.providers.sonos_s1.provider.events_asyncio") as events:
            events.event_listener = None
            await provider.unload()

    assert harness.armed_reschedules == []


async def test_unload_aborts_a_reschedule_that_already_fired(harness: DiscoveryHarness) -> None:
    """A rescheduled discovery that already started must be cancelled by the unload."""
    provider = harness.make_provider()
    loop = asyncio.get_running_loop()
    scanning = asyncio.Event()
    unload_reached = threading.Event()

    def _blocking_discover(*_args: object, **_kwargs: object) -> set[object]:
        loop.call_soon_threadsafe(scanning.set)
        # hold the worker thread so the scan is unmistakably in flight during the unload
        assert unload_reached.wait(timeout=5)
        return set()

    with patch("music_assistant.providers.sonos_s1.provider.discover", _blocking_discover):
        harness.mass.call_later(0, provider.discover_players, task_id=provider._discovery_task_id)
        await scanning.wait()
        task = harness.mass._tracked_tasks[provider._discovery_task_id]

        with patch("music_assistant.providers.sonos_s1.provider.events_asyncio") as events:
            events.event_listener = None
            unload_task = asyncio.create_task(provider.unload())
            # the unload waits out the scan already running in its worker thread
            await asyncio.sleep(0)
            assert not unload_task.done()
            unload_reached.set()
            async with asyncio.timeout(5):
                await unload_task

    assert task.cancelled()
    assert harness.armed_reschedules == []


async def test_unload_stops_an_untracked_discovery_from_rescheduling(
    harness: DiscoveryHarness,
) -> None:
    """A discovery the provider does not own must not reschedule itself after the unload."""
    provider = harness.make_provider()
    loop = asyncio.get_running_loop()
    scanning = asyncio.Event()
    unload_reached = threading.Event()

    def _blocking_discover(*_args: object, **_kwargs: object) -> set[object]:
        loop.call_soon_threadsafe(scanning.set)
        assert unload_reached.wait(timeout=5)
        return set()

    with patch("music_assistant.providers.sonos_s1.provider.discover", _blocking_discover):
        # the discovery run after a provider load is awaited directly, so it is not
        # tracked under the provider's task id and the unload cannot cancel it
        post_load = asyncio.create_task(provider.discover_players())
        await scanning.wait()

        with patch("music_assistant.providers.sonos_s1.provider.events_asyncio") as events:
            events.event_listener = None
            unload_task = asyncio.create_task(provider.unload())
            await asyncio.sleep(0)
            unload_reached.set()
            async with asyncio.timeout(5):
                await unload_task
        async with asyncio.timeout(5):
            await post_load

    assert harness.armed_reschedules == []


def _make_provider() -> tuple[SonosPlayerProvider, MagicMock]:
    """Create a provider bound to a mocked server, and return both."""
    mass = MagicMock()
    mass.players.get_protocol.return_value = None
    mass.players.wants_protocol.return_value = True
    provider = object.__new__(SonosPlayerProvider)
    provider.mass = mass
    provider.logger = logging.getLogger("test.sonos_s1.provider")
    return provider, mass


def _make_soco(ip_address: str = "127.0.0.1") -> MagicMock:
    """Create a mocked soco device as discovery hands it over."""
    soco = MagicMock()
    soco.uid = "RINCON_000E58AAAAAA01400"
    soco.ip_address = ip_address
    soco.is_visible = True
    soco.fixed_volume = False
    # a freshly discovered device has not been asked for its details yet
    soco.speaker_info = {}
    return soco


async def test_disabled_speaker_is_not_interrogated() -> None:
    """A speaker the user disabled must not be queried over the network at all."""
    provider, mass = _make_provider()
    mass.players.wants_protocol.return_value = False
    soco = _make_soco()

    with patch("music_assistant.providers.sonos_s1.provider.SonosPlayer") as player_cls:
        await provider._setup_player(soco)

    mass.players.wants_protocol.assert_called_once_with(soco.uid)
    soco.get_speaker_info.assert_not_called()
    player_cls.assert_not_called()


async def test_invisible_speaker_is_not_interrogated() -> None:
    """A bridge or stereo-pair follower is skipped before it is queried any further."""
    provider, _ = _make_provider()
    soco = _make_soco()
    soco.is_visible = False

    with patch("music_assistant.providers.sonos_s1.provider.SonosPlayer") as player_cls:
        await provider._setup_player(soco)

    soco.get_speaker_info.assert_not_called()
    player_cls.assert_not_called()


@pytest.mark.parametrize("fixed_volume", [False, True])
async def test_new_speaker_is_registered(fixed_volume: bool) -> None:
    """A newly discovered speaker is built with the volume mode it was interrogated for."""
    provider, _ = _make_provider()
    soco = _make_soco()
    soco.fixed_volume = fixed_volume

    with patch("music_assistant.providers.sonos_s1.provider.SonosPlayer") as player_cls:
        player_cls.return_value.setup = AsyncMock()
        await provider._setup_player(soco)

    soco.get_speaker_info.assert_called_once()
    player_cls.assert_called_once_with(provider, soco, fixed_volume=fixed_volume)
    player_cls.return_value.setup.assert_awaited_once()


async def test_speaker_found_at_a_new_address_is_handed_the_rediscovered_device() -> None:
    """A known speaker seen at another address adopts the device discovery just built."""
    provider, mass = _make_provider()
    existing = MagicMock()
    existing.soco.ip_address = "127.0.0.1"
    existing.update_ip = AsyncMock()
    mass.players.get_protocol.return_value = existing
    soco = _make_soco("127.0.0.2")

    await provider._setup_player(soco)

    existing.update_ip.assert_awaited_once_with(soco)


async def test_known_speaker_at_the_same_address_is_left_alone() -> None:
    """Rediscovering a speaker at the address it already uses changes nothing."""
    provider, mass = _make_provider()
    existing = MagicMock()
    existing.soco.ip_address = "127.0.0.1"
    existing.update_ip = AsyncMock()
    mass.players.get_protocol.return_value = existing

    with patch("music_assistant.providers.sonos_s1.provider.SonosPlayer") as player_cls:
        await provider._setup_player(_make_soco("127.0.0.1"))

    existing.update_ip.assert_not_awaited()
    # the attached speaker is not set up a second time
    player_cls.assert_not_called()
