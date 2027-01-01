"""
Tests for the format the Sendspin bridge of an AirPlay player plays.

The role of the bridge lists the PCM formats the cliairplay process of its player takes, as
they are at each session, and plays the one Sendspin selects. The bridge feeds all of its
devices that format: it spawns their processes in it, keeps a process only while it plays it,
and places the audio in frames of it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from aiosendspin.models.player import SupportedAudioFormat
from aiosendspin.models.types import AudioCodec
from aiosendspin.noise.keys import Identity
from aiosendspin.noise.trust_store import InMemoryServerPairingStore
from aiosendspin.server import SendspinServer
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.roles import AudioChunk
from aiosendspin.server.roles.player.types import PlayerRoleProtocol
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import CONF_PLAYBACK_QUALITY, PlaybackQuality
from music_assistant.providers.airplay.bridge_role import AirPlayBridgeRole
from music_assistant.providers.airplay.constants import (
    AIRPLAY_PCM_FORMAT,
    CONF_ENABLE_HIRES,
    CONF_STREAMING_MODE,
    STREAMING_MODE_AUTO,
)
from music_assistant.providers.airplay.player import AirPlayPlayer
from music_assistant.providers.airplay.sendspin_bridge import (
    MAX_DEVICE_BUFFER_SECONDS,
    SendspinAirPlayBridge,
    get_bridge_client_id,
)
from tests.providers.airplay.test_bridge_timed_clear import _expected, _Rig
from tests.providers.airplay.test_player import (
    ALAC_44100_16,
    ALAC_44100_24,
    ALAC_48000_24,
    AP2_FEATURES,
    _configure_player,
    _set_discovery_info,
    _stub_raw_config,
    _stub_volume_scaling,
)
from tests.providers.airplay.test_sendspin_bridge import (
    COLD_LEAD_MS,
    SENDSPIN_EPOCH_US,
    UNIX_NOW_S,
    _capture_tasks,
    _drain_queued_bytes,
    _make_anchor_stream,
    _make_bridge,
    _make_kept_stream,
    _settle_anchor,
    _transport,
    _written_stream,
)
from tests.providers.airplay.test_speaker import _home_theater, _stereo_pair
from tests.providers.squeezelite.test_bridge_role import _sendspin_player, _track

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

# the formats a receiver that lists both 24-bit rates takes, its default first
HIRES_44K, HIRES_48K = HIRES_FORMATS = [
    AudioFormat(content_type=ContentType.PCM_S32LE, sample_rate=sample_rate, bit_depth=24)
    for sample_rate in (44100, 48000)
]
AIRPLAY_STREAM = "music_assistant.providers.airplay.sendspin_bridge.AirPlayStream"
# a stereo frame at 24-bit, each sample in 32 bits as the binary takes it
HIRES_FRAME_BYTES = 8
HIRES_48K_BYTES_PER_SECOND = 48000 * HIRES_FRAME_BYTES


def _pcm(sample_rate: int, bit_depth: int) -> SendspinAudioFormat:
    """Return a stereo format as Sendspin names one."""
    return SendspinAudioFormat(sample_rate=sample_rate, bit_depth=bit_depth, channels=2)


def _listed(role: AirPlayBridgeRole) -> list[tuple[int, int]]:
    """Return the sample rate and bit depth of the formats a role lists."""
    return [(fmt.sample_rate, fmt.bit_depth) for fmt in role.get_supported_formats() or []]


def _plays(role: AirPlayBridgeRole) -> tuple[int, int, int]:
    """Return the sample rate, bit depth and channels the role asks Sendspin for."""
    requirements = role.get_audio_requirements()
    assert requirements is not None
    return requirements.sample_rate, requirements.bit_depth, requirements.channels


def _role(formats: list[AudioFormat]) -> AirPlayBridgeRole:
    """
    Return a role whose player takes the given formats, on its default one.

    :param formats: The formats the cliairplay process of its player takes, its default first.
    """
    role = AirPlayBridgeRole(client=MagicMock())
    role.follow_formats(
        lambda: [
            SupportedAudioFormat(
                codec=AudioCodec.PCM,
                channels=fmt.channels,
                sample_rate=fmt.sample_rate,
                bit_depth=fmt.bit_depth,
            )
            for fmt in formats
        ]
    )
    assert role.set_preferred_format(None)
    return role


def _bridge_playing(audio_format: AudioFormat) -> SendspinAirPlayBridge:
    """
    Return a bridge of a player that takes the 24-bit formats, whose role plays a format.

    :param audio_format: The format Sendspin selected for the role.
    """
    bridge = _make_bridge(clock_now_us=SENDSPIN_EPOCH_US)
    role = _role(HIRES_FORMATS)
    assert role.set_preferred_format(
        _pcm(audio_format.sample_rate, audio_format.bit_depth), AudioCodec.PCM
    )
    bridge._bridge_role = role
    return bridge


def _airplay_player(
    advertised_audio_formats: int, stored: dict[str, object] | None = None
) -> AirPlayPlayer:
    """
    Return an AirPlay 2 player whose receiver lists the given formats.

    :param advertised_audio_formats: The audioFormat bits of its /info answer.
    :param stored: The protocol config values that are stored, by key.
    """
    provider = MagicMock()
    _stub_raw_config(provider, stored)
    _stub_volume_scaling(provider)
    provider.bridge_manager.bridge_client_id = get_bridge_client_id
    player = AirPlayPlayer(
        provider=provider,
        protocol_id="apc43875e9e53a",
        display_name="Kitchen",
        address="127.0.0.1",
        manufacturer="Test Manufacturer",
        model="Test Model",
        raop_discovery_info=None,
        airplay_discovery_info=None,
    )
    _set_discovery_info(player, raop=True, airplay=True, airplay_features=AP2_FEATURES)
    _configure_player(player, {CONF_STREAMING_MODE: STREAMING_MODE_AUTO})
    player.advertised_audio_formats = advertised_audio_formats
    return player


@pytest.fixture
async def server() -> AsyncGenerator[SendspinServer]:
    """Return a Sendspin server that is not started."""
    server = SendspinServer(
        asyncio.get_running_loop(),
        Identity.generate(),
        "test",
        pairing_store=InMemoryServerPairingStore(),
    )
    yield server
    await server.close()


async def _registered(
    server: SendspinServer, player: AirPlayPlayer
) -> tuple[SendspinAirPlayBridge, AirPlayBridgeRole]:
    """Register the bridge of a player with a server and return it with its role."""
    bridge = SendspinAirPlayBridge(cast("Any", player.provider), player, server)
    await bridge.start()
    assert bridge.bridge_client_id is not None
    client = server.get_client(bridge.bridge_client_id)
    assert client is not None
    (role,) = client.roles_by_family("player")
    assert isinstance(role, AirPlayBridgeRole)
    return bridge, role


def _chunk(timestamp_us: int, duration_us: int = 100_000) -> AudioChunk:
    """Return a chunk of silent 24-bit audio at 48 kHz, at a Sendspin timestamp."""
    data = bytes(duration_us * 48000 // 1_000_000 * HIRES_FRAME_BYTES)
    return AudioChunk(
        data=data, timestamp_us=timestamp_us, duration_us=duration_us, byte_count=len(data)
    )


def _frames(bridge: SendspinAirPlayBridge, timeline_us: int) -> int:
    """Return the 48 kHz frames from the anchor of the bridge to a timeline instant."""
    return round((timeline_us - _transport(bridge)._drop_until_us) * 48000 / 1_000_000)


@pytest.mark.parametrize(
    ("advertised_audio_formats", "stored", "listed"),
    [
        # a receiver that lists both 24-bit rates
        (ALAC_44100_24 | ALAC_48000_24, {}, [(44100, 24), (48000, 24)]),
        # one that lists 24-bit at 48 kHz only (Shairport Sync)
        (ALAC_44100_16 | ALAC_48000_24, {}, [(48000, 24)]),
        # one that lists none, with 24-bit switched on by hand
        (0, {CONF_ENABLE_HIRES: True}, [(44100, 24), (48000, 24)]),
        # 24-bit switched off
        (ALAC_44100_24 | ALAC_48000_24, {CONF_ENABLE_HIRES: False}, [(44100, 16)]),
    ],
)
async def test_the_bridge_registers_a_player_role_with_the_formats_of_its_player(
    server: SendspinServer,
    advertised_audio_formats: int,
    stored: dict[str, object],
    listed: list[tuple[int, int]],
) -> None:
    """The hello and the role list what the binary takes for the player, its default first."""
    player = _airplay_player(advertised_audio_formats, stored)

    bridge, role = await _registered(server, player)

    # a player role: what the Sendspin provider selects formats on
    assert isinstance(role, PlayerRoleProtocol)
    hello = role._client.info.player_support
    assert hello is not None
    assert [(fmt.sample_rate, fmt.bit_depth) for fmt in hello.supported_formats] == listed
    assert _listed(role) == listed
    assert _plays(role) == (*listed[0], 2)
    assert bridge.pcm_format == player.stream_pcm_formats[0]


async def test_the_role_reads_the_formats_of_its_player_at_each_session(
    server: SendspinServer,
) -> None:
    """Formats learned or switched after the registration count for the next session."""
    stored: dict[str, object] = {}
    # registered before the /info answer of the receiver came in
    player = _airplay_player(0, stored)
    bridge, role = await _registered(server, player)
    assert _listed(role) == [(44100, 16)]

    player.advertised_audio_formats = ALAC_44100_24 | ALAC_48000_24

    assert _listed(role) == [(44100, 24), (48000, 24)]
    assert role.set_preferred_format(_pcm(48000, 24), AudioCodec.PCM)
    assert bridge.pcm_format == HIRES_48K

    stored[CONF_ENABLE_HIRES] = False

    assert _listed(role) == [(44100, 16)]
    assert not role.set_preferred_format(_pcm(48000, 24), AudioCodec.PCM)
    assert role.set_preferred_format(None)
    assert bridge.pcm_format == AIRPLAY_PCM_FORMAT


@pytest.mark.parametrize(
    ("toggle", "listed"),
    [
        (True, [(44100, 24), (48000, 24)]),
        (False, [(44100, 16)]),
        (None, [(44100, 16)]),
    ],
)
async def test_the_bridge_of_a_set_lists_the_formats_of_its_homepods(
    server: SendspinServer, toggle: bool | None, listed: list[tuple[int, int]]
) -> None:
    """A set plays through its bridge in what its HomePods take, along its 24-bit toggle."""
    apple_tv, speaker, provider = _home_theater()
    for device in (apple_tv, speaker):
        device.advertised_audio_formats = ALAC_44100_24 | ALAC_48000_24
    if toggle is not None:
        provider.mass.config.set_protocol_value(apple_tv.protocol_id, CONF_ENABLE_HIRES, toggle)
    provider.bridge_manager.bridge_client_id = get_bridge_client_id

    _bridge, role = await _registered(server, apple_tv)

    assert _listed(role) == listed
    assert _plays(role) == (*listed[0], 2)


async def test_the_bridge_of_a_stereo_pair_lists_the_formats_both_homepods_take(
    server: SendspinServer,
) -> None:
    """A pair plays through its bridge in a format each of its HomePods takes, else 16-bit."""
    pair, speaker, provider = _stereo_pair()
    pair.advertised_audio_formats = ALAC_44100_24 | ALAC_48000_24
    speaker.advertised_audio_formats = ALAC_44100_16 | ALAC_48000_24
    provider.mass.config.set_protocol_value(pair.protocol_id, CONF_ENABLE_HIRES, True)
    provider.bridge_manager.bridge_client_id = get_bridge_client_id

    _bridge, role = await _registered(server, pair)

    assert _listed(role) == [(48000, 24)]

    pair.advertised_audio_formats = ALAC_44100_16 | ALAC_48000_24
    speaker.advertised_audio_formats = ALAC_44100_24

    assert _listed(role) == [(44100, 16)]


@pytest.mark.parametrize(
    ("formats", "content_rate", "plays"),
    [
        (HIRES_FORMATS, 44100, (44100, 24, 2)),
        (HIRES_FORMATS, 48000, (48000, 24, 2)),
        # more than the receiver plays: the highest rate it has that divides it
        (HIRES_FORMATS, 96000, (48000, 24, 2)),
        # a receiver that lists 48 kHz only plays that
        ([HIRES_48K], 44100, (48000, 24, 2)),
        # 24-bit switched off
        ([AIRPLAY_PCM_FORMAT], 48000, (44100, 16, 2)),
    ],
)
async def test_the_sendspin_provider_picks_the_format_for_a_session(
    formats: list[AudioFormat], content_rate: int, plays: tuple[int, int, int]
) -> None:
    """A session gets 24-bit at the rate of its first item where the receiver plays it."""
    role = _role(formats)
    player = _sendspin_player(cast("Any", role), {})

    await player.follow_session_sample_rate(_track(content_rate))

    assert _plays(role) == plays


async def test_the_bridge_spawns_the_processes_of_its_devices_in_the_format_it_plays() -> None:
    """Each device the bridge plays on gets a process for the format its role plays."""
    bridge = _bridge_playing(HIRES_48K)
    player = cast("MagicMock", bridge.airplay_player)
    speaker = MagicMock(protocol_id="apspeaker", stream=None, sync_offset_ms=0, renders_audio=True)
    speaker.stream_spawn_lock = asyncio.Lock()
    player.endpoints = [player, speaker]
    bridge._sync_transports()
    stream_class = MagicMock(side_effect=lambda *_args, **_kwargs: _make_anchor_stream())

    with (
        patch(AIRPLAY_STREAM, stream_class),
        patch(
            "music_assistant.providers.airplay.sendspin_bridge.cli_clock_time",
            return_value=UNIX_NOW_S,
        ),
    ):
        for transport in bridge._transports.values():
            transport._drop_until_us = SENDSPIN_EPOCH_US + COLD_LEAD_MS * 1_000
            transport._airplay_stream_start_task = asyncio.current_task()
            await transport._start_protocol_from_chunk()

    assert [call.args for call in stream_class.call_args_list] == [(player,), (speaker,)]
    assert [call.kwargs for call in stream_class.call_args_list] == [
        {"pcm_format": HIRES_48K},
        {"pcm_format": HIRES_48K},
    ]


@pytest.mark.parametrize(
    ("process_format", "bridge_format", "kept"),
    [
        (AIRPLAY_PCM_FORMAT, AIRPLAY_PCM_FORMAT, True),
        (HIRES_48K, HIRES_48K, True),
        (AIRPLAY_PCM_FORMAT, HIRES_48K, False),
        (HIRES_44K, HIRES_48K, False),
        (HIRES_48K, AIRPLAY_PCM_FORMAT, False),
    ],
)
def test_a_kept_process_only_takes_the_next_stream_in_its_own_format(
    process_format: AudioFormat, bridge_format: AudioFormat, kept: bool
) -> None:
    """A process spawned for another format than the bridge plays now is started over."""
    bridge = _make_bridge(clock_now_us=SENDSPIN_EPOCH_US)
    bridge._bridge_role = _role([AIRPLAY_PCM_FORMAT, *HIRES_FORMATS])
    assert bridge._bridge_role.set_preferred_format(
        _pcm(bridge_format.sample_rate, bridge_format.bit_depth), AudioCodec.PCM
    )
    stream = _make_kept_stream()
    stream.pcm_format = process_format
    _transport(bridge)._airplay_stream = stream
    _transport(bridge)._started = True

    assert _transport(bridge).can_reuse_warm() is kept
    bridge._on_bridge_stream_start()

    assert (_transport(bridge)._airplay_stream is stream) is kept
    if not kept:
        assert stream.superseded is True


def test_a_kept_process_is_started_over_for_another_codec() -> None:
    """A process spawned for another codec than the player is set to now is started over."""
    bridge = _make_bridge(clock_now_us=SENDSPIN_EPOCH_US)
    stream = _make_kept_stream()
    stream.pcm_format = AIRPLAY_PCM_FORMAT
    _transport(bridge)._airplay_stream = stream
    _transport(bridge)._started = True
    stream.plays_chosen_codec = True
    assert _transport(bridge).can_reuse_warm() is True

    stream.plays_chosen_codec = False

    assert _transport(bridge).can_reuse_warm() is False


async def test_the_bridge_of_a_compressed_player_lists_the_base_format(
    server: SendspinServer,
) -> None:
    """A player at the compressed level is fed 44.1 kHz / 16-bit, also with 24-bit on."""
    player = _airplay_player(ALAC_44100_24 | ALAC_48000_24)
    player.aac_supported = True
    _configure_player(
        player,
        {
            CONF_STREAMING_MODE: STREAMING_MODE_AUTO,
            CONF_PLAYBACK_QUALITY: PlaybackQuality.COMPRESSED.value,
        },
    )

    _bridge, role = await _registered(server, player)

    assert _listed(role) == [(44100, 16)]


def test_a_hole_and_an_overlap_are_placed_in_frames_of_the_format_the_bridge_plays() -> None:
    """At 24-bit and 48 kHz the chunks stay on the timeline of the group, frame for frame."""
    bridge = _bridge_playing(HIRES_48K)
    first_ts = SENDSPIN_EPOCH_US + 250_000
    with patch.object(_transport(bridge), "_start_protocol_from_chunk", MagicMock()):
        bridge._on_audio_chunk(_chunk(first_ts))
    cast("MagicMock", _transport(bridge)._airplay_stream_start_task).done.return_value = False
    _settle_anchor(bridge)
    assert _transport(bridge)._queued_frames == 4800
    assert _drain_queued_bytes(bridge) == 4800 * HIRES_FRAME_BYTES

    # a hole of 415.711 ms is filled with silence up to the next chunk
    next_ts = first_ts + 100_000 + 415_711
    bridge._on_audio_chunk(_chunk(next_ts))
    assert _transport(bridge)._queued_frames == _frames(bridge, next_ts + 100_000)
    assert _drain_queued_bytes(bridge) == (
        (_frames(bridge, next_ts + 100_000) - 4800) * HIRES_FRAME_BYTES
    )

    # a chunk reaching 40 ms back behind the cursor keeps its unwritten tail only
    cursor_frames = _transport(bridge)._queued_frames
    bridge._on_audio_chunk(_chunk(next_ts + 60_000))
    assert _transport(bridge)._queued_frames == _frames(bridge, next_ts + 160_000)
    assert _drain_queued_bytes(bridge) == (
        (_transport(bridge)._queued_frames - cursor_frames) * HIRES_FRAME_BYTES
    )


async def test_a_clear_takes_back_whole_frames_of_the_format_the_bridge_plays() -> None:
    """A cut in audio the CLI was written at 24-bit has it give back the frames from the cut."""
    bridge = _bridge_playing(HIRES_48K)
    transport = _transport(bridge)
    stream = _written_stream(4 * HIRES_48K_BYTES_PER_SECOND)
    transport._airplay_stream = stream
    transport._airplay_stream_start_task = MagicMock(done=MagicMock(return_value=False))
    transport._anchor_settled = True
    transport._started = True
    transport._drop_until_us = SENDSPIN_EPOCH_US
    for _ in range(20):
        transport._write_queue.put_nowait(bytes(HIRES_48K_BYTES_PER_SECOND // 10))
    transport._queued_frames = 6 * 48000
    tasks = _capture_tasks(bridge)

    bridge._on_bridge_stream_clear_from(SENDSPIN_EPOCH_US + 3_000_000)

    assert transport._write_queue.empty()
    assert transport._queued_frames == 3 * 48000
    assert transport._written_bytes() == 3 * HIRES_48K_BYTES_PER_SECOND
    (take_back,) = tasks
    await take_back
    stream.replace_written_audio.assert_awaited_once_with(HIRES_48K_BYTES_PER_SECOND)


async def test_24_bit_audio_reaches_the_cli_in_32_bit_samples() -> None:
    """
    Sendspin hands the bridge each 24-bit sample in 32 bits, which the CLI is written as is.

    The binary takes that at --bitdepth 24: the lowest byte unused, the sample above it. The
    writer paces it in frames of 8 bytes.
    """
    rig = _Rig()
    cast("MagicMock", rig.bridge.airplay_player).stream_pcm_formats = HIRES_FORMATS
    await rig.start()
    try:
        with patch(AIRPLAY_STREAM, return_value=rig.cli.stream) as stream_class:
            await rig.commit(20, level=0)

        stream_class.assert_called_once_with(rig.bridge.airplay_player, pcm_format=HIRES_44K)
        samples = np.frombuffer(bytes(rig.cli.audio), dtype="<i4")[::2]
        assert not (samples & 0xFF).any()
        # the 16-bit audio that was sent, on top of the 32 bits
        np.testing.assert_array_equal(samples >> 16, _expected(len(samples), 0, (0, 0)))
        written_until_us = rig.timeline_start_us + len(samples) * 1_000_000 // 44100
        ahead_s = (written_until_us - rig.clock.now_us()) / 1_000_000
        assert MAX_DEVICE_BUFFER_SECONDS <= ahead_s <= MAX_DEVICE_BUFFER_SECONDS + 0.1
    finally:
        await rig.close()


async def test_another_format_for_a_stream_that_plays_starts_its_process_over() -> None:
    """
    Sendspin starts the stream of the role over in the format it prefers now.

    The process of the bridge plays the format it was spawned with, so it is replaced by one
    for the new format.
    """
    rig = _Rig()
    await rig.start()
    try:
        with patch(AIRPLAY_STREAM, return_value=rig.cli.stream) as stream_class:
            await rig.commit(4, level=0)
            assert stream_class.call_count == 1
            assert rig.cli.stream.superseded is not True
            cast("MagicMock", rig.bridge.airplay_player).stream_pcm_formats = HIRES_FORMATS
            role = rig.bridge._bridge_role
            assert role is not None

            assert role.set_preferred_format(_pcm(48000, 24), AudioCodec.PCM)
            await rig.commit(4, level=0)

        assert rig.cli.stream.superseded is True
        assert stream_class.call_count == 2
        assert stream_class.call_args.kwargs == {"pcm_format": HIRES_48K}
    finally:
        await rig.close()
