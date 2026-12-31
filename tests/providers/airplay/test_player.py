"""Unit tests for AirPlay player."""

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from zeroconf.asyncio import AsyncServiceInfo

from music_assistant.constants import (
    ATTR_VOLUME_TARGET,
    CONF_PASSWORD,
    CONF_PLAYBACK_QUALITY,
    CONF_SYNC_ADJUST,
    PlaybackQuality,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.models.media_capabilities import AudioSourceRefusedError
from music_assistant.models.player import Player
from music_assistant.models.player_protocol import AnnouncementFeature
from music_assistant.models.troubleshoot import PROBLEM_OUT_OF_SYNC, TroubleshootProblem
from music_assistant.providers.airplay.constants import (
    AIRPLAY_PCM_FORMAT,
    CONF_AIRPLAY_CREDENTIALS,
    CONF_BUFFER_DEPTH,
    CONF_ENABLE_HIRES,
    CONF_ENCRYPTION,
    CONF_IGNORE_VOLUME,
    CONF_PASSWORD_INVALID,
    CONF_RAOP_CREDENTIALS,
    CONF_STORED_VOLUME,
    CONF_STREAMING_MODE,
    RAOP_DISCOVERY_TYPE,
    STREAMING_MODE_AP2_COMPAT,
    STREAMING_MODE_AP2_NTP,
    STREAMING_MODE_AP2_PTP,
    STREAMING_MODE_AUTO,
    STREAMING_MODE_RAOP,
    StreamingProtocol,
)
from music_assistant.providers.airplay.player import AirPlayPlayer
from music_assistant.providers.airplay.provider import AirPlayProvider
from music_assistant.providers.airplay.stream import AirPlayStream
from music_assistant.providers.airplay.stream_session import AirPlayStreamSession
from tests.common import use_player_registry

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

# _airplay._tcp features bitmask with the AirPlay 2 feature bits set (bit 38/48).
AP2_FEATURES = "0x4A7FDFD5,0x3C177FDE"
# audioFormat bits as advertised in a receiver's /info format tables.
ALAC_44100_16 = 1 << 18
ALAC_44100_24 = 1 << 19
ALAC_48000_24 = 1 << 21


def _stub_raw_config(provider: MagicMock, stored: dict[str, object] | None = None) -> None:
    """Serve raw player config values from a dict instead of an (always truthy) mock."""
    values = stored if stored is not None else {}
    provider.mass.config.get_player_value.side_effect = lambda _player_id, key, default=None: (
        values.get(key, default)
    )
    provider.mass.config.get_protocol_value.side_effect = lambda _player_id, key, default=None: (
        values.get(key, default)
    )
    provider.mass.config.set_protocol_value.side_effect = lambda _player_id, key, value: (
        values.__setitem__(key, value)
    )


def _stub_volume_scaling(provider: MagicMock, min_volume: int = 0, max_volume: int = 100) -> None:
    """Apply the controller's real min/max volume scaling instead of a mock."""
    identity = (min_volume, max_volume) == (0, 100)
    provider.mass.players.scale_volume_to_device.side_effect = lambda _player_id, logical: (
        logical if identity else min_volume + (logical * (max_volume - min_volume)) // 100
    )
    provider.mass.players.scale_volume_from_device.side_effect = lambda _player_id, device: (
        device if identity else ((device - min_volume) * 100) // (max_volume - min_volume)
    )


@pytest.fixture
def airplay_player() -> AirPlayPlayer:
    """Create a basic AirPlayPlayer with mock defaults."""
    provider = MagicMock()
    _stub_raw_config(provider)
    _stub_volume_scaling(provider)
    return AirPlayPlayer(
        provider=provider,
        protocol_id="test_player",
        display_name="Test Player",
        address="127.0.0.1",
        manufacturer="Test Manufacturer",
        model="Test Model",
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )


async def test_detached_protocol_leaves_the_stream_session_it_plays_in(
    airplay_player: AirPlayPlayer,
) -> None:
    """A protocol that is detached, also to move to another player, leaves its running stream."""
    session = MagicMock(remove_client=AsyncMock())
    airplay_player.stream = MagicMock(running=True, session=session)

    await airplay_player.on_detach()

    session.remove_client.assert_awaited_once_with(airplay_player, reason="player unloaded")
    assert airplay_player.stream is None


def test_session_is_that_of_the_running_stream(airplay_player: AirPlayPlayer) -> None:
    """The player plays in the session of its running stream, and in none once that stopped."""
    session = MagicMock()
    airplay_player.stream = MagicMock(running=True, session=session)
    running = airplay_player.session
    airplay_player.stream.running = False
    stopped = airplay_player.session
    airplay_player.stream = None
    without_stream = airplay_player.session

    assert (running, stopped, without_stream) == (session, None, None)


async def test_stop_reaches_the_session_its_stopped_stream_was_part_of(
    airplay_player: AirPlayPlayer,
) -> None:
    """A stop ends the session the player led, also once its own stream stopped running."""
    session = MagicMock(stop=AsyncMock())
    airplay_player.stream = MagicMock(running=False, session=session)

    with patch.object(AirPlayPlayer, "update_state"):
        await airplay_player.stop()

    session.stop.assert_awaited_once()


def test_stream_settings_come_from_the_player_config(airplay_player: AirPlayPlayer) -> None:
    """The sync offset, password and output plan a stream uses are those of the player itself."""
    _configure_player(airplay_player, {CONF_SYNC_ADJUST: 120, CONF_PASSWORD: "s3cret"})

    assert airplay_player.sync_offset_ms == -120
    assert airplay_player.device_password == "s3cret"
    assert airplay_player.output_plan_protocol_id == "test_player"

    _configure_player(airplay_player, {})
    assert airplay_player.sync_offset_ms == 0
    assert airplay_player.device_password is None


async def test_cold_restart_keeps_a_stream_published_while_it_was_stopping(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A cold restart leaves the current publication in place for the new session.

    Tearing a group session down awaits every member, which is long enough for a
    Sendspin bridge to take the speaker and publish its own stream. The cold path
    never drops that reference: the new session's start displaces whatever is
    published under the spawn lock, so nothing is left with a live process on the
    speaker and nothing to displace.
    """
    old_session = MagicMock()
    old_stream = MagicMock(running=True, superseded=False)
    old_stream.session = old_session
    old_session.can_replace = MagicMock(return_value=False)
    bridge_stream = MagicMock(running=True, superseded=False, session=None)

    async def _stop_session() -> None:
        # the bridge takes the speaker while the group teardown is still running
        airplay_player.stream = bridge_stream

    old_session.stop = AsyncMock(side_effect=_stop_session)
    airplay_player.stream = old_stream

    with (
        patch.object(airplay_player, "_get_sync_clients", return_value=[airplay_player]),
        patch.object(airplay_player, "_get_session_pcm_format", new_callable=AsyncMock),
        patch.object(airplay_player.mass.streams, "get_stream", MagicMock()),
        patch(
            "music_assistant.providers.airplay.player.AirPlayStreamSession",
            return_value=MagicMock(start=AsyncMock()),
        ),
    ):
        await airplay_player.play_media(MagicMock())

    assert airplay_player.stream is bridge_stream


async def test_play_media_clears_transitioning_when_warm_replace_raises(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A failed warm replacement must not leave the player deaf to prevent-playback.

    _transitioning gates the DACP prevent-playback handler; if a raising replace()
    left it stuck, the player would ignore every stop from the speaker's own remote
    until the next successful play_media.
    """
    session = MagicMock()
    session.can_replace = MagicMock(return_value=True)
    session.replace = AsyncMock(side_effect=RuntimeError("device unreachable"))
    airplay_player.stream = MagicMock(running=True, session=session)

    with (
        patch.object(airplay_player, "_get_sync_clients", return_value=[airplay_player]),
        patch.object(airplay_player, "_get_session_pcm_format", new_callable=AsyncMock),
        patch.object(airplay_player.mass.streams, "get_stream", MagicMock()),
        pytest.raises(RuntimeError),
    ):
        await airplay_player.play_media(MagicMock())

    assert airplay_player._transitioning is False


async def test_play_media_clears_transitioning_when_cold_start_raises(
    airplay_player: AirPlayPlayer,
) -> None:
    """A failed cold restart must also clear the transition flag."""
    old_session = MagicMock()
    old_session.can_replace = MagicMock(return_value=False)
    old_session.stop = AsyncMock()
    airplay_player.stream = MagicMock(running=True, session=old_session)

    with (
        patch.object(airplay_player, "_get_sync_clients", return_value=[airplay_player]),
        patch.object(airplay_player, "_get_session_pcm_format", new_callable=AsyncMock),
        patch.object(airplay_player.mass.streams, "get_stream", MagicMock()),
        patch(
            "music_assistant.providers.airplay.player.AirPlayStreamSession",
            return_value=MagicMock(start=AsyncMock(side_effect=RuntimeError("start failed"))),
        ),
        pytest.raises(RuntimeError),
    ):
        await airplay_player.play_media(MagicMock())

    assert airplay_player._transitioning is False


@pytest.mark.parametrize("warm", [False, True], ids=["cold_start", "warm_replace"])
async def test_play_media_ends_quietly_when_the_source_refuses_the_player(
    airplay_player: AirPlayPlayer, warm: bool
) -> None:
    """
    A source refusing the player ends play_media without an error.

    The streams controller logs the refusal and takes the source off the player, so an error
    here would only add a warning for the command.
    """
    refusal = AudioSourceRefusedError("No AirPlay client is streaming to this receiver")
    session = MagicMock()
    session.can_replace = MagicMock(return_value=warm)
    session.replace = AsyncMock(side_effect=refusal)
    session.stop = AsyncMock()
    airplay_player.stream = MagicMock(running=True, session=session)

    with (
        patch.object(airplay_player, "_get_sync_clients", return_value=[airplay_player]),
        patch.object(airplay_player, "_get_session_pcm_format", new_callable=AsyncMock),
        patch.object(airplay_player.mass.streams, "get_stream", MagicMock()),
        patch(
            "music_assistant.providers.airplay.player.AirPlayStreamSession",
            return_value=MagicMock(start=AsyncMock(side_effect=refusal)),
        ) as new_session,
    ):
        await airplay_player.play_media(MagicMock())

    # a refused warm replacement is not retried cold, which would be refused as well
    assert new_session.called is not warm
    assert airplay_player._transitioning is False


def test_has_live_audio_ignores_a_stream_being_torn_down(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A clip cannot be mixed into a stream whose process is on its way out.

    The stream stays published until its teardown has the process off the
    receiver, so a clip armed against it would die with it instead of playing.
    """
    airplay_player._attr_playback_state = PlaybackState.PLAYING
    stream = MagicMock()
    stream.running = True
    stream.connected = True
    stream.superseded = False
    airplay_player.stream = stream
    assert airplay_player.has_live_audio is True

    stream.superseded = True

    assert airplay_player.has_live_audio is False


@pytest.mark.parametrize(
    ("manufacturer", "model", "expected"),
    [
        ("Apple", "MacBookPro18,3", False),
        ("Apple Inc.", "MacBook Air (MacBookAir10,1)", False),
        ("Apple", "iMac (iMac21,1)", False),
        ("Apple", "Mac mini (Mac16,11)", False),
        ("Apple", "Mac Pro (MacPro7,1)", False),
        ("Apple", "Mac Studio (Mac14,13)", False),
        ("Apple", "HomePod Mini", True),
        ("Apple", "Apple TV 4K", True),
        ("Acme", "Mac-compatible receiver", True),
    ],
)
def test_macos_devices_are_disabled_by_default(
    manufacturer: str, model: str, expected: bool
) -> None:
    """Macs are disabled by default without affecting other AirPlay receivers."""
    provider = MagicMock()
    player = AirPlayPlayer(
        provider=provider,
        protocol_id="test_player",
        display_name="Test Player",
        address="127.0.0.1",
        manufacturer=manufacturer,
        model=model,
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )

    assert player.enabled_by_default is expected


@pytest.mark.parametrize(
    ("aiplay_properties", "raop_properties", "expected"),
    [
        ({b"flags": b"0x200"}, None, True),
        ({b"sf": b"0x201"}, None, True),
        ({b"flags": b"0x4"}, None, False),
        ({b"sf": b"0x8"}, None, True),
        ({b"flags": b"0x9"}, None, True),
        (None, {b"flags": "0x200"}, True),
        (None, {b"sf": b"0x201"}, True),
        (None, {b"flags": b"0x4"}, False),
        (None, {b"sf": b"0x8"}, True),
        (None, {b"flags": b"0x9"}, True),
        # Combined flags across discovery records should be OR-ed.
        ({b"sf": b"0x8"}, {b"sf": b"0x200"}, True),
        ({b"sf": b"0x200"}, {b"sf": b"0x8"}, True),
        ({b"flags": b"0x4"}, {b"flags": b"0x0"}, False),
        ({}, {}, False),
    ],
)
def test_requires_pin_pairing(
    airplay_player: AirPlayPlayer,
    aiplay_properties: dict[bytes, bytes] | None,
    raop_properties: dict[bytes, bytes] | None,
    expected: bool,
) -> None:
    """Test the _requires_pairing method of AirPlayPlayer."""
    if aiplay_properties is not None:
        aiplay_discovery_info = MagicMock()
        aiplay_discovery_info.properties = aiplay_properties
        airplay_player.airplay_discovery_info = aiplay_discovery_info
    if raop_properties is not None:
        raop_discovery_info = MagicMock()
        raop_discovery_info.properties = raop_properties
        airplay_player.raop_discovery_info = raop_discovery_info
    assert airplay_player._requires_pin_pairing() == expected


@pytest.mark.parametrize(
    ("aiplay_properties", "raop_properties", "expected"),
    [
        ({b"flags": b"0x80"}, None, True),
        ({b"sf": b"0x81"}, None, True),
        ({b"flags": b"0x4"}, None, False),
        ({b"sf": b"0x80"}, None, True),
        ({b"flags": b"0x90"}, None, True),
        ({b"flags": b"0x1000"}, None, False),
        (None, {b"flags": "0x80"}, True),
        (None, {b"sf": b"0x81"}, True),
        (None, {b"flags": b"0x4"}, False),
        (None, {b"sf": b"0x80"}, True),
        (None, {b"flags": b"0x90"}, True),
        ({}, {}, False),
    ],
)
def test_password_required(
    airplay_player: AirPlayPlayer,
    aiplay_properties: dict[bytes, bytes] | None,
    raop_properties: dict[bytes, bytes] | None,
    expected: bool,
) -> None:
    """Test the flags-based password announcements."""
    if aiplay_properties is not None:
        aiplay_discovery_info = MagicMock()
        aiplay_discovery_info.properties = aiplay_properties
        aiplay_discovery_info.decoded_properties = {}
        airplay_player.airplay_discovery_info = aiplay_discovery_info
    if raop_properties is not None:
        raop_discovery_info = MagicMock()
        raop_discovery_info.properties = raop_properties
        raop_discovery_info.decoded_properties = {}
        airplay_player.raop_discovery_info = raop_discovery_info
    assert airplay_player.password_required == expected


def test_build_streaming_pairing_uses_discovered_ipv4_address() -> None:
    """HAP pairing falls back to a discovered IPv4 address when playback uses IPv6."""
    provider = MagicMock()
    provider.dacp_id = "test_dacp"
    airplay_info = MagicMock()
    airplay_info.properties = {b"flags": b"0x80"}
    airplay_info.port = 7000
    player = AirPlayPlayer(
        provider=provider,
        protocol_id="test_player",
        display_name="Test Player",
        address="2001:db8::10",
        manufacturer="Apple",
        model="AppleTV",
        raop_discovery_info=None,
        airplay_discovery_info=airplay_info,
    )
    pairing_instance = MagicMock()

    with (
        patch(
            "music_assistant.providers.airplay.player.get_primary_ip_address_from_zeroconf",
            return_value="192.168.1.50",
        ),
        patch(
            "music_assistant.providers.airplay.pairing.AirPlayPairing",
            return_value=pairing_instance,
        ) as pairing_cls,
    ):
        result = player._build_streaming_pairing(StreamingProtocol.AIRPLAY2)

    assert result is pairing_instance
    assert pairing_cls.call_args.kwargs["address"] == "192.168.1.50"


def test_build_streaming_pairing_fails_without_ipv4_address() -> None:
    """HAP pairing reports an actionable error when discovery has no IPv4 address."""
    provider = MagicMock()
    provider.dacp_id = "test_dacp"
    airplay_info = MagicMock()
    airplay_info.properties = {b"flags": b"0x80"}
    airplay_info.port = 7000
    player = AirPlayPlayer(
        provider=provider,
        protocol_id="test_player",
        display_name="Test Player",
        address="2001:db8::10",
        manufacturer="Apple",
        model="AppleTV",
        raop_discovery_info=None,
        airplay_discovery_info=airplay_info,
    )

    with (
        patch(
            "music_assistant.providers.airplay.player.get_primary_ip_address_from_zeroconf",
            return_value="2001:db8::20",
        ),
        pytest.raises(PlayerCommandFailed, match="requires an IPv4"),
    ):
        player._build_streaming_pairing(StreamingProtocol.AIRPLAY2)


def test_a_device_without_an_airplay_record_takes_a_new_address_directly(
    airplay_player: AirPlayPlayer,
) -> None:
    """A device with only a _raop._tcp record serves no /info to ask, so it moves right away."""
    record = AsyncServiceInfo(
        RAOP_DISCOVERY_TYPE,
        f"001122334455@Test Player.{RAOP_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton("192.168.1.60")],
        port=5000,
    )

    airplay_player.set_discovery_info(record, "Test Player")

    assert airplay_player.address == "192.168.1.60"
    assert (IdentifierType.IP_ADDRESS, "192.168.1.60") in airplay_player.identifiers
    cast("MagicMock", airplay_player.mass.create_task).assert_not_called()


def _raop_record(address: str) -> AsyncServiceInfo:
    return AsyncServiceInfo(
        RAOP_DISCOVERY_TYPE,
        f"001122334455@Test Player.{RAOP_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton(address)],
        port=5000,
    )


@pytest.mark.parametrize(
    "lan_address",
    [
        "10.0.1.60",  # class A private range
        "172.20.1.60",  # class B private range
        "192.168.1.60",  # class C private range
    ],
)
def test_a_private_lan_address_replaces_an_ipv6_address(
    airplay_player: AirPlayPlayer, lan_address: str
) -> None:
    """A LAN address is not Docker: its IPv4 record must not be dropped."""
    airplay_player.address = "fde2:6c8d:f3f:4155::1"

    airplay_player.set_discovery_info(_raop_record(lan_address), "Test Player")

    assert airplay_player.address == lan_address


def test_a_docker_bridge_address_does_not_replace_a_routable_address(
    airplay_player: AirPlayPlayer,
) -> None:
    """Containerized devices advertising 172.17.x.x must not displace the real address."""
    airplay_player.address = "192.168.1.60"

    airplay_player.set_discovery_info(_raop_record("172.17.0.1"), "Test Player")

    assert airplay_player.address == "192.168.1.60"


@pytest.mark.asyncio
async def test_config_entries_include_ignore_volume(airplay_player: AirPlayPlayer) -> None:
    """The ignore_volume setting must be offered in the player config entries."""
    entries = await airplay_player.get_config_entries()
    assert any(entry.key == CONF_IGNORE_VOLUME for entry in entries)


@pytest.mark.asyncio
async def test_config_entries_preserve_raop_encryption_setting(
    airplay_player: AirPlayPlayer,
) -> None:
    """RAOP keeps its advanced encryption toggle with the secure default enabled."""
    entries = await airplay_player.get_config_entries()
    entry = next(entry for entry in entries if entry.key == CONF_ENCRYPTION)

    assert entry.default_value is True
    assert entry.hidden is False
    assert entry.advanced is True


@pytest.mark.asyncio
async def test_config_entries_sync_adjust_is_non_advanced(airplay_player: AirPlayPlayer) -> None:
    """AirPlay offers sync_adjust as a discoverable (non-advanced) setting."""
    entries = await airplay_player.get_config_entries()
    entry = next((entry for entry in entries if entry.key == CONF_SYNC_ADJUST), None)
    assert entry is not None
    # non-advanced so users can find it: it is the primary control for compensating
    # a device wired to a TV / AV receiver / amplifier that adds its own audio delay
    assert entry.advanced is False


def _set_discovery_info(
    player: AirPlayPlayer,
    *,
    raop: bool,
    airplay: bool,
    airplay_features: str | None = None,
) -> None:
    """
    Attach discovery mocks so the device advertises the given protocols.

    :param airplay_features: When set, the _airplay service advertises this
        ``features`` bitmask (e.g. to mark the device AirPlay 2 capable).
    """
    if raop:
        raop_info = MagicMock()
        raop_info.properties = {}
        raop_info.decoded_properties = {}
        player.raop_discovery_info = raop_info
    else:
        player.raop_discovery_info = None
    if airplay:
        airplay_info = MagicMock()
        airplay_info.properties = {}
        airplay_info.decoded_properties = {"features": airplay_features} if airplay_features else {}
        player.airplay_discovery_info = airplay_info
    else:
        player.airplay_discovery_info = None


def _make_apple_player() -> AirPlayPlayer:
    """Create an AirPlayPlayer that identifies as a genuine Apple device."""
    return AirPlayPlayer(
        provider=MagicMock(),
        protocol_id="test_player",
        display_name="Test Apple TV",
        address="127.0.0.1",
        manufacturer="Apple",
        model="Apple TV 4K",
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )


# --- Streaming-mode escape hatch: entry visibility ---


@pytest.mark.asyncio
async def test_streaming_mode_offered_for_non_apple_airplay2(
    airplay_player: AirPlayPlayer,
) -> None:
    """A non-Apple AirPlay 2 device gets the streaming-mode pin with its own lanes."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    entries = await airplay_player.get_config_entries()
    entry = next((entry for entry in entries if entry.key == CONF_STREAMING_MODE), None)
    assert entry is not None
    assert not entry.hidden
    assert entry.default_value == STREAMING_MODE_AUTO
    # advanced-only: it is a workaround, not a routine protocol choice
    assert entry.advanced is True
    values = [option.value for option in entry.options]
    # this device advertises RAOP too, so the legacy lane is on offer
    assert STREAMING_MODE_RAOP in values
    assert STREAMING_MODE_AP2_NTP in values


@pytest.mark.asyncio
async def test_streaming_mode_on_apple_offers_every_lane() -> None:
    """Apple devices get every lane they advertise, NTP timing included."""
    player = _make_apple_player()
    _set_discovery_info(player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    entries = await player.get_config_entries()
    entry = next((entry for entry in entries if entry.key == CONF_STREAMING_MODE), None)
    assert entry is not None
    values = [option.value for option in entry.options]
    assert values == [
        STREAMING_MODE_AUTO,
        STREAMING_MODE_AP2_PTP,
        STREAMING_MODE_AP2_NTP,
        STREAMING_MODE_AP2_COMPAT,
        STREAMING_MODE_RAOP,
    ]


@pytest.mark.asyncio
async def test_streaming_mode_hidden_for_raop_only(airplay_player: AirPlayPlayer) -> None:
    """A RAOP-only device has no alternative lane to pin, so the entry is hidden."""
    _set_discovery_info(airplay_player, raop=True, airplay=False)
    entries = await airplay_player.get_config_entries()
    entry = next((entry for entry in entries if entry.key == CONF_STREAMING_MODE), None)
    assert entry is not None
    assert entry.hidden


@pytest.mark.asyncio
async def test_streaming_mode_lanes_for_airplay2_only(airplay_player: AirPlayPlayer) -> None:
    """
    An AirPlay-2-only device offers the AirPlay 2 lanes but no RAOP.

    This is the class the entry exists for: video-class TVs with no _raop
    service and a PTP advertisement their stack never honors need the NTP
    lane as their only escape.
    """
    _set_discovery_info(airplay_player, raop=False, airplay=True, airplay_features=AP2_FEATURES)
    entries = await airplay_player.get_config_entries()
    entry = next((entry for entry in entries if entry.key == CONF_STREAMING_MODE), None)
    assert entry is not None
    values = [option.value for option in entry.options]
    assert STREAMING_MODE_AP2_NTP in values
    assert STREAMING_MODE_RAOP not in values


# --- Protocol resolution ---


@pytest.mark.parametrize(
    ("airplay_props", "raop_props", "expected"),
    [
        # devices advertising the AirPlay 2 feature bits get AirPlay 2
        ({"features": AP2_FEATURES}, {}, StreamingProtocol.AIRPLAY2),
        # the _raop ft field is used as fallback when _airplay lacks features
        ({}, {"ft": "0x445F8A00,0x1C340"}, StreamingProtocol.AIRPLAY2),
        # legacy receivers without the AirPlay 2 feature bits stay on RAOP
        ({"features": "0x5A7FFFF7"}, {}, StreamingProtocol.RAOP),
        # no features advertised at all: RAOP (safe legacy default)
        ({}, {}, StreamingProtocol.RAOP),
    ],
)
def test_protocol_resolution_follows_capability(
    airplay_props: dict[str, str], raop_props: dict[str, str], expected: StreamingProtocol
) -> None:
    """Without the force toggle, protocol resolution follows the advertised AirPlay 2 bits."""
    raop_info = MagicMock()
    raop_info.decoded_properties = raop_props
    airplay_info = MagicMock()
    airplay_info.decoded_properties = airplay_props
    player = AirPlayPlayer(
        provider=MagicMock(),
        protocol_id="test_player",
        display_name="Test Player",
        address="127.0.0.1",
        manufacturer="Test Manufacturer",
        model="Test Model",
        raop_discovery_info=raop_info,
        airplay_discovery_info=airplay_info,
    )
    _configure_player(player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    assert player.protocol == expected


def test_protocol_resolution_airplay_service_only() -> None:
    """A device advertising only the _airplay service is AirPlay 2 even without features."""
    airplay_info = MagicMock()
    airplay_info.decoded_properties = {}
    player = AirPlayPlayer(
        provider=MagicMock(),
        protocol_id="test_player",
        display_name="Test Player",
        address="127.0.0.1",
        manufacturer="Test Manufacturer",
        model="Test Model",
        raop_discovery_info=None,
        airplay_discovery_info=airplay_info,
    )
    _configure_player(player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    assert player.protocol == StreamingProtocol.AIRPLAY2


def test_raop_mode_resolves_to_raop_on_non_apple_airplay2(airplay_player: AirPlayPlayer) -> None:
    """The RAOP mode on an eligible device forces RAOP for both resolution and stream args."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_RAOP})
    assert airplay_player.protocol == StreamingProtocol.RAOP
    assert airplay_player.protocol_override == StreamingProtocol.RAOP


def test_raop_mode_applies_on_apple_with_raop_service() -> None:
    """The RAOP escape hatch works on an Apple device that advertises _raop."""
    player = _make_apple_player()
    _set_discovery_info(player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(player, {CONF_STREAMING_MODE: STREAMING_MODE_RAOP})
    assert player.protocol == StreamingProtocol.RAOP
    assert player.protocol_override == StreamingProtocol.RAOP


def test_ntp_mode_applies_on_apple_airplay2() -> None:
    """The NTP timing pin works on an Apple device, on the AirPlay 2 protocol."""
    player = _make_apple_player()
    _set_discovery_info(player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(player, {CONF_STREAMING_MODE: STREAMING_MODE_AP2_NTP})
    assert player.streaming_mode == STREAMING_MODE_AP2_NTP
    assert player.protocol == StreamingProtocol.AIRPLAY2
    assert player.protocol_override is None


@pytest.mark.parametrize(
    ("stored_mode", "is_local_shairport", "expected"),
    [
        # nqptp on this host holds the PTP ports, so Automatic takes the compat lane
        (STREAMING_MODE_AUTO, True, STREAMING_MODE_AP2_COMPAT),
        # an explicit pin still wins
        (STREAMING_MODE_AP2_NTP, True, STREAMING_MODE_AP2_NTP),
        (STREAMING_MODE_AUTO, False, STREAMING_MODE_AUTO),
    ],
)
def test_local_shairport_defaults_to_compat_mode(
    stored_mode: str, is_local_shairport: bool, expected: str
) -> None:
    """Automatic resolves to compatibility mode for an AirPlay 2 shairport-sync on this host."""
    player = AirPlayPlayer(
        provider=MagicMock(),
        protocol_id="test_player",
        display_name="Shairport",
        address="192.168.1.10",
        manufacturer="Unknown",
        model="ShairportSync",
        raop_discovery_info=None,
        airplay_discovery_info=None,
        is_local_shairport=is_local_shairport,
    )
    _set_discovery_info(player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(player, {CONF_STREAMING_MODE: stored_mode})
    assert player.streaming_mode == expected


@pytest.mark.parametrize(
    ("stored_config", "expected"),
    [
        # no credentials at all: pairing is required before the player is usable
        ({}, True),
        # a legacy RAOP pairing keeps the player usable after the device
        # resolves to AirPlay 2 (the binary streams RAOP-compat with the secret)
        ({CONF_RAOP_CREDENTIALS: "clientid:secret"}, False),
        # AirPlay 2 credentials obviously suffice as well
        ({CONF_AIRPLAY_CREDENTIALS: "a" * 192}, False),
    ],
)
def test_needs_setup_accepts_credentials_for_either_protocol(
    airplay_player: AirPlayPlayer, stored_config: dict[str, str], expected: bool
) -> None:
    """A PIN-pairing device needs setup only when no credentials are stored at all."""
    # PIN-required device that resolves to AirPlay 2 (Apple TV-like)
    airplay_info = MagicMock()
    airplay_info.properties = {b"flags": b"0x8"}
    airplay_info.decoded_properties = {"features": "0x4A7FDFD5,0x3C177FDE"}
    airplay_player.airplay_discovery_info = airplay_info
    # credentials now live in the player's setup_data, read via get_setup_value
    airplay_player.get_setup_value = (  # type: ignore[method-assign]
        lambda key, default=None: stored_config.get(key, default)
    )
    assert airplay_player.needs_setup is expected


# --- Hi-res playback tests ---


def _configure_player(player: AirPlayPlayer, values: dict[str, object]) -> None:
    """Stub the player config to return the given values."""
    player.config.get_value.side_effect = (  # type: ignore[attr-defined]
        lambda key, default=None: values.get(key, default)
    )


@pytest.mark.parametrize(
    ("advertised_audio_formats", "streaming_mode", "airplay2_capable", "expected"),
    [
        # both 24-bit rates listed (Apple TV, HomePod)
        (ALAC_44100_24 | ALAC_48000_24, STREAMING_MODE_AUTO, True, [(44100, 24), (48000, 24)]),
        # one 24-bit rate listed (Shairport Sync): both, the stream converts to it
        (ALAC_44100_16 | ALAC_48000_24, STREAMING_MODE_AUTO, True, [(44100, 24), (48000, 24)]),
        # the RAOP mode cannot do 24-bit: falls back to the 16-bit base
        (ALAC_44100_24, STREAMING_MODE_RAOP, True, [(44100, 16)]),
        # the compatibility mode streams through the 16-bit RAOP flow
        (ALAC_44100_24, STREAMING_MODE_AP2_COMPAT, True, [(44100, 16)]),
        # a receiver that streams RAOP never gets 24-bit, whatever it advertises
        (ALAC_44100_24, STREAMING_MODE_AUTO, False, [(44100, 16)]),
        # only 16-bit advertised: the 16-bit default
        (ALAC_44100_16, STREAMING_MODE_AUTO, True, [(44100, 16)]),
        # nothing advertised (unreachable device or no format tables)
        (0, STREAMING_MODE_AUTO, True, [(44100, 16)]),
    ],
)
def test_hires_supported_sample_rates(
    airplay_player: AirPlayPlayer,
    advertised_audio_formats: int,
    streaming_mode: str,
    airplay2_capable: bool,
    expected: list[tuple[int, int]],
) -> None:
    """The formats the device advertises drive the advertised sample rates."""
    _set_discovery_info(
        airplay_player,
        raop=True,
        airplay=True,
        airplay_features=AP2_FEATURES if airplay2_capable else None,
    )
    airplay_player.advertised_audio_formats = advertised_audio_formats
    _configure_player(airplay_player, {CONF_STREAMING_MODE: streaming_mode})
    assert airplay_player.get_supported_sample_rates() == expected


def test_hires_disabled_in_compatibility_mode(airplay_player: AirPlayPlayer) -> None:
    """A hi-res device pinned to compatibility mode drops back to the 16-bit base."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    airplay_player.advertised_audio_formats = ALAC_44100_24
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AP2_COMPAT})

    # the compat lanes keep reporting AirPlay 2, so the protocol alone cannot gate hi-res
    assert airplay_player.protocol == StreamingProtocol.AIRPLAY2
    assert airplay_player.hires_playback_enabled is False
    assert airplay_player.get_supported_sample_rates() == [(44100, 16)]

    session_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32
    )
    assert airplay_player.get_stream_pcm_format(session_format) == AIRPLAY_PCM_FORMAT


def test_get_stream_pcm_format_hires(airplay_player: AirPlayPlayer) -> None:
    """For a 24-bit capable device the stream format is 24-bit in a s32le container."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    airplay_player.advertised_audio_formats = ALAC_44100_24 | ALAC_48000_24
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})

    session_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32
    )
    stream_format = airplay_player.get_stream_pcm_format(session_format)
    # the binary expects raw s32le on stdin for --bitdepth 24
    assert stream_format.content_type == ContentType.PCM_S32LE
    assert stream_format.sample_rate == 48000
    assert stream_format.bit_depth == 24

    # an unsupported session rate falls back to the 44.1 kHz base
    session_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=96000, bit_depth=32
    )
    stream_format = airplay_player.get_stream_pcm_format(session_format)
    assert stream_format.sample_rate == 44100
    assert stream_format.bit_depth == 24


def test_get_stream_pcm_format_listed_rate_only(airplay_player: AirPlayPlayer) -> None:
    """A receiver that lists 48 kHz 24-bit only gets 44.1 kHz audio at 48 kHz."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    airplay_player.advertised_audio_formats = ALAC_44100_16 | ALAC_48000_24
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})

    session_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32
    )
    stream_format = airplay_player.get_stream_pcm_format(session_format)
    assert stream_format.sample_rate == 48000
    assert stream_format.bit_depth == 24

    # a listed session rate passes through
    session_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32
    )
    assert airplay_player.get_stream_pcm_format(session_format).sample_rate == 48000


def test_get_stream_pcm_format_default(airplay_player: AirPlayPlayer) -> None:
    """Without a 24-bit capable device the stream format is the 44.1/16 default."""
    _set_discovery_info(airplay_player, raop=True, airplay=True)
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    session_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32
    )
    assert airplay_player.get_stream_pcm_format(session_format) == AIRPLAY_PCM_FORMAT


@pytest.mark.parametrize(
    ("aac_supported", "model", "streaming_mode", "airplay2_capable", "offered"),
    [
        (True, "Era 100", STREAMING_MODE_AUTO, True, True),
        (True, "Era 100", STREAMING_MODE_AP2_PTP, True, True),
        (False, "Era 100", STREAMING_MODE_AUTO, True, False),
        # nothing known yet: only a HomePod counts as one that takes it
        (None, "Era 100", STREAMING_MODE_AUTO, True, False),
        (None, "HomePod 2", STREAMING_MODE_AUTO, True, True),
        (None, "Apple TV 4K", STREAMING_MODE_AUTO, True, False),
        (False, "HomePod 2", STREAMING_MODE_AUTO, True, False),
        # the routes without a buffered stream
        (True, "Era 100", STREAMING_MODE_AP2_NTP, True, False),
        (True, "Era 100", STREAMING_MODE_AP2_COMPAT, True, False),
        (True, "Era 100", STREAMING_MODE_RAOP, True, False),
        (True, "Era 100", STREAMING_MODE_AUTO, False, False),
    ],
)
def test_the_compressed_level_is_offered_to_a_device_that_can_be_sent_aac(
    airplay_player: AirPlayPlayer,
    aac_supported: bool | None,
    model: str,
    streaming_mode: str,
    airplay2_capable: bool,
    offered: bool,
) -> None:
    """Compressed plays AAC and is only offered where it can be sent; lossless is the default."""
    _set_discovery_info(
        airplay_player,
        raop=True,
        airplay=True,
        airplay_features=AP2_FEATURES if airplay2_capable else None,
    )
    airplay_player.device_info.manufacturer = "Sonos" if model == "Era 100" else "Apple"
    airplay_player.device_info.model = model
    airplay_player.aac_supported = aac_supported
    config: dict[str, object] = {CONF_STREAMING_MODE: streaming_mode}
    _configure_player(airplay_player, config)
    lossless = {PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.ALAC}

    assert airplay_player.playback_quality_codecs == (
        lossless | ({PlaybackQuality.COMPRESSED: ContentType.AAC} if offered else {})
    )
    assert airplay_player.default_playback_quality == PlaybackQuality.LOSSLESS_COMPRESSED
    assert airplay_player.stream_codec == ContentType.ALAC

    config[CONF_PLAYBACK_QUALITY] = PlaybackQuality.COMPRESSED.value

    assert airplay_player.stream_codec == (ContentType.AAC if offered else ContentType.ALAC)


def test_aac_goes_out_in_the_base_format_while_24_bit_is_on(
    airplay_player: AirPlayPlayer,
) -> None:
    """A player at the compressed level is fed 44.1 kHz / 16-bit; lossless keeps its 24-bit."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    airplay_player.advertised_audio_formats = ALAC_44100_24 | ALAC_48000_24
    airplay_player.aac_supported = True
    config: dict[str, object] = {CONF_STREAMING_MODE: STREAMING_MODE_AUTO}
    _configure_player(airplay_player, config)
    session_format = AudioFormat(
        content_type=ContentType.PCM_S32LE, sample_rate=48000, bit_depth=24
    )

    assert airplay_player.get_stream_pcm_format(session_format) == session_format
    assert airplay_player.get_supported_sample_rates(ContentType.ALAC) == [
        (44100, 24),
        (48000, 24),
    ]
    assert airplay_player.get_supported_sample_rates(ContentType.AAC) == [(44100, 16)]

    config[CONF_PLAYBACK_QUALITY] = PlaybackQuality.COMPRESSED.value

    assert airplay_player.stream_pcm_formats == [AIRPLAY_PCM_FORMAT]
    assert airplay_player.get_stream_pcm_format(session_format) == AIRPLAY_PCM_FORMAT


def _make_hires_player(
    mass: MusicAssistant,
    manufacturer: str,
    model: str,
    stored_toggle: bool | None = None,
    advertised_audio_formats: int = ALAC_44100_24,
) -> AirPlayPlayer:
    """Create an AirPlay 2 player on a real config, with the given device identity and formats."""
    players = use_player_registry(mass)
    players.on_protocol_config_change = AsyncMock()
    mass.config.create_protocol_record(
        "test_player",
        provider="airplay",
        player_id=None,
        role=ProtocolRole.NATIVE,
        default_name="Test Player",
    )
    if stored_toggle is not None:
        mass.config.set_protocol_value("test_player", CONF_ENABLE_HIRES, stored_toggle)
    player = AirPlayPlayer(
        provider=MagicMock(mass=mass, instance_id="airplay", domain="airplay"),
        protocol_id="test_player",
        display_name="Test Player",
        address="127.0.0.1",
        manufacturer=manufacturer,
        model=model,
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )
    players._protocols[player.protocol_id] = player
    _set_discovery_info(player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    player.advertised_audio_formats = advertised_audio_formats
    return player


@pytest.mark.parametrize(
    ("manufacturer", "model", "expected"),
    [
        ("Apple", "HomePod 2", False),
        ("Apple", "HomePod", False),
        ("Apple", "Apple TV 4K Gen2", True),
        ("Sonos", "Era 300", True),
    ],
)
async def test_hires_toggle_default_per_device(
    mass_minimal: MusicAssistant, manufacturer: str, model: str, expected: bool
) -> None:
    """The 24-bit toggle defaults off for HomePods and on for everything else."""
    player = _make_hires_player(mass_minimal, manufacturer, model)
    assert player.hires_playback_enabled is expected


@pytest.mark.parametrize(
    ("manufacturer", "model", "stored", "expected"),
    [
        ("Apple", "HomePod 2", True, True),
        ("Apple", "Apple TV 4K Gen2", False, False),
    ],
)
async def test_hires_toggle_override(
    mass_minimal: MusicAssistant, manufacturer: str, model: str, stored: bool, expected: bool
) -> None:
    """A user-set 24-bit toggle overrides the per-device default."""
    player = _make_hires_player(mass_minimal, manufacturer, model, stored_toggle=stored)
    assert player.hires_playback_enabled is expected


async def test_hires_toggle_for_a_receiver_listing_no_24_bit(mass_minimal: MusicAssistant) -> None:
    """24-bit stays off for a receiver that lists none, until switched on by hand."""
    player = _make_hires_player(mass_minimal, "JBL", "MA9100HP", advertised_audio_formats=0)
    assert player.hires_playback_enabled is False
    assert player.get_supported_sample_rates() == [(44100, 16)]

    player = _make_hires_player(
        mass_minimal, "JBL", "MA9100HP", stored_toggle=True, advertised_audio_formats=0
    )
    assert player.hires_playback_enabled is True
    assert player.get_supported_sample_rates() == [(44100, 24), (48000, 24)]


async def test_hires_toggle_is_stored_with_the_protocol(mass_minimal: MusicAssistant) -> None:
    """The 24-bit toggle is read from the stored config of the AirPlay protocol itself."""
    player = _make_hires_player(mass_minimal, "JBL", "MA9100HP", advertised_audio_formats=0)
    # a player config with the id of the protocol is not where the toggle lives
    mass_minimal.config.create_player_record(
        player.protocol_id,
        provider="airplay",
        player_type=PlayerType.PLAYER,
        default_name=None,
        values={CONF_ENABLE_HIRES: True},
    )
    assert player.hires_playback_enabled is False

    mass_minimal.config.set_protocol_value(player.protocol_id, CONF_ENABLE_HIRES, True)
    assert player.hires_playback_enabled is True


async def test_hires_toggle_switched_off_stays_off_through_a_save_before_the_probe(
    mass_minimal: MusicAssistant,
) -> None:
    """A 24-bit toggle switched off stays off through a save made before the formats are known."""
    player = _make_hires_player(mass_minimal, "Sonos", "Era 300")
    # switched off while the receiver lists 24-bit, so its default is on
    await mass_minimal.config.save_protocol_config(player.protocol_id, {CONF_ENABLE_HIRES: False})

    # after a restart the formats are not probed yet, so the default is off: a save of the
    # whole form sends the toggle at that default, along with another change
    player.advertised_audio_formats = 0
    await mass_minimal.config.save_protocol_config(
        player.protocol_id, {CONF_ENABLE_HIRES: False, CONF_ENCRYPTION: False}
    )

    # the probe lands
    player.advertised_audio_formats = ALAC_44100_24
    assert player.hires_playback_enabled is False

    # a reset follows the probed formats again
    await mass_minimal.config.save_protocol_config(player.protocol_id, {CONF_ENABLE_HIRES: None})
    assert player.hires_playback_enabled is True


@pytest.mark.asyncio
async def test_hires_toggle_config_entry_visibility(airplay_player: AirPlayPlayer) -> None:
    """The 24-bit entry is shown on the AirPlay 2 route, on when 24-bit is listed."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})

    # shown without a listed 24-bit format, so it can be switched on by hand
    airplay_player.advertised_audio_formats = ALAC_44100_16
    entries = await airplay_player.get_config_entries()
    hires_entry = next(entry for entry in entries if entry.key == CONF_ENABLE_HIRES)
    assert hires_entry.hidden is False
    assert hires_entry.default_value is False

    airplay_player.advertised_audio_formats = ALAC_44100_24
    entries = await airplay_player.get_config_entries()
    hires_entry = next(entry for entry in entries if entry.key == CONF_ENABLE_HIRES)
    assert hires_entry.hidden is False
    assert hires_entry.default_value is True
    # flipping the toggle must restart an active stream to take effect
    assert hires_entry.requires_reload is True

    # always part of the entry list (so a stored value survives the config
    # parse at registration), but hidden on a route that cannot carry 24-bit
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_RAOP})
    entries = await airplay_player.get_config_entries()
    hires_entry = next(entry for entry in entries if entry.key == CONF_ENABLE_HIRES)
    assert hires_entry.hidden is True


@pytest.mark.asyncio
async def test_session_pcm_format_selection(airplay_player: AirPlayPlayer) -> None:
    """AirPlay delegates the complete session format decision to the shared selector."""
    selected_format = AudioFormat(
        content_type=ContentType.PCM_S24LE,
        sample_rate=48000,
        bit_depth=24,
    )
    streams_audio = cast("MagicMock", airplay_player.mass.streams.audio)
    streams_audio.select_flow_pcm_format = AsyncMock(return_value=selected_format)
    cast("MagicMock", airplay_player.mass.player_queues.get).return_value = None
    media = MagicMock()
    media.source_id = "queue1"
    media.queue_item_id = "item1"
    queue_item = MagicMock()
    queue_item.streamdetails.audio_format.sample_rate = 48000
    airplay_player.mass.player_queues.get_item.return_value = queue_item  # type: ignore[attr-defined]
    sync_clients = [airplay_player, airplay_player]

    fmt = await airplay_player._get_session_pcm_format(sync_clients, media)

    assert fmt is selected_format
    streams_audio.select_flow_pcm_format.assert_awaited_once_with(
        airplay_player,
        start_streamdetails=queue_item.streamdetails,
        crossfade_enabled=False,
        overlay_active=False,
        fallback_sample_rate=AIRPLAY_PCM_FORMAT.sample_rate,
        output_players=sync_clients,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("normalization_mode", "expected_content_type", "expected_bit_depth"),
    [
        (VolumeNormalizationMode.DISABLED, ContentType.PCM_S24LE, 24),
        (VolumeNormalizationMode.MEASUREMENT_ONLY, ContentType.PCM_F32LE, 32),
    ],
)
async def test_session_pcm_format_selects_processing_depth(
    airplay_player: AirPlayPlayer,
    normalization_mode: VolumeNormalizationMode,
    expected_content_type: ContentType,
    expected_bit_depth: int,
) -> None:
    """An AirPlay session only uses float PCM when processing needs headroom."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    airplay_player.advertised_audio_formats = ALAC_48000_24
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    airplay_player.mass.streams.audio = StreamsAudio(airplay_player.mass)
    cast("MagicMock", airplay_player.mass.config.get_player_dsp_config).return_value = MagicMock(
        enabled=False
    )
    cast("MagicMock", airplay_player.mass.room_correction.playing_profile).return_value = None
    cast(
        "MagicMock", airplay_player.mass.streams.get_crossfade_mode
    ).return_value = CrossfadeMode.DISABLED

    streamdetails = MagicMock()
    streamdetails.audio_format = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=24,
    )
    # nothing was decoded on our behalf here, and a MagicMock attribute would
    # otherwise stand in for a real handoff format
    streamdetails.decoded_audio_format = None
    streamdetails.media_type = MediaType.TRACK
    streamdetails.volume_normalization_mode = normalization_mode
    queue_item = MagicMock(streamdetails=streamdetails)
    queue = MagicMock(crossfade_enabled=False, overlay_enabled=False, overlay_source=None)
    cast("MagicMock", airplay_player.mass.player_queues.get).return_value = queue
    cast("MagicMock", airplay_player.mass.player_queues.get_item).return_value = queue_item
    media = MagicMock(source_id="queue1", queue_item_id="item1", media_type=MediaType.TRACK)

    fmt = await airplay_player._get_session_pcm_format([airplay_player], media)

    assert fmt.content_type == expected_content_type
    assert fmt.sample_rate == 48000
    assert fmt.bit_depth == expected_bit_depth


@pytest.mark.asyncio
async def test_group_with_a_48k_only_receiver_and_a_16_bit_member(
    airplay_player: AirPlayPlayer,
) -> None:
    """A receiver that lists 48 kHz 24-bit only shares a session rate with a 16-bit member."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    airplay_player.advertised_audio_formats = ALAC_44100_16 | ALAC_48000_24
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    member = AirPlayPlayer(
        provider=cast("AirPlayProvider", airplay_player.provider),
        protocol_id="member",
        display_name="Member",
        address="127.0.0.2",
        manufacturer="Test Manufacturer",
        model="Test Model",
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )
    _set_discovery_info(member, raop=True, airplay=False)
    airplay_player.mass.streams.audio = StreamsAudio(airplay_player.mass)
    cast("MagicMock", airplay_player.mass.config.get_player_dsp_config).return_value = MagicMock(
        enabled=False
    )
    cast(
        "MagicMock", airplay_player.mass.streams.get_crossfade_mode
    ).return_value = CrossfadeMode.DISABLED
    streamdetails = MagicMock()
    streamdetails.audio_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16
    )
    streamdetails.decoded_audio_format = None
    streamdetails.media_type = MediaType.TRACK
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.DISABLED
    queue = MagicMock(crossfade_enabled=False, overlay_enabled=False, overlay_source=None)
    cast("MagicMock", airplay_player.mass.player_queues.get).return_value = queue
    cast("MagicMock", airplay_player.mass.player_queues.get_item).return_value = MagicMock(
        streamdetails=streamdetails
    )
    media = MagicMock(source_id="queue1", queue_item_id="item1", media_type=MediaType.TRACK)

    session_format = await airplay_player._get_session_pcm_format([airplay_player, member], media)

    assert session_format.sample_rate == 44100
    # each member converts the session audio to its own stream format
    assert airplay_player.get_stream_pcm_format(session_format).sample_rate == 48000
    assert member.get_stream_pcm_format(session_format) == AIRPLAY_PCM_FORMAT


@pytest.mark.parametrize("compressed_leads", [True, False])
async def test_a_compressed_member_leaves_a_lossless_one_its_24_bit(
    airplay_player: AirPlayPlayer, compressed_leads: bool
) -> None:
    """Each member of a group plays its own level: only the compressed one is fed 16-bit."""
    member = AirPlayPlayer(
        provider=cast("AirPlayProvider", airplay_player.provider),
        protocol_id="member",
        display_name="Member",
        address="127.0.0.2",
        manufacturer="Test Manufacturer",
        model="Test Model",
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )
    for player, quality in (
        (airplay_player, PlaybackQuality.LOSSLESS_COMPRESSED),
        (member, PlaybackQuality.COMPRESSED),
    ):
        _set_discovery_info(player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
        player.advertised_audio_formats = ALAC_44100_24 | ALAC_48000_24
        player.aac_supported = True
        player.set_config(MagicMock())
        _configure_player(
            player,
            {CONF_STREAMING_MODE: STREAMING_MODE_AUTO, CONF_PLAYBACK_QUALITY: quality.value},
        )
    airplay_player.mass.streams.audio = StreamsAudio(airplay_player.mass)
    cast("MagicMock", airplay_player.mass.config.get_player_dsp_config).return_value = MagicMock(
        enabled=False
    )
    cast("MagicMock", airplay_player.mass.room_correction.playing_profile).return_value = None
    cast(
        "MagicMock", airplay_player.mass.streams.get_crossfade_mode
    ).return_value = CrossfadeMode.DISABLED
    streamdetails = MagicMock()
    streamdetails.audio_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=48000, bit_depth=24
    )
    streamdetails.decoded_audio_format = None
    streamdetails.media_type = MediaType.TRACK
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.DISABLED
    queue = MagicMock(crossfade_enabled=False, overlay_enabled=False, overlay_source=None)
    cast("MagicMock", airplay_player.mass.player_queues.get).return_value = queue
    cast("MagicMock", airplay_player.mass.player_queues.get_item).return_value = MagicMock(
        streamdetails=streamdetails
    )
    media = MagicMock(source_id="queue1", queue_item_id="item1", media_type=MediaType.TRACK)
    clients = [member, airplay_player] if compressed_leads else [airplay_player, member]

    session_format = await clients[0]._get_session_pcm_format(clients, media)

    assert (session_format.sample_rate, session_format.bit_depth) == (48000, 24)
    lossless_format = airplay_player.get_stream_pcm_format(session_format)
    assert (lossless_format.sample_rate, lossless_format.bit_depth) == (48000, 24)
    assert member.get_stream_pcm_format(session_format) == AIRPLAY_PCM_FORMAT


# --- Volume and Mute tests ---


def _setup_running_stream(player: AirPlayPlayer) -> AsyncMock:
    """Attach a mock running stream to the player and return the send_cli_command mock."""
    stream = MagicMock()
    stream.running = True
    # every streaming player has a session; this one is playing, not parked
    stream.session = MagicMock(parked=False)
    send_cmd = AsyncMock()
    stream.send_cli_command = send_cmd
    player.stream = stream
    return send_cmd


@pytest.mark.asyncio
async def test_volume_mute_sends_zero(airplay_player: AirPlayPlayer) -> None:
    """Muting with a running stream should send VOLUME=0."""
    send_cmd = _setup_running_stream(airplay_player)
    airplay_player._attr_volume_level = 75

    await airplay_player.volume_mute(True)

    send_cmd.assert_called_once_with("VOLUME=0")
    assert airplay_player._attr_volume_muted is True


@pytest.mark.asyncio
async def test_volume_set_skipped_while_muted(airplay_player: AirPlayPlayer) -> None:
    """Volume changes while muted should NOT send a CLI command."""
    send_cmd = _setup_running_stream(airplay_player)
    airplay_player._attr_volume_muted = True

    await airplay_player.volume_set(60)

    send_cmd.assert_not_called()
    assert airplay_player._attr_volume_level == 60


@pytest.mark.asyncio
async def test_volume_set_records_level_before_sending(airplay_player: AirPlayPlayer) -> None:
    """A resync reading the level mid-send must observe the new volume, not the old one."""
    send_cmd = _setup_running_stream(airplay_player)
    airplay_player._attr_volume_level = 20
    observed: list[int | None] = []

    async def read_level_while_sending(_command: str) -> bool:
        # stands in for the connect-time volume resync, which reads the player's
        # level while this send is still suspended
        await asyncio.sleep(0)
        observed.append(airplay_player.volume_level)
        return True

    send_cmd.side_effect = read_level_while_sending

    await airplay_player.volume_set(80)

    assert observed == [80]
    assert airplay_player.volume_level == 80


@pytest.mark.asyncio
async def test_volume_set_records_level_when_the_send_fails(
    airplay_player: AirPlayPlayer,
) -> None:
    """A dropped command must not lose the requested level; the resync repairs the device."""
    send_cmd = _setup_running_stream(airplay_player)
    send_cmd.return_value = False
    airplay_player._attr_volume_level = 20

    await airplay_player.volume_set(80)

    send_cmd.assert_awaited_once_with("VOLUME=80")
    assert airplay_player.volume_level == 80


@pytest.mark.asyncio
async def test_volume_unmute_restores_volume(airplay_player: AirPlayPlayer) -> None:
    """Unmuting with a running stream should send VOLUME={current_volume}."""
    send_cmd = _setup_running_stream(airplay_player)
    airplay_player._attr_volume_level = 42
    airplay_player._attr_volume_muted = True

    await airplay_player.volume_mute(False)

    send_cmd.assert_called_once_with("VOLUME=42")
    assert airplay_player._attr_volume_muted is False


@pytest.mark.asyncio
@pytest.mark.parametrize("manufacturer", ["Samsung", "Samsung Electronics", "SAMSUNG"])
async def test_a_samsung_is_sent_the_volume_it_reads_as_the_level(
    airplay_player: AirPlayPlayer, manufacturer: str
) -> None:
    """A volume command and an unmute send a Samsung receiver the dB value of its own scale."""
    airplay_player.device_info.manufacturer = manufacturer
    send_cmd = _setup_running_stream(airplay_player)

    await airplay_player.volume_set(20)
    send_cmd.assert_awaited_once_with("VOLUME_DB=-12.944845")

    airplay_player._attr_volume_muted = True
    await airplay_player.volume_mute(False)
    assert send_cmd.await_args_list[1:] == [call("VOLUME_DB=-12.944845")]


@pytest.mark.asyncio
async def test_a_samsung_is_silenced_by_a_mute_and_by_level_zero(
    airplay_player: AirPlayPlayer,
) -> None:
    """A mute and level 0 reach a Samsung receiver as silence, not as the end of its scale."""
    airplay_player.device_info.manufacturer = "Samsung"
    send_cmd = _setup_running_stream(airplay_player)

    await airplay_player.volume_set(0)
    await airplay_player.volume_mute(True)

    assert send_cmd.await_args_list == [call("VOLUME=0"), call("VOLUME=0")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manufacturer", "command"),
    [("Samsung", "VOLUME_DB=-12.579308"), ("Test Manufacturer", "VOLUME=21")],
)
async def test_a_stream_starts_at_the_level_on_the_scale_of_the_receiver(
    airplay_player: AirPlayPlayer, manufacturer: str, command: str
) -> None:
    """The level sent when a stream starts is on the volume scale of the receiver."""
    airplay_player.device_info.manufacturer = manufacturer
    airplay_player.device_info.add_identifier(IdentifierType.MAC_ADDRESS, "AA:BB:CC:DD:EE:FF")
    airplay_player._attr_volume_level = 21
    stream = AirPlayStream(airplay_player)

    with patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command:
        await stream._send_current_volume()

    send_command.assert_awaited_once_with(command)


@pytest.mark.asyncio
async def test_volume_mute_no_stream(airplay_player: AirPlayPlayer) -> None:
    """Muting without a running stream should update state without CLI commands."""
    airplay_player.stream = None

    with patch.object(AirPlayPlayer, "update_state") as mock_update:
        await airplay_player.volume_mute(True)

        assert airplay_player._attr_volume_muted is True
        mock_update.assert_called_once()


def _attach_to_player(
    protocol: AirPlayPlayer,
    own: object | None = None,
    controls: dict[str, object] | None = None,
) -> MagicMock:
    """
    Attach the protocol to a player mock that resolves its controls like Player does.

    :param protocol: The AirPlay protocol to attach.
    :param own: The own (native) protocol of the player, if any.
    :param controls: Other attached protocols of the player, by id.
    """
    player = MagicMock(spec=Player)
    player.player_id = "pl0123456789ab"
    lookup = {PLAYER_CONTROL_NATIVE: own, protocol.protocol_id: protocol, **(controls or {})}
    player.get_control_protocol.side_effect = lookup.get
    protocol.set_player(player)
    return player


def test_can_group_with_skips_protocols_that_wait_for_their_player(
    airplay_player: AirPlayPlayer,
) -> None:
    """Only AirPlay protocols that are attached to a player are offered as group members."""
    attached = MagicMock(protocol_id="attached", available=True)
    waiting = MagicMock(protocol_id="waiting", available=True, player=None)
    offline = MagicMock(protocol_id="offline", available=False)
    provider = cast("MagicMock", airplay_player.provider)
    provider.get_players.return_value = [airplay_player, attached, waiting, offline]

    assert airplay_player.can_group_with == {"attached"}


def test_owns_volume_true_while_not_attached(airplay_player: AirPlayPlayer) -> None:
    """A protocol without a player has no other interface to defer to."""
    assert airplay_player.owns_volume is True


@pytest.mark.parametrize("owned", [True, False])
def test_owns_volume_is_what_its_player_says_of_this_output(
    airplay_player: AirPlayPlayer, owned: bool
) -> None:
    """While attached, the player tells whether this output owns the volume."""
    player = _attach_to_player(airplay_player)
    player.output_owns_volume.return_value = owned

    assert airplay_player.owns_volume is owned
    # asked for this protocol as the rendering output
    player.output_owns_volume.assert_called_once_with(airplay_player.protocol_id)


@pytest.mark.parametrize(
    ("domain", "role", "level", "airplay_volume"),
    [
        # a whole percent can land a WiiM on its next level up, so its level goes out below it
        ("wiim", ProtocolRole.NATIVE, 7, -27.975),
        ("wiim", ProtocolRole.NATIVE, 1, -29.775),
        ("bose_soundtouch", ProtocolRole.NATIVE, 7, -27.9),
        # a generic LinkPlay speaker (an Edifier) the wiim provider only controls returns to
        # its last AirPlay level, 100 after a power cut, and has the steps of a WiiM
        ("wiim", ProtocolRole.CONTROL, 7, -27.975),
        ("wiim", ProtocolRole.CONTROL, 20, -24.075),
        # below the AirPlay scale there is only mute
        ("wiim", ProtocolRole.NATIVE, 0, -144.0),
        ("wiim", ProtocolRole.CONTROL, 0, -144.0),
        ("bose_soundtouch", ProtocolRole.NATIVE, 0, -144.0),
    ],
)
def test_native_start_volume_is_the_level_of_a_device_that_sets_its_own(
    airplay_player: AirPlayPlayer,
    domain: str,
    role: ProtocolRole,
    level: int,
    airplay_volume: float,
) -> None:
    """A WiiM, Edifier or Bose SoundTouch whose own protocol owns the volume starts at its level."""
    player = _attach_to_player(
        airplay_player, own=_native_protocol(domain, volume_level=level, role=role)
    )
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.volume_muted = False

    assert airplay_player.native_start_volume == pytest.approx(airplay_volume)
    player.volume_control_for_output.assert_called_once_with(airplay_player.protocol_id)


def test_native_start_volume_is_none_for_a_device_that_keeps_its_own_level(
    airplay_player: AirPlayPlayer,
) -> None:
    """A device not known to set a level of its own, such as a MusicCast receiver, gets none."""
    player = _attach_to_player(airplay_player, own=_native_protocol("musiccast"))
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.volume_muted = False

    assert airplay_player.native_start_volume is None


def test_native_start_volume_is_none_for_a_device_another_provider_only_controls(
    airplay_player: AirPlayPlayer,
) -> None:
    """A device only controlled by a provider not known to set a level of its own gets none."""
    player = _attach_to_player(
        airplay_player, own=_native_protocol("musiccast", role=ProtocolRole.CONTROL)
    )
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.volume_muted = False

    assert airplay_player.native_start_volume is None


@pytest.mark.parametrize("control", ["test_player", "dlna_player", "media_player.amplifier"])
def test_native_start_volume_is_none_when_the_native_protocol_does_not_own_the_volume(
    airplay_player: AirPlayPlayer, control: str
) -> None:
    """The level of any other control is not the level of the device itself."""
    player = _attach_to_player(
        airplay_player,
        own=_native_protocol("wiim"),
        controls={"dlna_player": MagicMock(underlying_protocol_id=None)},
    )
    player.volume_control_for_output.return_value = control
    player.volume_muted = False

    assert airplay_player.native_start_volume is None


def test_native_start_volume_is_none_while_the_player_is_muted(
    airplay_player: AirPlayPlayer,
) -> None:
    """A muted player is not handed a level that would make it heard."""
    player = _attach_to_player(airplay_player, own=_native_protocol("wiim"))
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.volume_muted = True

    assert airplay_player.native_start_volume is None


def test_native_start_volume_is_none_while_not_attached(airplay_player: AirPlayPlayer) -> None:
    """A protocol without a player has no native protocol to take a level from."""
    assert airplay_player.native_start_volume is None


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        # a level commanded after the moment, on the native scale of the device
        ((1, 101.0), (-29.775, 101.0)),
        ((0, 101.0), (-144.0, 101.0)),
        # a level commanded before the moment, or none at all
        ((1, 99.0), None),
        (None, None),
    ],
)
def test_commanded_start_volume_is_the_level_of_a_volume_command_given_since(
    airplay_player: AirPlayPlayer,
    target: tuple[int, float] | None,
    expected: tuple[float, float] | None,
) -> None:
    """A volume command given after the native level was read is the level to start at."""
    player = _attach_to_player(
        airplay_player, own=_native_protocol("wiim", volume_level=75, role=ProtocolRole.CONTROL)
    )
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.extra_data = {} if target is None else {ATTR_VOLUME_TARGET: target}

    commanded = airplay_player.commanded_start_volume(100.0)

    if expected is None:
        assert commanded is None
    else:
        assert commanded is not None
        assert commanded[0] == pytest.approx(expected[0])
        assert commanded[1] == expected[1]


def test_commanded_start_volume_keeps_to_the_volume_limits_of_the_player(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    The commanded level is logical, so it goes out within the limits of the player.

    With a maximum of 40, a command of 50 sets the device to 20, as the command itself does.
    """
    _stub_volume_scaling(cast("MagicMock", airplay_player.provider), max_volume=40)
    player = _attach_to_player(
        airplay_player, own=_native_protocol("wiim", volume_level=75, role=ProtocolRole.CONTROL)
    )
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.extra_data = {ATTR_VOLUME_TARGET: (50, 101.0)}

    commanded = airplay_player.commanded_start_volume(100.0)

    assert commanded is not None
    assert commanded[0] == pytest.approx(-24.075)


def test_commanded_start_volume_is_none_without_a_native_start_level(
    airplay_player: AirPlayPlayer,
) -> None:
    """A device not known to set a level of its own gets no commanded start level either."""
    player = _attach_to_player(airplay_player, own=_native_protocol("musiccast"))
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.extra_data = {ATTR_VOLUME_TARGET: (1, 101.0)}

    assert airplay_player.commanded_start_volume(100.0) is None


async def test_refresh_native_start_volume_reads_the_level_of_the_device_afresh(
    airplay_player: AirPlayPlayer,
) -> None:
    """The protocol a session starts at the level of reads it from the device first."""
    native = _native_protocol("wiim", role=ProtocolRole.CONTROL)
    native.refresh_volume = AsyncMock()
    player = _attach_to_player(airplay_player, own=native)
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE

    await airplay_player.refresh_native_start_volume()

    native.refresh_volume.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("domain", "control"),
    [
        # a device not known to set a level of its own does not start at the native level
        ("musiccast", PLAYER_CONTROL_NATIVE),
        # nor does one whose native protocol does not own the volume of this output
        ("wiim", "dlna_player"),
    ],
)
async def test_refresh_native_start_volume_reads_nothing_without_a_native_start_level(
    airplay_player: AirPlayPlayer, domain: str, control: str
) -> None:
    """Without a native level to start at, no protocol is asked for its level."""
    native = _native_protocol(domain)
    native.refresh_volume = AsyncMock()
    player = _attach_to_player(airplay_player, own=native)
    player.volume_control_for_output.return_value = control

    await airplay_player.refresh_native_start_volume()

    native.refresh_volume.assert_not_awaited()


async def test_refresh_native_start_volume_keeps_the_known_level_of_a_slow_device(
    airplay_player: AirPlayPlayer,
) -> None:
    """A device that does not answer in time holds up its session start no longer."""
    native = _native_protocol("wiim", volume_level=7, role=ProtocolRole.CONTROL)

    async def no_answer() -> None:
        await asyncio.sleep(10)

    native.refresh_volume = AsyncMock(side_effect=no_answer)
    player = _attach_to_player(airplay_player, own=native)
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    player.volume_muted = False

    with patch(
        "music_assistant.providers.airplay.player.AIRPLAY_NATIVE_VOLUME_REFRESH_TIMEOUT_S", 0.01
    ):
        await airplay_player.refresh_native_start_volume()

    assert airplay_player.native_start_volume == pytest.approx(-27.975)


@pytest.mark.parametrize(
    ("target", "commanded"),
    [((25, 101.0), True), ((25, 99.0), False), (None, False)],
)
def test_volume_commanded_since_follows_the_last_volume_command(
    airplay_player: AirPlayPlayer, target: tuple[int, float] | None, commanded: bool
) -> None:
    """Only a volume command given through Music Assistant after the moment counts."""
    player = _attach_to_player(airplay_player)
    player.extra_data = {} if target is None else {ATTR_VOLUME_TARGET: target}

    assert airplay_player.volume_commanded_since(100.0) is commanded


def test_volume_commanded_since_is_false_while_not_attached(
    airplay_player: AirPlayPlayer,
) -> None:
    """A protocol without a player has no volume commands to look at."""
    assert airplay_player.volume_commanded_since(100.0) is False


def _native_protocol(
    domain: str, volume_level: int = 30, role: ProtocolRole = ProtocolRole.NATIVE
) -> MagicMock:
    """
    Build the native protocol of a player.

    :param domain: Domain of the provider the native protocol belongs to.
    :param volume_level: The level the native protocol reports.
    :param role: The role the protocol has on its device.
    """
    return MagicMock(
        provider=MagicMock(domain=domain),
        volume_level=volume_level,
        underlying_protocol_id=None,
        role=role,
    )


def test_update_volume_from_device_keeps_native_parent_feedback(
    airplay_player: AirPlayPlayer,
) -> None:
    """Use DACP feedback to keep the AirPlay volume current, stored on the protocol."""
    player = _attach_to_player(airplay_player, own=MagicMock(underlying_protocol_id=None))
    player.volume_level = 42
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 57
    airplay_player.last_command_sent = time.time()

    with patch.object(AirPlayPlayer, "update_state") as mock_update:
        airplay_player.update_volume_from_device(57)

    assert airplay_player._attr_volume_level == 57
    airplay_player.mass.config.set_protocol_value.assert_called_once_with(  # type: ignore[attr-defined]
        airplay_player.protocol_id, CONF_STORED_VOLUME, 57
    )
    mock_update.assert_called_once()


async def _report_device_level(
    airplay_player: AirPlayPlayer, native_domain: str, volume: int, airplay_volume: float | None
) -> MagicMock:
    """
    Have the device report a level while its native protocol owns the volume.

    :param airplay_player: The AirPlay protocol the device reports on.
    :param native_domain: Domain of the provider of the native protocol.
    :param volume: The reported level on the 0-100 scale.
    :param airplay_volume: The reported AirPlay volume in dB, None for a report without one.
    :return: The running stream the level is set on.
    """
    player = _attach_to_player(airplay_player, own=_native_protocol(native_domain))
    player.volume_control_for_output.return_value = PLAYER_CONTROL_NATIVE
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 3
    airplay_player.last_command_sent = time.time() - 10
    stream = MagicMock(running=True, send_cli_command=AsyncMock())
    airplay_player.stream = stream
    adoptions: list[Coroutine[Any, Any, None]] = []
    airplay_player.mass.create_task = MagicMock(side_effect=adoptions.append)  # type: ignore[method-assign]

    airplay_player.update_volume_from_device(volume, airplay_volume)
    while adoptions:
        await adoptions.pop()
    return stream


@pytest.mark.asyncio
async def test_a_device_level_is_set_on_the_device_while_the_native_protocol_owns_the_volume(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A level the device reports is set over AirPlay, also while its own control owns the volume.

    A Sonos holds a change made with its own controls until the sender sets that level.
    """
    stream = await _report_device_level(airplay_player, "sonos", 5, -28.5)

    stream.send_cli_command.assert_awaited_once_with("VOLUME_DB=-28.500000")
    assert airplay_player._attr_volume_level == 5


@pytest.mark.asyncio
async def test_a_device_level_goes_back_exactly_as_the_device_reported_it(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A level the device reports goes back in dB as reported, not rounded to a whole percent.

    A WiiM reports its level 5 as -28.65 dB; set again as 5% (-28.5 dB) it lands on 6.
    """
    stream = await _report_device_level(airplay_player, "wiim", 5, -28.65)

    stream.send_cli_command.assert_awaited_once_with("VOLUME_DB=-28.650000")
    assert airplay_player._attr_volume_level == 5


@pytest.mark.asyncio
async def test_a_samsung_level_without_an_airplay_volume_goes_back_on_its_scale(
    airplay_player: AirPlayPlayer,
) -> None:
    """A level a Samsung receiver reports without a dB value goes back as the dB value for it."""
    airplay_player.device_info.manufacturer = "Samsung"
    stream = await _report_device_level(airplay_player, "samsung", 20, None)

    stream.send_cli_command.assert_awaited_once_with("VOLUME_DB=-12.944845")


@pytest.mark.asyncio
async def test_a_new_level_one_step_away_right_after_a_command_goes_back(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    Every new level the device reports goes back, also one step away right after a command.

    A Sonos turned up step by step asks for each level in turn; a level left out stays
    unapplied, so a sweep would stop at its first step.
    """
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 5
    airplay_player.last_command_sent = time.time()
    stream = MagicMock(running=True, send_cli_command=AsyncMock())
    airplay_player.stream = stream
    adoptions: list[Coroutine[Any, Any, None]] = []
    airplay_player.mass.create_task = MagicMock(side_effect=adoptions.append)  # type: ignore[method-assign]

    airplay_player.update_volume_from_device(6, -28.2)
    while adoptions:
        await adoptions.pop()

    stream.send_cli_command.assert_awaited_once_with("VOLUME_DB=-28.200000")
    assert airplay_player._attr_volume_level == 6


def test_release_foreign_mute_latch_clears_mute_owned_by_other_control(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    Clear our mute when it is owned by a control that doesn't render this stream.

    The mute is a latch that only an explicit unmute clears, so a mute applied while
    a sibling interface owned the player would otherwise start this stream silent and
    swallow every volume command after it.
    """
    player = _attach_to_player(airplay_player)
    player.output_owns_mute.return_value = False
    airplay_player._attr_volume_muted = True

    with patch.object(AirPlayPlayer, "update_state") as mock_update:
        airplay_player.release_foreign_mute_latch()

    assert airplay_player._attr_volume_muted is False
    mock_update.assert_called_once()
    # asked for this protocol as the rendering output
    player.output_owns_mute.assert_called_once_with(airplay_player.protocol_id)


def test_release_foreign_mute_latch_keeps_mute_owned_by_this_output(
    airplay_player: AirPlayPlayer,
) -> None:
    """Keep our own mute when this protocol owns the player's mute."""
    player = _attach_to_player(airplay_player)
    player.output_owns_mute.return_value = True
    airplay_player._attr_volume_muted = True

    with patch.object(AirPlayPlayer, "update_state") as mock_update:
        airplay_player.release_foreign_mute_latch()

    assert airplay_player._attr_volume_muted is True
    mock_update.assert_not_called()


def test_release_foreign_mute_latch_does_nothing_when_not_muted(
    airplay_player: AirPlayPlayer,
) -> None:
    """Never having latched a mute is not something to act on."""
    player = _attach_to_player(airplay_player)
    airplay_player._attr_volume_muted = False

    with patch.object(AirPlayPlayer, "update_state") as mock_update:
        airplay_player.release_foreign_mute_latch()

    assert airplay_player._attr_volume_muted is False
    player.output_owns_mute.assert_not_called()
    mock_update.assert_not_called()


def _bridge_sees(player: AirPlayPlayer) -> list[tuple[str, int | None, bool | None]]:
    """Record the volume and mute an AirPlay protocol reports whenever it syncs its bridge."""
    seen: list[tuple[str, int | None, bool | None]] = []
    bridge_manager = cast("MagicMock", cast("AirPlayProvider", player.provider).bridge_manager)
    bridge_manager.sync_volume.side_effect = lambda protocol_id: seen.append(
        (protocol_id, player.volume_level, player.volume_muted)
    )
    return seen


async def test_a_volume_set_reaches_the_sendspin_bridge(airplay_player: AirPlayPlayer) -> None:
    """The bridge adopts a level set on the AirPlay protocol, which it reports while bridged."""
    airplay_player._attr_volume_level = 20
    airplay_player._attr_volume_muted = False
    seen = _bridge_sees(airplay_player)

    await airplay_player.volume_set(60)

    assert seen == [("test_player", 60, False)]


async def test_a_mute_reaches_the_sendspin_bridge(airplay_player: AirPlayPlayer) -> None:
    """The bridge adopts a mute set on the AirPlay protocol."""
    airplay_player._attr_volume_level = 20
    airplay_player._attr_volume_muted = False
    seen = _bridge_sees(airplay_player)

    await airplay_player.volume_mute(True)

    assert seen == [("test_player", 20, True)]


def test_device_volume_feedback_reaches_the_sendspin_bridge(
    airplay_player: AirPlayPlayer,
) -> None:
    """A level the device reports itself reaches the bridge, so a knob turned shows while bridged."""
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 57
    airplay_player._attr_volume_muted = False
    airplay_player.last_command_sent = time.time()
    seen = _bridge_sees(airplay_player)

    airplay_player.update_volume_from_device(58)

    assert seen == [("test_player", 58, False)]


def test_a_released_mute_latch_reaches_the_sendspin_bridge(
    airplay_player: AirPlayPlayer,
) -> None:
    """Clearing a mute owned by another control unmutes the bridge too."""
    player = _attach_to_player(airplay_player)
    player.output_owns_mute.return_value = False
    airplay_player._attr_volume_level = 30
    airplay_player._attr_volume_muted = True
    seen = _bridge_sees(airplay_player)

    with patch.object(AirPlayPlayer, "update_state"):
        airplay_player.release_foreign_mute_latch()

    assert seen == [("test_player", 30, False)]


# --- Pause / stop dispatch tests ---


def test_supported_features_always_includes_pause(airplay_player: AirPlayPlayer) -> None:
    """
    PAUSE stays advertised whether or not the player is grouped.

    Keeping PAUSE keeps the AirPlay player itself as the pause control target, so a
    grouped pause parks the complete session (see pause()) instead of the players
    controller falling through to a linked native player's pause, which would only
    pause the sync leader while the other members keep playing.
    """
    airplay_player._attr_group_members = []
    assert PlayerFeature.PAUSE in airplay_player.supported_features
    # sync leader: still advertises PAUSE
    airplay_player._attr_group_members = ["test_player", "child"]
    assert PlayerFeature.PAUSE in airplay_player.supported_features


def test_announcements_are_advertised_only_with_live_audio(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    PLAY_ANNOUNCEMENT is advertised only while there is audio to mix a clip into.

    A clip is mixed over the live stream, so without one the players controller
    has to announce its own way - which leaves the device to whatever else may be
    streaming to it (a Sendspin bridge, for one).
    """
    airplay_player._attr_playback_state = PlaybackState.PLAYING
    assert airplay_player.stream is None
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in airplay_player.supported_features
    # a stream that is up but not yet connected renders nothing
    airplay_player.stream = MagicMock(running=True, connected=False, superseded=False)
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in airplay_player.supported_features
    # A real bool for superseded: a bare MagicMock reads as a stream already handed
    # to a teardown, which renders nothing either.
    airplay_player.stream = MagicMock(running=True, connected=True, superseded=False)
    assert PlayerFeature.PLAY_ANNOUNCEMENT in airplay_player.supported_features
    # the bridge's own stream is a regular AirPlayStream the clip mixes into, so a
    # Sendspin-bridged player streaming through it keeps the feature
    bridge_manager = cast("AirPlayProvider", airplay_player.provider).bridge_manager
    with patch.object(bridge_manager, "get_bridge", return_value=MagicMock()):
        assert PlayerFeature.PLAY_ANNOUNCEMENT in airplay_player.supported_features
    airplay_player._attr_playback_state = PlaybackState.PAUSED
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in airplay_player.supported_features


def test_player_in_a_session_lines_up_its_announcement_start(
    airplay_player: AirPlayPlayer,
) -> None:
    """The clip is mixed into live audio at the requested level, in step across members."""
    airplay_player.stream = MagicMock(running=True, session=MagicMock())

    assert airplay_player.announcement_features == {
        AnnouncementFeature.SUPPORTS_VOLUME,
        AnnouncementFeature.APPLIES_VOLUME,
        AnnouncementFeature.COORDINATES_START,
    }


def test_bridged_player_does_not_line_up_its_announcement_start(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A Sendspin-bridged player has no stream session to line up its start in.

    A group announcement then plays through the group's own stream, instead of each
    member picking its own start and the rooms being heard out of step.
    """
    airplay_player.stream = MagicMock(running=True, session=None)

    assert airplay_player.announcement_features == {
        AnnouncementFeature.SUPPORTS_VOLUME,
        AnnouncementFeature.APPLIES_VOLUME,
    }


def test_volume_reports_are_ignored_while_our_own_level_echoes(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A level we sent ourselves is ignored when the receiver echoes it back.

    Every level handed to a receiver comes back over DACP; taken at face value that
    echo reads as the user turning the knob and is written straight back out.
    """
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 30

    airplay_player.suppress_volume_reports(10)

    assert airplay_player.ignore_volume_reports is True
    with patch.object(AirPlayPlayer, "update_state") as mock_update:
        airplay_player.update_volume_from_device(55)
    assert airplay_player._attr_volume_level == 30
    mock_update.assert_not_called()
    airplay_player.mass.create_task.assert_not_called()  # type: ignore[attr-defined]


def test_volume_report_suppression_expires(airplay_player: AirPlayPlayer) -> None:
    """Past its window the device's own volume reports are acted on again."""
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    expired = time.time() + 10

    airplay_player.suppress_volume_reports(5)
    # a shorter window never shortens the one already open
    airplay_player.suppress_volume_reports(1)

    with patch("music_assistant.providers.airplay.player.time.time", return_value=expired - 6):
        assert airplay_player.ignore_volume_reports is True
    with patch("music_assistant.providers.airplay.player.time.time", return_value=expired):
        assert airplay_player.ignore_volume_reports is False


@pytest.mark.asyncio
async def test_adopting_a_device_level_keeps_the_next_report_visible(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    Writing a device-reported level back does not blind us to the reports after it.

    That write is a volume command like any other and so arms the echo grace, but it
    only hands the device its own level: left armed it would swallow the rest of a
    volume the user is still turning up.
    """
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 30
    stream = MagicMock(running=True)
    # the running stream arms the grace for every level it delivers
    stream.send_cli_command = AsyncMock(
        side_effect=lambda _command: airplay_player.suppress_volume_reports()
    )
    airplay_player.stream = stream
    adoptions: list[Coroutine[Any, Any, None]] = []
    airplay_player.mass.create_task = MagicMock(side_effect=adoptions.append)  # type: ignore[method-assign]

    airplay_player.update_volume_from_device(55)
    while adoptions:
        await adoptions.pop()

    assert airplay_player._attr_volume_level == 55
    stream.send_cli_command.assert_awaited_once_with("VOLUME=55")

    # the user keeps turning the knob: the report that follows is acted on
    airplay_player.update_volume_from_device(70)
    while adoptions:
        await adoptions.pop()

    assert airplay_player._attr_volume_level == 70


@pytest.mark.asyncio
async def test_a_mute_of_the_device_is_undone_by_an_unmute_right_after(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    A mute and an unmute the device reports are both handed back, however soon they follow.

    A Sonos muted with its own control reports -144 dB and, once unmuted, the level it had.
    It stays silent until that level is set over AirPlay.
    """
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 3
    stream = MagicMock(running=True)

    def _deliver(_command: str) -> None:
        # what the running stream does for every level it delivers
        airplay_player.last_command_sent = time.time()
        airplay_player.suppress_volume_reports()

    stream.send_cli_command = AsyncMock(side_effect=_deliver)
    airplay_player.stream = stream
    adoptions: list[Coroutine[Any, Any, None]] = []
    airplay_player.mass.create_task = MagicMock(side_effect=adoptions.append)  # type: ignore[method-assign]
    sync_volume = cast("MagicMock", airplay_player.provider).bridge_manager.sync_volume

    airplay_player.update_volume_from_device(0, -144.0)
    while adoptions:
        await adoptions.pop()

    stream.send_cli_command.assert_awaited_once_with("VOLUME=0")
    assert airplay_player.volume_muted is True
    assert airplay_player._attr_volume_level == 3
    sync_volume.assert_called_once_with(airplay_player.protocol_id)

    # a device that echoes the zero does not get it again
    airplay_player.update_volume_from_device(0, -144.0)
    assert not adoptions

    airplay_player.update_volume_from_device(3, -29.1)
    while adoptions:
        await adoptions.pop()

    assert [call.args[0] for call in stream.send_cli_command.await_args_list] == [
        "VOLUME=0",
        "VOLUME_DB=-29.100000",
    ]
    assert airplay_player._attr_volume_muted is False
    assert airplay_player._attr_volume_level == 3


@pytest.mark.asyncio
async def test_adopting_a_device_level_keeps_an_announcement_window(
    airplay_player: AirPlayPlayer,
) -> None:
    """
    Adopting a device level leaves a longer window opened meanwhile in place.

    An announcement holds the reports off for its whole span; a write-back that lands
    inside it must clear only the moment its own command opened, not that span.
    """
    airplay_player.config.get_value.return_value = False  # type: ignore[attr-defined]
    airplay_player._attr_volume_level = 30
    stream = MagicMock(running=True)
    # an announcement arms its own span while the write-back is in flight
    stream.send_cli_command = AsyncMock(
        side_effect=lambda _command: airplay_player.suppress_volume_reports(30)
    )
    airplay_player.stream = stream
    adoptions: list[Coroutine[Any, Any, None]] = []
    airplay_player.mass.create_task = MagicMock(side_effect=adoptions.append)  # type: ignore[method-assign]

    airplay_player.update_volume_from_device(55)
    while adoptions:
        await adoptions.pop()

    assert airplay_player.ignore_volume_reports is True


@pytest.mark.asyncio
async def test_single_player_play_sends_action_play(airplay_player: AirPlayPlayer) -> None:
    """An unsynced player resumes its paused stream in place with ACTION=PLAY."""
    airplay_player._attr_group_members = []
    send_cmd = _setup_running_stream(airplay_player)
    send_cmd.return_value = True

    await airplay_player.play()

    send_cmd.assert_awaited_once_with("ACTION=PLAY")
    # resume re-anchors the binary, so the tracked re-anchor shift is reset to match
    cast("MagicMock", airplay_player.stream).reset_reanchor_shift.assert_called_once_with()


@pytest.mark.asyncio
async def test_single_player_play_keeps_shift_when_resume_not_delivered(
    airplay_player: AirPlayPlayer,
) -> None:
    """An undelivered ACTION=PLAY leaves the tracked re-anchor shift untouched."""
    airplay_player._attr_group_members = []
    send_cmd = _setup_running_stream(airplay_player)
    send_cmd.return_value = False

    await airplay_player.play()

    send_cmd.assert_awaited_once_with("ACTION=PLAY")
    cast("MagicMock", airplay_player.stream).reset_reanchor_shift.assert_not_called()


@pytest.mark.asyncio
async def test_grouped_play_resumes_active_native_queue(airplay_player: AirPlayPlayer) -> None:
    """A linked AirPlay group resumes the queue of its player, which a native protocol owns."""
    player = _attach_to_player(airplay_player, own=MagicMock())
    airplay_player._attr_group_members = ["test_player", "child"]
    send_cmd = _setup_running_stream(airplay_player)
    active_queue = MagicMock(queue_id="native_parent")

    with (
        patch.object(
            airplay_player.mass.players, "get_active_queue", return_value=active_queue
        ) as get_active_queue,
        patch.object(
            airplay_player.mass.player_queues, "resume", new_callable=AsyncMock
        ) as resume_queue,
    ):
        await airplay_player.play()

    get_active_queue.assert_called_once_with(player)
    resume_queue.assert_awaited_once_with("native_parent", fade_in=False)
    send_cmd.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_player_pause_sends_action_pause(airplay_player: AirPlayPlayer) -> None:
    """An unsynced player pauses the stream in place with ACTION=PAUSE."""
    airplay_player._attr_group_members = []
    airplay_player.mass.players.iter_protocols.return_value = []  # type: ignore[attr-defined]
    send_cmd = _setup_running_stream(airplay_player)

    with patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as mock_stop:
        await airplay_player.pause()

    send_cmd.assert_called_once_with("ACTION=PAUSE")
    mock_stop.assert_not_called()


@pytest.mark.asyncio
async def test_grouped_leader_pause_parks_session(airplay_player: AirPlayPlayer) -> None:
    """A sync leader pauses by parking the session (standby), never sending ACTION=PAUSE."""
    airplay_player._attr_group_members = ["test_player", "child"]
    send_cmd = _setup_running_stream(airplay_player)
    assert airplay_player.stream is not None
    session = cast("MagicMock", airplay_player.stream.session)
    session.standby = AsyncMock(return_value=True)

    with patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as mock_stop:
        await airplay_player.pause()

    session.standby.assert_awaited_once()
    mock_stop.assert_not_called()
    send_cmd.assert_not_called()


@pytest.mark.asyncio
async def test_grouped_pause_falls_back_to_stop(airplay_player: AirPlayPlayer) -> None:
    """When a member cannot be parked, grouped pause stops the session."""
    airplay_player._attr_group_members = ["test_player", "child"]
    send_cmd = _setup_running_stream(airplay_player)
    assert airplay_player.stream is not None
    session = cast("MagicMock", airplay_player.stream.session)
    session.standby = AsyncMock(return_value=False)

    with patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as mock_stop:
        await airplay_player.pause()

    mock_stop.assert_called_once()
    send_cmd.assert_not_called()


@pytest.mark.asyncio
async def test_synced_child_pause_parks_session(airplay_player: AirPlayPlayer) -> None:
    """A synced child also pauses by parking the shared session, never ACTION=PAUSE."""
    airplay_player._attr_group_members = []
    send_cmd = _setup_running_stream(airplay_player)
    assert airplay_player.stream is not None
    session = cast("MagicMock", airplay_player.stream.session)
    session.standby = AsyncMock(return_value=True)

    with (
        patch.object(AirPlayPlayer, "synced_to", new_callable=PropertyMock, return_value="parent"),
        patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as mock_stop,
    ):
        await airplay_player.pause()

    session.standby.assert_awaited_once()
    mock_stop.assert_not_called()
    send_cmd.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("grouped", [False, True])
async def test_hold_parks_the_session(airplay_player: AirPlayPlayer, grouped: bool) -> None:
    """A paused live source parks the session, of a single speaker as well as of a group."""
    airplay_player._attr_group_members = ["test_player", "child"] if grouped else []
    send_cmd = _setup_running_stream(airplay_player)
    assert airplay_player.stream is not None
    session = cast("MagicMock", airplay_player.stream.session)
    session.standby = AsyncMock(return_value=True)

    with patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as mock_stop:
        await airplay_player.hold()

    session.standby.assert_awaited_once()
    mock_stop.assert_not_called()
    send_cmd.assert_not_called()


@pytest.mark.asyncio
async def test_hold_stops_a_session_that_cannot_be_parked(airplay_player: AirPlayPlayer) -> None:
    """A speaker that lost its connection is stopped instead of parked."""
    _setup_running_stream(airplay_player)
    assert airplay_player.stream is not None
    session = cast("MagicMock", airplay_player.stream.session)
    session.standby = AsyncMock(return_value=False)

    with patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as mock_stop:
        await airplay_player.hold()

    mock_stop.assert_called_once()


@pytest.mark.asyncio
async def test_hold_stops_a_player_without_a_session(airplay_player: AirPlayPlayer) -> None:
    """A player that streams nothing has no session to park, so it is stopped."""
    with patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as mock_stop:
        await airplay_player.hold()

    mock_stop.assert_called_once()


# --- Automatic group re-join after unexpected stream loss ---


def _make_idle_player(player_id: str = "test_player") -> AirPlayPlayer:
    """Create an idle, ungrouped AirPlayPlayer wired for the re-join tests."""
    player = AirPlayPlayer(
        provider=MagicMock(),
        protocol_id=player_id,
        display_name=f"Player {player_id}",
        address="127.0.0.1",
        manufacturer="Test Manufacturer",
        model="Test Model",
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )
    # the synced_to property scans all players of the provider
    _players_mock(player).iter_protocols.return_value = []
    provider = cast("MagicMock", player.provider)
    provider.get_protocol = lambda pid: player.mass.players.get_protocol(pid)
    player._attr_group_members = []
    player._attr_playback_state = PlaybackState.IDLE
    player.stream = None
    return player


def _make_playing_leader(player_id: str = "leader") -> AirPlayPlayer:
    """Create an AirPlayPlayer that looks like the playing leader of a live session."""
    leader = _make_idle_player(player_id)
    leader._attr_playback_state = PlaybackState.PLAYING
    stream = MagicMock()
    stream.running = True
    stream.session = MagicMock(parked=False)
    leader.stream = stream
    return leader


def _players_mock(player: AirPlayPlayer) -> MagicMock:
    """Return the mocked players controller of the given player."""
    return cast("MagicMock", player.mass.players)


def _attach_running_session(player: AirPlayPlayer, sync_clients: list[AirPlayPlayer]) -> None:
    """Attach a mock running stream whose session carries the given members."""
    stream = MagicMock()
    stream.running = True
    stream.session = MagicMock(parked=False)
    stream.session.sync_clients = sync_clients
    player.stream = stream


_NO_DELAYS = "music_assistant.providers.airplay.player.AIRPLAY_REJOIN_ATTEMPT_DELAYS"


@pytest.mark.asyncio
async def test_rejoin_succeeds_on_first_attempt() -> None:
    """A re-join attempt joins the player back to the playing leader's session."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)

    async def set_members(
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        assert player_ids_to_add == [player.protocol_id]
        assert player_ids_to_remove is None
        _attach_running_session(player, [leader, player])

    leader.set_members = AsyncMock(side_effect=set_members)  # type: ignore[method-assign]

    with patch(_NO_DELAYS, (0, 0, 0)):
        await player._group_rejoin_attempts(["leader"])

    assert leader.set_members.await_count == 1


@pytest.mark.asyncio
async def test_rejoin_retries_after_failure_then_succeeds() -> None:
    """A failed attempt (device still unreachable) is retried with backoff."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    attempts: list[int] = []

    async def set_members(
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        assert player_ids_to_add == [player.protocol_id]
        assert player_ids_to_remove is None
        attempts.append(1)
        if len(attempts) == 1:
            raise PlayerCommandFailed("device unreachable")
        _attach_running_session(player, [leader, player])

    leader.set_members = AsyncMock(side_effect=set_members)  # type: ignore[method-assign]

    with patch(_NO_DELAYS, (0, 0, 0)):
        await player._group_rejoin_attempts(["leader"])

    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_rejoin_gives_up_after_all_attempts() -> None:
    """Without a playing group to re-join, the attempts run out and stop cleanly."""
    player = _make_idle_player()
    players_mock = _players_mock(player)
    players_mock.get_protocol.return_value = None

    with patch(_NO_DELAYS, (0, 0, 0)):
        await player._group_rejoin_attempts(["leader"])

    # every attempt tried (and failed) to resolve a re-join target
    assert players_mock.get_protocol.call_count == 3


@pytest.mark.asyncio
async def test_rejoin_aborts_when_player_used_meanwhile() -> None:
    """A player that was grouped or repurposed meanwhile is left alone."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    leader.set_members = AsyncMock()  # type: ignore[method-assign]
    # the user started something else on the player during the backoff
    stream = MagicMock()
    stream.running = True
    player.stream = stream

    with patch(_NO_DELAYS, (0, 0, 0)):
        await player._group_rejoin_attempts(["leader"])

    leader.set_members.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejoin_undoes_dangling_membership() -> None:
    """A join that yields no running stream is rolled back before the next attempt."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    # the join "succeeds" but the late-join failed internally: no stream appears
    leader.set_members = AsyncMock()  # type: ignore[method-assign]

    with patch(_NO_DELAYS, (0, 0, 0)):
        await player._group_rejoin_attempts(["leader"])

    # every attempt joined and rolled its dangling membership back
    joins = [c for c in leader.set_members.await_args_list if c.kwargs.get("player_ids_to_add")]
    undos = [c for c in leader.set_members.await_args_list if c.kwargs.get("player_ids_to_remove")]
    assert len(joins) == 3
    assert len(undos) == 3


@pytest.mark.asyncio
async def test_rejoin_cancelled_when_player_unavailable() -> None:
    """An offline player abandons the re-join right away instead of attempting."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    leader.set_members = AsyncMock()  # type: ignore[method-assign]
    player._attr_available = False

    # the later long delays prove the loop returns on the first pass
    with patch(_NO_DELAYS, (0, 60, 60)):
        await asyncio.wait_for(player._group_rejoin_attempts(["leader"]), timeout=5)

    leader.set_members.assert_not_awaited()
    players_mock.get_protocol.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("switched_off", [False, True])
async def test_rejoin_gives_up_when_player_switched_off(switched_off: bool) -> None:
    """
    A player switched off at its power control after the schedule is not re-joined.

    Its protocol still reads available: a device without power says no goodbye.
    """
    player = _make_idle_player()
    leader = _make_playing_leader()
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)

    async def set_members(
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        assert player_ids_to_add == [player.protocol_id]
        assert player_ids_to_remove is None
        _attach_running_session(player, [leader, player])

    leader.set_members = AsyncMock(side_effect=set_members)  # type: ignore[method-assign]
    visible_player = MagicMock(offline_by_power_control=False)
    player._player = visible_player
    cast("MagicMock", player.mass).create_task = lambda coro: (
        asyncio.get_running_loop().create_task(coro)
    )

    # the later long delays prove the loop returns on the first pass
    with patch(_NO_DELAYS, (0, 60, 60)):
        player.schedule_group_rejoin(["leader"])
        rejoin_task = player._rejoin_task
        assert rejoin_task is not None
        visible_player.offline_by_power_control = switched_off
        await asyncio.wait_for(rejoin_task, timeout=5)

    assert leader.set_members.await_count == (0 if switched_off else 1)


@pytest.mark.asyncio
async def test_rejoin_aborts_when_synced_into_foreign_group() -> None:
    """A player the user grouped elsewhere meanwhile is left alone."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    foreign_leader = MagicMock()
    foreign_leader.protocol_id = "other"
    foreign_leader.group_members = ["other", player.protocol_id]
    # the player reports it is now synced to a leader outside the original group
    _players_mock(player).iter_protocols.return_value = [foreign_leader]
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    leader.set_members = AsyncMock()  # type: ignore[method-assign]

    with patch(_NO_DELAYS, (0, 60, 60)):
        await asyncio.wait_for(player._group_rejoin_attempts(["leader"]), timeout=5)

    leader.set_members.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_announcement_that_comes_early_counts() -> None:
    """A device that announces itself too soon after an attempt is tried later on."""
    player = _make_idle_player()

    with patch(_NO_DELAYS, (0.01,)):
        attempt = asyncio.create_task(player._wait_rejoin_attempt(1, "group"))
        await asyncio.sleep(0)
        player._announced.set()

        assert await asyncio.wait_for(attempt, 1)

    assert not player._announced.is_set()


@pytest.mark.parametrize(
    ("state", "counted_in"),
    [
        ({}, True),
        ({"active_group": "group"}, True),
        ({"active_group": "other_group"}, False),
        ({"synced_to": "member"}, True),
        ({"synced_to": "other"}, False),
        ({"player_id": "other"}, False),
    ],
    ids=str,
)
def test_belongs_to_a_group_it_is_not_taken_out_of(state: dict[str, Any], counted_in: bool) -> None:
    """A player that its group does not count in, or that is grouped elsewhere, is out of it."""
    player = _make_idle_player()
    values = {"player_id": "lost", "active_group": None, "synced_to": None} | state
    group = MagicMock()
    group.own_protocol.counts_in = lambda player_id: player_id in ("lost", "member")
    _players_mock(player).get_player = {"group": group}.get

    with patch.object(AirPlayPlayer, "player", MagicMock(**values)):
        assert player._group_counting_in("group") is (group if counted_in else None)


@pytest.mark.asyncio
async def test_rejoins_the_group_it_fell_out_of_until_it_is_done() -> None:
    """A player brings itself back to the group player it fell out of, and to no other one."""
    player = _make_idle_player()
    _players_mock(player).get_player.return_value = None
    cast("MagicMock", player.mass).create_task = lambda coro: (
        asyncio.get_running_loop().create_task(coro)
    )
    assert not player.rejoins_group("group")

    with patch(_NO_DELAYS, (0,)):
        player.schedule_group_rejoin(["leader"], "group")
        assert player.rejoins_group("group")
        assert not player.rejoins_group("other_group")
        # the group is gone
        assert player._rejoin_task is not None
        await player._rejoin_task

    assert not player.rejoins_group("group")


def test_resolve_rejoin_target_finds_promoted_sibling() -> None:
    """When the old leader is gone, a promoted (now leading) sibling is the target."""
    player = _make_idle_player()
    sibling = _make_playing_leader("sibling")
    sibling._attr_group_members = ["sibling", "other_member"]
    _players_mock(player).get_protocol.side_effect = lambda player_id: {"sibling": sibling}.get(
        player_id
    )

    assert player._resolve_rejoin_target(["old_leader", "sibling"]) is sibling


def test_resolve_rejoin_target_skips_candidate_in_foreign_group() -> None:
    """A candidate absorbed into another group is never followed there."""
    player = _make_idle_player()
    foreign_leader = _make_playing_leader("foreign")
    foreign_leader._attr_group_members = ["foreign", "old_leader"]
    old_leader = _make_playing_leader("old_leader")
    # the old leader reports it is now synced to the foreign leader
    _players_mock(old_leader).iter_protocols.return_value = [foreign_leader]
    _players_mock(player).get_protocol.side_effect = lambda player_id: {
        "old_leader": old_leader,
        "foreign": foreign_leader,
    }.get(player_id)

    assert player._resolve_rejoin_target(["old_leader"]) is None


@pytest.mark.parametrize(
    ("playback_state", "stream_running", "available", "expected"),
    [
        (PlaybackState.PLAYING, True, True, True),
        # a parked (paused) session has no live timeline to late-join
        (PlaybackState.PAUSED, True, True, False),
        (PlaybackState.IDLE, False, True, False),
        # target device itself dropped off the network
        (PlaybackState.PLAYING, True, False, False),
    ],
)
def test_resolve_rejoin_target_requires_playing_session(
    playback_state: PlaybackState, stream_running: bool, available: bool, expected: bool
) -> None:
    """Only an available target with an actively playing session is accepted."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    leader._attr_playback_state = playback_state
    cast("MagicMock", leader.stream).running = stream_running
    leader._attr_available = available
    _players_mock(player).get_protocol.side_effect = lambda player_id: {"leader": leader}.get(
        player_id
    )

    target = player._resolve_rejoin_target(["leader"])
    assert (target is leader) is expected


@pytest.mark.asyncio
async def test_rejoin_heals_session_when_membership_survived() -> None:
    """A player still holding sync membership (static group) heals the session only."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    # the sync membership survived the stream loss: the player is still listed
    # as a member of (and synced to) the leader
    leader._attr_group_members = ["leader", player.protocol_id]
    _players_mock(player).iter_protocols.return_value = [leader]
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    leader.set_members = AsyncMock()  # type: ignore[method-assign]
    session = cast("MagicMock", leader.stream).session

    async def add_client(joiner: AirPlayPlayer) -> None:
        assert joiner is player
        _attach_running_session(player, [leader, player])

    session.add_client = AsyncMock(side_effect=add_client)

    with patch(_NO_DELAYS, (0,)):
        await player._group_rejoin_attempts(["leader"])

    session.add_client.assert_awaited_once()
    leader.set_members.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejoin_heal_of_a_set_stops_at_a_speaker_that_cannot_join() -> None:
    """A set whose first speaker cannot join the session does not start its other speakers."""
    player = _make_idle_player()
    speaker = _make_idle_player("speaker")
    leader = _make_playing_leader()
    leader._attr_group_members = ["leader", player.protocol_id]
    _players_mock(player).iter_protocols.return_value = [leader]
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    leader.set_members = AsyncMock()  # type: ignore[method-assign]
    session = cast("MagicMock", leader.stream).session
    session.sync_clients = [leader]
    # the late-join of the first speaker fails internally: it never enters the session
    session.add_client = AsyncMock()

    with (
        patch(_NO_DELAYS, (0,)),
        patch.object(
            AirPlayPlayer, "endpoints", new_callable=PropertyMock, return_value=[player, speaker]
        ),
    ):
        await player._group_rejoin_attempts(["leader"])

    session.add_client.assert_awaited_once_with(player)
    leader.set_members.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejoin_session_heal_failure_keeps_membership() -> None:
    """A failed session heal never touches the (configured) group membership."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    leader._attr_group_members = ["leader", player.protocol_id]
    _players_mock(player).iter_protocols.return_value = [leader]
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    leader.set_members = AsyncMock()  # type: ignore[method-assign]
    session = cast("MagicMock", leader.stream).session
    # the late-join fails internally: no stream appears on the player
    session.add_client = AsyncMock()

    with patch(_NO_DELAYS, (0,)):
        await player._group_rejoin_attempts(["leader"])

    session.add_client.assert_awaited_once()
    leader.set_members.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejoin_stays_cancellable_after_failed_attempt() -> None:
    """A user action still cancels the retry loop after a join cleared the schedule."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    players_mock = _players_mock(player)
    players_mock.get_protocol.side_effect = lambda player_id: {"leader": leader}.get(player_id)
    joins: list[int] = []

    async def set_members(
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        assert player_ids_to_add == [player.protocol_id]
        assert player_ids_to_remove is None
        joins.append(1)
        # the join flows through the session start paths, which clear stale
        # re-join schedules on the joining player
        player.cancel_group_rejoin()
        raise PlayerCommandFailed("device unreachable")

    leader.set_members = AsyncMock(side_effect=set_members)  # type: ignore[method-assign]
    cast("MagicMock", player.mass).create_task = lambda coro: (
        asyncio.get_running_loop().create_task(coro)
    )

    with patch(_NO_DELAYS, (0, 60)):
        player.schedule_group_rejoin(["leader"])
        rejoin_task = player._rejoin_task
        assert rejoin_task is not None
        # let the first attempt run, fail and park in the next backoff
        for _ in range(50):
            if joins:
                break
            await asyncio.sleep(0)
        assert joins == [1]
        # the schedule survived its own join's cancel call
        assert player._rejoin_task is rejoin_task
        # the user stops the player during the backoff: the loop must die
        player.cancel_group_rejoin()
        with contextlib.suppress(asyncio.CancelledError):
            await rejoin_task
        assert rejoin_task.cancelled()
        assert joins == [1]


@pytest.mark.asyncio
async def test_schedule_and_cancel_group_rejoin() -> None:
    """Scheduling replaces a pending task and cancelling stops it."""
    player = _make_idle_player()
    _players_mock(player).get_protocol.return_value = None
    cast("MagicMock", player.mass).create_task = lambda coro: (
        asyncio.get_running_loop().create_task(coro)
    )

    with patch(_NO_DELAYS, (60, 60, 60)):
        player.schedule_group_rejoin(["leader"])
        first_task = player._rejoin_task
        assert first_task is not None
        # a second death replaces the pending schedule
        player.schedule_group_rejoin(["leader"])
        second_task = player._rejoin_task
        assert second_task is not None
        assert second_task is not first_task
        await asyncio.sleep(0)
        assert first_task.cancelled()
        # any deliberate use of the player cancels the pending re-join
        player.cancel_group_rejoin()
        assert player._rejoin_task is None
        await asyncio.sleep(0)
        assert second_task.cancelled()


@pytest.mark.asyncio
async def test_rejoin_attempts_wait_for_what_comes_first() -> None:
    """The first attempt is made after the given task, and not at all once cancelled meanwhile."""
    player = _make_idle_player()
    leader = _make_playing_leader()
    _players_mock(player).get_protocol.side_effect = lambda player_id: {"leader": leader}.get(
        player_id
    )
    leader.set_members = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda **_kwargs: _attach_running_session(player, [leader, player])
    )
    cast("MagicMock", player.mass).create_task = lambda coro: (
        asyncio.get_running_loop().create_task(coro)
    )
    first = asyncio.Event()

    async def _comes_first() -> None:
        await first.wait()

    with patch(_NO_DELAYS, (0, 60, 60)):
        handover = asyncio.get_running_loop().create_task(_comes_first())
        player.schedule_group_rejoin(["leader"], after=handover)
        await asyncio.sleep(0.01)
        leader.set_members.assert_not_awaited()
        player.cancel_group_rejoin()
        await asyncio.sleep(0.01)
        assert not handover.done()

        player.schedule_group_rejoin(["leader"], after=handover)
        rejoin_task = player._rejoin_task
        assert rejoin_task is not None
        first.set()
        await asyncio.wait_for(rejoin_task, timeout=5)

    leader.set_members.assert_awaited_once_with(player_ids_to_add=[player.protocol_id])


@pytest.mark.asyncio
@pytest.mark.parametrize("switched_off", [False, True])
async def test_no_rejoin_scheduled_for_player_switched_off(switched_off: bool) -> None:
    """A player switched off at its power control gets no re-join scheduled."""
    player = _make_idle_player()
    _players_mock(player).get_protocol.return_value = None
    player._player = MagicMock(offline_by_power_control=switched_off)
    cast("MagicMock", player.mass).create_task = lambda coro: (
        asyncio.get_running_loop().create_task(coro)
    )

    with patch(_NO_DELAYS, (60, 60, 60)):
        player.schedule_group_rejoin(["leader"])

    rejoin_task = player._rejoin_task
    assert (rejoin_task is None) is switched_off
    assert cast("MagicMock", player.logger).info.called is not switched_off
    player.cancel_group_rejoin()


@pytest.mark.asyncio
async def test_stop_cancels_pending_rejoin() -> None:
    """An explicit stop command on the player drops the pending re-join."""
    player = _make_idle_player()
    _players_mock(player).get_protocol.return_value = None
    cast("MagicMock", player.mass).create_task = lambda coro: (
        asyncio.get_running_loop().create_task(coro)
    )

    with (
        patch(_NO_DELAYS, (60,)),
        patch.object(AirPlayPlayer, "update_state"),
    ):
        player.schedule_group_rejoin(["leader"])
        rejoin_task = player._rejoin_task
        assert rejoin_task is not None
        await player.stop()
        assert player._rejoin_task is None
        await asyncio.sleep(0)
        assert rejoin_task.cancelled()


# --- Group membership and the leader's stream session ---


@pytest.mark.asyncio
async def test_set_members_adds_the_child_to_the_running_session() -> None:
    """A member joining a leader with a live session is added to that session."""
    leader = _make_playing_leader()
    child = _make_idle_player("child")
    _attach_running_session(leader, [leader])
    session = cast("MagicMock", leader.stream).session
    session.add_client = AsyncMock()
    _players_mock(leader).get_protocol.side_effect = lambda player_id: {"child": child}.get(
        player_id
    )

    await leader.set_members(player_ids_to_add=["child"])

    session.add_client.assert_awaited_once_with(child)
    assert leader.group_members == ["leader", "child"]


def test_live_session_members_reports_who_the_session_actually_feeds() -> None:
    """Group membership outlives the session, so only the session itself can answer."""
    leader = _make_playing_leader()
    leader._attr_group_members = ["leader", "child"]
    # the session dropped the child (e.g. its receiver never answered our clock)
    _attach_running_session(leader, [leader])

    assert leader.live_session_members == ["leader"]

    # no session means nobody is being rendered with, whatever the group says
    stream = cast("MagicMock", leader.stream)
    stream.running = False
    assert leader.live_session_members == []
    stream.running = True
    stream.session = None
    assert leader.live_session_members == []
    leader.stream = None
    assert leader.live_session_members == []


def test_live_session_members_of_a_leader_that_lost_its_own_stream() -> None:
    """The session goes on with the members that are still fed, without the leader."""
    leader, playing, lost = (_make_idle_player(name) for name in ("leader", "playing", "lost"))
    session = MagicMock(sync_clients=[leader, playing, lost])
    leader.stream = MagicMock(running=False, session=session)
    playing.stream = MagicMock(running=True, session=session)
    lost.stream = MagicMock(running=False, session=session)

    assert leader.live_session_members == ["playing"]

    # once it left the session, what becomes of that session is none of its business
    session.sync_clients.remove(leader)
    assert leader.live_session_members == []


@pytest.mark.asyncio
async def test_a_leader_that_lost_its_own_stream_leaves_the_session_to_its_members() -> None:
    """The session drops the lost leader, so that it can join again later, and plays on."""
    leader = _make_idle_player("leader")
    leader._attr_group_members = ["leader", "child"]
    session = MagicMock(
        sync_clients=[leader, _make_idle_player("child")],
        remove_client=AsyncMock(),
        stop=AsyncMock(),
    )
    leader.stream = MagicMock(running=False, session=session)

    await leader.set_members(player_ids_to_remove=["leader"])

    session.remove_client.assert_awaited_once_with(leader, reason="leader removed from group")
    session.stop.assert_not_awaited()
    assert leader.group_members == []


@pytest.mark.asyncio
@pytest.mark.parametrize("leader_stream_running", [True, False], ids=["playing", "lost_stream"])
async def test_the_members_that_play_on_report_the_media_of_the_session_their_leader_left(
    leader_stream_running: bool,
) -> None:
    """Members without media, or with old media of their own, report what the session plays."""
    leader = _make_playing_leader()
    member_b, member_c = _make_idle_player("b"), _make_idle_player("c")
    member_c._attr_current_media = PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK)
    _players_mock(leader).get_protocol.side_effect = {"b": member_b, "c": member_c}.get
    leader._attr_group_members = ["leader", "b", "c"]
    _attach_running_session(leader, [leader, member_b, member_c])
    stream = cast("MagicMock", leader.stream)
    stream.running = leader_stream_running
    stream.session.remove_client = AsyncMock()
    radio = PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO)
    stream.session.media = radio
    # a leader without a stream can have dropped its own media (a power off report)
    leader._attr_current_media = radio if leader_stream_running else None

    await leader.set_members(player_ids_to_remove=["leader"])

    stream.session.remove_client.assert_awaited_once_with(
        leader, reason="leader removed from group"
    )
    assert [member_b.current_media, member_c.current_media] == [radio, radio]
    assert leader.group_members == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("player_ids_to_remove", "with_session"),
    [(["leader", "b"], True), (["leader"], False)],
    ids=["whole_group", "no_session"],
)
async def test_a_member_keeps_its_media_when_no_session_plays_on_for_it(
    player_ids_to_remove: list[str], with_session: bool
) -> None:
    """A leader that removes its whole group, or that has no session, gives its members no media."""
    leader = _make_playing_leader()
    member = _make_idle_player("b")
    own_media = PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK)
    member._attr_current_media = own_media
    _players_mock(leader).get_protocol.side_effect = {"b": member}.get
    leader._attr_group_members = ["leader", "b"]
    leader._attr_current_media = PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO)
    session = MagicMock(sync_clients=[leader, member], remove_client=AsyncMock(), stop=AsyncMock())
    leader.stream = MagicMock(running=True, session=session) if with_session else None

    await leader.set_members(player_ids_to_remove=player_ids_to_remove)

    assert member.current_media is own_media
    session.remove_client.assert_not_awaited()
    assert session.stop.await_count == int(with_session)
    assert leader.group_members == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("active_output", "warns"),
    [
        # the player hands its audio to another of its protocols, so there is no session
        ("bridge_leader", True),
        # the leader itself renders (as an audio protocol, or as the native one)
        ("leader", False),
        ("native", False),
        (None, False),
    ],
)
async def test_set_members_warns_when_the_leader_has_no_session(
    caplog: pytest.LogCaptureFixture, active_output: str | None, warns: bool
) -> None:
    """A member joining a leader whose player renders through another protocol gets no audio."""
    leader = _make_idle_player("leader")
    leader.logger = logging.getLogger("test.airplay.player")
    child = _make_idle_player("child")
    _players_mock(leader).get_protocol.side_effect = lambda player_id: {"child": child}.get(
        player_id
    )
    _attach_to_player(leader).active_output_protocol = active_output

    with caplog.at_level(logging.WARNING):
        await leader.set_members(player_ids_to_add=["child"])

    assert leader.group_members == ["leader", "child"]
    assert ("no stream session to join" in caplog.text) is warns


def _attach_live_stream(player: AirPlayPlayer, session: AirPlayStreamSession) -> MagicMock:
    """Attach a mock stream that is connected and fed by the given session."""
    stream = MagicMock()
    stream.running = True
    stream.connected = True
    stream.session = session
    stream.send_cli_command = AsyncMock(return_value=True)
    stream.stop = AsyncMock()
    player.stream = stream
    return stream


@pytest.mark.asyncio
async def test_play_after_ungrouping_a_parked_group_resumes_via_the_queue() -> None:
    """
    Breaking a parked group up leaves the remaining player alone with the park.

    Its binary is held at standby with nothing being fed, so the resume still has
    to re-anchor through the queue: ACTION=PLAY carries no anchor and would
    report playback over silence.
    """
    leader = _make_idle_player("leader")
    _attach_to_player(leader)
    child = _make_idle_player("child")
    session = AirPlayStreamSession(
        MagicMock(mass=leader.mass), [leader, child], AIRPLAY_PCM_FORMAT, MagicMock()
    )
    leader_stream = _attach_live_stream(leader, session)
    child_stream = _attach_live_stream(child, session)
    leader._attr_group_members = ["leader", "child"]
    players = _players_mock(leader)
    players.get_protocol.side_effect = lambda player_id: {"leader": leader, "child": child}.get(
        player_id
    )
    players.get_active_queue.return_value = MagicMock(queue_id="leader")
    resume_queue = AsyncMock()
    cast("MagicMock", leader.mass).player_queues.resume = resume_queue

    await leader.pause()
    await leader.set_members(player_ids_to_remove=["child"])
    leader_stream.send_cli_command.reset_mock()
    await leader.play()

    # the removal stops only the child; the leader keeps its parked session
    child_stream.stop.assert_awaited_once()
    leader_stream.stop.assert_not_awaited()
    assert leader.group_members == []
    assert session.sync_clients == [leader]
    assert session.parked is True
    resume_queue.assert_awaited_once_with("leader", fade_in=False)
    leader_stream.send_cli_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_leader_stepping_out_alone_keeps_the_session_for_the_others() -> None:
    """
    A leader that only removes itself hands the live session to the members left behind.

    The leader is not asked to take the others with it, so tearing the session
    down here would cut off members that are still supposed to be playing.
    """
    leader = _make_idle_player("leader")
    child = _make_idle_player("child")
    session = AirPlayStreamSession(
        MagicMock(mass=leader.mass), [leader, child], AIRPLAY_PCM_FORMAT, MagicMock()
    )
    leader_stream = _attach_live_stream(leader, session)
    child_stream = _attach_live_stream(child, session)
    leader._attr_group_members = ["leader", "child"]
    leader._attr_playback_state = PlaybackState.PLAYING
    child._attr_playback_state = PlaybackState.PLAYING
    lookup = {"leader": leader, "child": child}
    for player in (leader, child):
        players = _players_mock(player)
        players.get_protocol.side_effect = lookup.get
        players.iter_protocols.return_value = [leader, child]

    await leader.set_members(player_ids_to_remove=["leader"])

    leader_stream.stop.assert_awaited_once()
    child_stream.stop.assert_not_awaited()
    assert session.sync_clients == [child]
    assert leader.group_members == []
    # nothing claims the remaining member anymore: its caller picks the new leader
    assert child.synced_to is None


@pytest.mark.asyncio
async def test_ungroup_on_a_sync_leader_dissolves_the_whole_group() -> None:
    """
    Ungrouping a sync leader must release its members, not just the leader itself.

    A leader lists itself in group_members, so the default ungroup asks to remove
    the leader AND every member in one call.
    """
    leader = _make_idle_player("leader")
    child = _make_idle_player("child")
    session = AirPlayStreamSession(
        MagicMock(mass=leader.mass), [leader, child], AIRPLAY_PCM_FORMAT, MagicMock()
    )
    leader_stream = _attach_live_stream(leader, session)
    child_stream = _attach_live_stream(child, session)
    leader._attr_group_members = ["leader", "child"]
    leader._attr_playback_state = PlaybackState.PLAYING
    child._attr_playback_state = PlaybackState.PLAYING
    lookup = {"leader": leader, "child": child}
    for player in (leader, child):
        players = _players_mock(player)
        players.get_protocol.side_effect = lookup.get
        players.iter_protocols.return_value = [leader, child]

    await leader.ungroup()

    assert leader.group_members == []
    leader_stream.stop.assert_awaited_once()
    child_stream.stop.assert_awaited_once()
    assert session.sync_clients == []


# --- Device password ---


def _set_password_discovery(
    player: AirPlayPlayer,
    *,
    flags: str = "0x0",
    pw: str = "",
    password: str | None = None,
    paired: bool = False,
) -> None:
    """
    Attach an AirPlay 2 + RAOP device announcing password protection.

    :param flags: The _airplay service sf/flags bitmask (0x80 marks a password).
    :param pw: The legacy ``pw`` boolean published by the _raop service.
    :param password: The device password stored in the player config, if any.
    :param paired: Whether AirPlay 2 pairing credentials are stored for the device.
    """
    airplay_info = MagicMock()
    airplay_info.decoded_properties = {"features": AP2_FEATURES, "flags": flags}
    airplay_info.properties = {b"flags": flags.encode()}
    player.airplay_discovery_info = airplay_info
    raop_info = MagicMock()
    raop_info.decoded_properties = {"pw": pw} if pw else {}
    raop_info.properties = {}
    player.raop_discovery_info = raop_info
    _configure_player(player, {CONF_PASSWORD: password})
    credentials = {CONF_AIRPLAY_CREDENTIALS: "a" * 192} if paired else {}
    player.get_setup_value = (  # type: ignore[method-assign]
        lambda key, default=None: credentials.get(key, default)
    )


@pytest.mark.asyncio
async def test_password_entry_is_never_offered_in_the_settings(
    airplay_player: AirPlayPlayer,
) -> None:
    """The password is storage only: the setup flow is the sole way to enter it."""
    _set_password_discovery(airplay_player, flags="0x80")
    assert airplay_player.password_required is True

    entries = await airplay_player.get_config_entries()
    entry = next(entry for entry in entries if entry.key == CONF_PASSWORD)
    assert entry.hidden is True


@pytest.mark.parametrize(
    ("flags", "pw"),
    [
        # AirPlay 2 announces password protection through the flags bit...
        ("0x80", ""),
        # ...a legacy RAOP receiver through the classic pw boolean
        ("0x0", "true"),
    ],
)
def test_announced_password_without_one_stored_needs_setup(
    airplay_player: AirPlayPlayer, flags: str, pw: str
) -> None:
    """A device that asks for a password it never got must be set up first."""
    _set_password_discovery(airplay_player, flags=flags, pw=pw)

    assert airplay_player.password_required is True
    assert airplay_player.needs_setup is True
    assert airplay_player.setup_reason == "password_required"


def test_apple_tv_without_a_password_does_not_need_setup(airplay_player: AirPlayPlayer) -> None:
    """An Apple TV that announces no password must not be sent into setup."""
    # flags as published by tvOS with "Require Password" off
    _set_password_discovery(airplay_player, flags="0x644", paired=True)
    airplay_player.device_info.manufacturer = "Apple"
    airplay_player.device_info.model = "Apple TV 4K Gen2"

    assert airplay_player.password_required is False
    assert airplay_player.needs_setup is False


def test_apple_tv_with_a_password_set_needs_setup(airplay_player: AirPlayPlayer) -> None:
    """An Apple TV announces its password through the same bit as every other receiver."""
    # the same device with "Require Password" on: the password bit replaces the pairing bit
    _set_password_discovery(airplay_player, flags="0x4c4")
    airplay_player.device_info.manufacturer = "Apple"
    airplay_player.device_info.model = "Apple TV 4K Gen2"

    assert airplay_player.password_required is True
    assert airplay_player.needs_setup is True
    assert airplay_player.setup_reason == "password_required"


def test_silent_primary_bit_is_not_a_password_announcement(airplay_player: AirPlayPlayer) -> None:
    """The SilentPrimary flags bit says nothing about a password and must not force setup."""
    _set_password_discovery(airplay_player, flags="0x1644", paired=True)

    assert airplay_player.password_required is False
    assert airplay_player.needs_setup is False


@pytest.mark.parametrize(
    ("flags", "pw", "paired"),
    [
        # AirPlay 2 collects the password as part of pairing, so it ends up with both
        ("0x80", "", True),
        # a legacy RAOP receiver has no pairing at all: the password is enough
        ("0x0", "true", False),
    ],
)
def test_stored_password_clears_the_setup_requirement(
    airplay_player: AirPlayPlayer, flags: str, pw: str, paired: bool
) -> None:
    """Once the password is stored the player is ready to use again."""
    _set_password_discovery(airplay_player, flags=flags, pw=pw, password="hunter2", paired=paired)

    assert airplay_player.needs_setup is False
    assert airplay_player.setup_reason is None


def test_rejected_password_marker_forces_setup(airplay_player: AirPlayPlayer) -> None:
    """A password the device rejected sends an otherwise ready player back into setup."""
    # the migration case: a paired device that gained password protection later
    _set_password_discovery(airplay_player, flags="0x80", password="wrong", paired=True)
    ready_before = airplay_player.needs_setup

    airplay_player.set_password_invalid(True)

    assert ready_before is False
    assert airplay_player.password_invalid is True
    assert airplay_player.needs_setup is True
    assert airplay_player.setup_reason == "password_required"


def test_rejected_password_marker_survives_a_restart(airplay_player: AirPlayPlayer) -> None:
    """The marker is persisted as a raw player config value, not just in memory."""
    _set_password_discovery(airplay_player, flags="0x80", password="wrong", paired=True)

    airplay_player.set_password_invalid(True)

    airplay_player.mass.config.set_protocol_value.assert_called_once_with(  # type: ignore[attr-defined]
        "test_player", CONF_PASSWORD_INVALID, True
    )


def test_clearing_the_marker_only_writes_when_it_was_set(airplay_player: AirPlayPlayer) -> None:
    """Every successful connect clears the marker, but must not write the config."""
    _set_password_discovery(airplay_player, flags="0x80", password="hunter2", paired=True)
    set_raw = airplay_player.mass.config.set_protocol_value

    airplay_player.set_password_invalid(False)
    set_raw.assert_not_called()  # type: ignore[attr-defined]

    airplay_player.set_password_invalid(True)
    assert airplay_player.needs_setup is True
    airplay_player.set_password_invalid(False)

    assert airplay_player.password_invalid is False
    assert airplay_player.needs_setup is False


def test_pin_pairing_keeps_its_own_setup_reason(airplay_player: AirPlayPlayer) -> None:
    """A device that only needs PIN pairing is not reported as a password problem."""
    airplay_info = MagicMock()
    airplay_info.decoded_properties = {"features": AP2_FEATURES}
    airplay_info.properties = {b"flags": b"0x8"}
    airplay_player.airplay_discovery_info = airplay_info
    airplay_player.get_setup_value = lambda key, default=None: default  # type: ignore[method-assign]  # noqa: ARG005

    assert airplay_player.needs_setup is True
    assert airplay_player.setup_reason == "pairing_required"


@pytest.mark.parametrize(
    ("buffer_depth", "depth_ms"), [(0, 1000), (1500, 1500)], ids=["automatic", "set"]
)
def test_automatic_buffer_depth_is_that_of_the_device_family(
    airplay_player: AirPlayPlayer, buffer_depth: int, depth_ms: int
) -> None:
    """A device whose family needs a deeper buffer gets it, unless a depth is set."""
    _configure_player(airplay_player, {CONF_BUFFER_DEPTH: buffer_depth})
    assert airplay_player.buffer_depth_ms == buffer_depth

    with patch(
        "music_assistant.providers.airplay.helpers.AIRPLAY_BUFFER_DEPTH_DEFAULTS",
        (("*", "*", "*", 1000),),
    ):
        assert airplay_player.buffer_depth_ms == depth_ms


@pytest.mark.parametrize(
    ("buffer_depth", "proposed_depth"),
    [
        # Automatic queues the 600 ms of the binary
        (0, 750),
        (1000, 1500),
        # nothing is deeper than the deepest depth
        (3000, None),
    ],
)
async def test_troubleshoot_problems_propose_a_deeper_buffer(
    airplay_player: AirPlayPlayer, buffer_depth: int, proposed_depth: int | None
) -> None:
    """A speaker offers its delay for the user to set, and the next deeper buffer when there is one."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(
        airplay_player,
        {CONF_STREAMING_MODE: STREAMING_MODE_AUTO, CONF_BUFFER_DEPTH: buffer_depth},
    )

    problems = await airplay_player.get_troubleshoot_problems()

    deeper = (
        [TroubleshootProblem("silent_while_playing", settings={CONF_BUFFER_DEPTH: proposed_depth})]
        if proposed_depth is not None
        else []
    )
    assert problems == [
        TroubleshootProblem(PROBLEM_OUT_OF_SYNC, settings={CONF_SYNC_ADJUST: None}),
        *deeper,
    ]


async def test_troubleshoot_problems_leave_out_the_buffer_on_raop(
    airplay_player: AirPlayPlayer,
) -> None:
    """The buffer depth does not apply to a speaker that streams RAOP, so it is not offered."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_RAOP})

    problems = await airplay_player.get_troubleshoot_problems()

    assert [problem.id for problem in problems] == [PROBLEM_OUT_OF_SYNC]


@pytest.mark.parametrize("streaming_mode", [STREAMING_MODE_AUTO, STREAMING_MODE_RAOP])
async def test_troubleshoot_problems_offer_the_streaming_mode_after_a_clock_stall(
    airplay_player: AirPlayPlayer, streaming_mode: str
) -> None:
    """A speaker that did not follow the clock is offered the streaming mode, not the buffer."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(airplay_player, {CONF_STREAMING_MODE: streaming_mode})
    airplay_player.ptp_clock_stalled_mode = streaming_mode

    problems = await airplay_player.get_troubleshoot_problems()

    assert problems == [
        TroubleshootProblem(PROBLEM_OUT_OF_SYNC, settings={CONF_SYNC_ADJUST: None}),
        TroubleshootProblem("ptp_clock_stalled", settings={CONF_STREAMING_MODE: None}),
    ]


async def test_troubleshoot_problems_forget_a_clock_stall_in_another_streaming_mode(
    airplay_player: AirPlayPlayer,
) -> None:
    """A clock stall in a streaming mode the speaker no longer has offers the buffer again."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(
        airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AP2_NTP, CONF_BUFFER_DEPTH: 0}
    )
    airplay_player.ptp_clock_stalled_mode = STREAMING_MODE_AUTO

    problems = await airplay_player.get_troubleshoot_problems()

    assert [problem.id for problem in problems] == [PROBLEM_OUT_OF_SYNC, "silent_while_playing"]


async def test_troubleshoot_problems_offer_the_streaming_mode_after_a_clock_stall_of_a_speaker(
    airplay_player: AirPlayPlayer,
) -> None:
    """A set is offered the streaming mode when one of its speakers did not follow the clock."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    speaker = MagicMock(
        ptp_clock_stalled_mode=STREAMING_MODE_AUTO, streaming_mode=STREAMING_MODE_AUTO
    )

    with patch.object(
        AirPlayPlayer, "endpoints", new_callable=PropertyMock, return_value=[speaker]
    ):
        problems = await airplay_player.get_troubleshoot_problems()

    assert [problem.id for problem in problems] == [PROBLEM_OUT_OF_SYNC, "ptp_clock_stalled"]


async def test_troubleshoot_problems_leave_out_a_clock_stall_of_an_apple_tv_that_is_not_heard(
    airplay_player: AirPlayPlayer,
) -> None:
    """The Apple TV of a home theater set is not heard, so its own clock stall offers nothing."""
    _set_discovery_info(airplay_player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(
        airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO, CONF_BUFFER_DEPTH: 0}
    )
    airplay_player.ptp_clock_stalled_mode = STREAMING_MODE_AUTO
    speaker = MagicMock(ptp_clock_stalled_mode=None, streaming_mode=STREAMING_MODE_AUTO)

    with patch.object(
        AirPlayPlayer, "endpoints", new_callable=PropertyMock, return_value=[speaker]
    ):
        problems = await airplay_player.get_troubleshoot_problems()

    assert [problem.id for problem in problems] == [PROBLEM_OUT_OF_SYNC, "silent_while_playing"]


async def test_troubleshoot_problems_leave_out_the_streaming_mode_without_another_mode(
    airplay_player: AirPlayPlayer,
) -> None:
    """A speaker that only speaks RAOP has no other streaming mode to offer after a clock stall."""
    _set_discovery_info(airplay_player, raop=True, airplay=False)
    _configure_player(airplay_player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    airplay_player.ptp_clock_stalled_mode = STREAMING_MODE_AUTO

    problems = await airplay_player.get_troubleshoot_problems()

    assert [problem.id for problem in problems] == [PROBLEM_OUT_OF_SYNC]


async def test_live_source_resync_goes_to_the_stream_session(
    airplay_player: AirPlayPlayer,
) -> None:
    """A live source re-sync is handed to the playing session, in milliseconds."""
    session = MagicMock(resync_live=AsyncMock(return_value=True))
    airplay_player.stream = MagicMock(running=True, session=session)

    await airplay_player.resync_live_source(lambda: 62.15)

    session.resync_live.assert_awaited_once_with(62_150)


async def test_a_live_source_resync_that_cannot_recover_stops_the_player(
    airplay_player: AirPlayPlayer,
) -> None:
    """A player left silent by a failed re-sync is stopped rather than shown as playing."""
    session = MagicMock(
        resync_live=AsyncMock(side_effect=PlayerCommandFailed("flush was not acknowledged")),
        stop=AsyncMock(),
    )
    airplay_player.stream = MagicMock(running=True, session=session)

    with patch.object(airplay_player, "_stop_locked", new_callable=AsyncMock) as stop:
        await airplay_player.resync_live_source(lambda: 10.0)

    stop.assert_awaited_once()


async def test_a_live_source_resync_waits_for_the_player_lock(
    airplay_player: AirPlayPlayer,
) -> None:
    """A re-sync does not reshape the session while play_media or a stop holds the player."""
    session = MagicMock(resync_live=AsyncMock(return_value=True))
    airplay_player.stream = MagicMock(running=True, session=session)

    async with airplay_player._lock:
        resync = asyncio.create_task(airplay_player.resync_live_source(lambda: 10.0))
        await asyncio.sleep(0)
        session.resync_live.assert_not_awaited()
    await resync
    session.resync_live.assert_awaited_once()


async def test_a_live_source_that_stopped_playing_is_not_resynced(
    airplay_player: AirPlayPlayer,
) -> None:
    """A source that paused while the re-sync waited for the lock is left alone."""
    session = MagicMock(resync_live=AsyncMock(return_value=True))
    airplay_player.stream = MagicMock(running=True, session=session)

    await airplay_player.resync_live_source(lambda: None)

    session.resync_live.assert_not_awaited()


async def test_a_failed_resync_leaves_media_started_meanwhile_alone(
    airplay_player: AirPlayPlayer,
) -> None:
    """A failed re-sync does not stop a session that moved on to other media."""
    session = MagicMock()

    async def _failed_after_a_replace(_position_ms: int) -> bool:
        session.media = MagicMock()
        raise PlayerCommandFailed("flush was not acknowledged")

    session.resync_live = AsyncMock(side_effect=_failed_after_a_replace)
    airplay_player.stream = MagicMock(running=True, session=session)

    with patch.object(airplay_player, "_stop_locked", new_callable=AsyncMock) as stop:
        await airplay_player.resync_live_source(lambda: 10.0)

    stop.assert_not_awaited()


async def test_live_source_resync_without_a_session_cannot_run(
    airplay_player: AirPlayPlayer,
) -> None:
    """Without a playing session there is nothing to re-sync."""
    await airplay_player.resync_live_source(lambda: 10.0)


async def test_a_live_source_resync_leaves_media_started_while_it_waited_alone(
    airplay_player: AirPlayPlayer,
) -> None:
    """Another source started while the re-sync waited for the player lock is not re-synced."""
    session = MagicMock(resync_live=AsyncMock())
    airplay_player.stream = MagicMock(running=True, session=session)

    async with airplay_player._lock:
        resync = asyncio.create_task(airplay_player.resync_live_source(lambda: 10.0))
        await asyncio.sleep(0)
        session.media = MagicMock()
    await resync

    session.resync_live.assert_not_awaited()
