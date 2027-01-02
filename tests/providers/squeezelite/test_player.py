"""Tests for the Squeezelite player."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aioslimproto.cli import menu_item_from_media_details
from aioslimproto.client import SlimClient
from aioslimproto.models import (
    PCM_SAMPLE_RATE,
    PCM_SAMPLE_SIZE,
    ButtonCode,
    MediaDetails,
    RemoteCode,
    SlimEvent,
)
from aioslimproto.models import EventType as SlimEventType
from aioslimproto.models import PlayerState as SlimPlayerState
from music_assistant_models.audio_processing import AudioOutputDetails, AudioProcessingChain
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    ProtocolRole,
    RepeatMode,
)
from music_assistant_models.errors import PlayerUnavailableError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import (
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    MASS_LOGO_ONLINE,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.constants import STREAM_HEAD_START, PacingProfile
from music_assistant.helpers.audio import get_mime_type
from music_assistant.models.player_protocol import PlayableFormat
from music_assistant.providers.squeezelite.constants import (
    CONF_ENTRY_DISPLAY,
    CONF_ENTRY_VISUALIZATION,
    CONF_STORED_MUTED,
    CONF_STORED_POWER,
    CONF_STORED_VOLUME,
    DEFAULT_PLAYER_VOLUME,
    PLAYER_ARTWORK_SIZE,
    REPEATMODE_MAP,
)
from music_assistant.providers.squeezelite.player import SqueezelitePlayer, is_protocol_only_device
from music_assistant.providers.squeezelite.provider import SqueezelitePlayerProvider
from tests.common import use_real_create_task

if TYPE_CHECKING:
    from aioslimproto.models import MediaMetadata
    from music_assistant_models.config_entries import ConfigEntry

# KB a second of a plain tone in FLAC at 44.1 kHz, 16 bit, stereo
PLAIN_TONE_FLAC_KB_PER_SECOND = 15


def _player_of(
    device_type: str, supported_codecs: list[str], stored_quality: str | None = None
) -> SqueezelitePlayer:
    """
    Return the player of a client of a device type, which plays up to 48 kHz.

    :param device_type: The device type the client reports.
    :param supported_codecs: The codecs the client reports.
    :param stored_quality: The playback quality the user picked, None for none.
    """
    provider = MagicMock(instance_id="squeezelite")
    provider.mass.config.get_base_protocol_config.return_value = MagicMock(
        get_value=MagicMock(
            side_effect=lambda key, default=None: (
                stored_quality if key == CONF_PLAYBACK_QUALITY else default
            )
        )
    )
    client = MagicMock(
        device_model="Squeezebox",
        device_type=device_type,
        max_sample_rate=48000,
        supported_codecs=supported_codecs,
    )
    return SqueezelitePlayer(provider, "aa:bb:cc:dd:ee:ff", client)


@pytest.mark.parametrize("device_type", ["squeezeplay", "boom", "controller"])
def test_squeezelite_plays_live_sources_as_wav_by_default(device_type: str) -> None:
    """Squeezelite players default to the known-compatible low-latency WAV path."""
    player = _player_of(device_type, ["flc", "pcm", "mp3"])

    assert player.output_codec_for(MediaType.AUDIO_SOURCE) == ContentType.WAV


@pytest.mark.parametrize(
    ("device_type", "expected"),
    [
        ("squeezeplay", PlaybackQuality.LOSSLESS_COMPRESSED),
        ("squeezeesp32", PlaybackQuality.LOSSLESS_COMPRESSED),
        ("boom", PlaybackQuality.COMPRESSED),
        # Squeezebox Radio, Touch and Controller
        ("controller", PlaybackQuality.COMPRESSED),
        ("squeezebox2", PlaybackQuality.COMPRESSED),
    ],
)
def test_the_default_playback_quality_follows_the_firmware_of_the_player(
    device_type: str, expected: PlaybackQuality
) -> None:
    """A player on Logitech firmware defaults to MP3, any other player to FLAC."""
    player = _player_of(device_type, ["flc", "pcm", "mp3"])

    assert player.default_playback_quality is expected
    assert player.output_codec == player.playback_quality_codecs[expected]


@pytest.mark.parametrize("device_type", ["boom", "controller"])
def test_a_player_on_logitech_firmware_plays_wav_only_in_16_bit_at_44_1_khz(
    device_type: str,
) -> None:
    """WAV is offered as its start command announces it; FLAC and MP3 in all the player plays."""
    player = _player_of(device_type, ["flc", "pcm", "mp3"])
    every_pair = [(44100, 16), (44100, 24), (48000, 16), (48000, 24)]

    assert player.get_supported_sample_rates(ContentType.WAV) == [(44100, 16)]
    assert player.get_supported_sample_rates(ContentType.FLAC) == every_pair
    assert player.get_supported_sample_rates(ContentType.MP3) == every_pair
    # what its Sendspin bridge announces
    assert player.get_supported_sample_rates() == every_pair


@pytest.mark.parametrize(
    ("stored_quality", "expected"),
    [
        (None, ContentType.MP3),
        ("lossless_compressed", ContentType.MP3),
        ("lossless_uncompressed", ContentType.WAV),
    ],
)
def test_a_player_on_logitech_firmware_is_offered_only_the_codecs_it_reports(
    stored_quality: str | None, expected: ContentType
) -> None:
    """A first Squeezebox plays no FLAC: a stored FLAC level falls back to the default."""
    player = _player_of("squeezebox", ["pcm", "mp3"], stored_quality)

    assert player.playback_quality_codecs == {
        PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
        PlaybackQuality.COMPRESSED: ContentType.MP3,
    }
    assert player.output_codec == expected


@pytest.mark.parametrize("device_type", ["squeezeplay", "squeezeesp32"])
def test_other_players_are_offered_every_codec_whatever_they_report(device_type: str) -> None:
    """Squeezelite and SqueezeESP32 play WAV, FLAC and MP3 in all their sample rates and depths."""
    player = _player_of(device_type, ["pcm", "mp3"])

    assert player.playable_formats == [
        PlayableFormat(codec, (44100, 48000), (16, 24))
        for codec in (ContentType.WAV, ContentType.FLAC, ContentType.MP3)
    ]


@pytest.mark.parametrize(
    "media_type", [MediaType.TRACK, MediaType.RADIO, MediaType.AUDIO_SOURCE, MediaType.FLOW_STREAM]
)
@pytest.mark.parametrize(("sample_rate", "bit_depth"), [(48000, 16), (48000, 24), (44100, 24)])
async def test_wav_goes_out_to_a_player_on_logitech_firmware_in_16_bit_at_44_1_khz(
    media_type: MediaType, sample_rate: int, bit_depth: int
) -> None:
    """Whatever the source, a player on Logitech firmware is streamed WAV as it is announced."""
    player = _player_of("boom", ["flc", "pcm", "mp3"])

    output_format = await StreamsAudio(MagicMock()).get_output_format(
        "wav", player, sample_rate, bit_depth, media_type, source_bit_depth=bit_depth
    )

    assert (output_format.sample_rate, output_format.bit_depth) == (44100, 16)
    assert output_format.content_type == ContentType.PCM_S16LE


@pytest.mark.parametrize("device_type", ["squeezeplay", "squeezeesp32", "boom", "squeezebox2"])
def test_a_slimproto_player_does_not_read_a_wav_header(device_type: str) -> None:
    """Slimproto tells every player the PCM format, so it plays a WAV header as audio."""
    player = _player_of(device_type, ["flc", "pcm", "mp3"])

    assert player.reads_wav_header is False


@pytest.mark.parametrize(
    "media_type", [MediaType.TRACK, MediaType.AUDIO_SOURCE, MediaType.FLOW_STREAM]
)
async def test_wav_goes_out_to_squeezelite_as_raw_pcm_in_the_format_slimproto_announces(
    media_type: MediaType,
) -> None:
    """A 24 bit stream has no header to play as audio, and its Content-Type tells the player 24 bit."""
    player = _player_of("squeezeplay", ["flc", "pcm", "mp3"])
    mass = MagicMock()
    mass.config.get_protocol_value.side_effect = lambda _protocol_id, _key, default=None: default

    output_format = await StreamsAudio(mass).get_output_format(
        "wav", player, 48000, 24, media_type, source_bit_depth=24
    )

    assert output_format.content_type == ContentType.PCM_S24LE
    assert (output_format.sample_rate, output_format.bit_depth, output_format.channels) == (
        48000,
        24,
        2,
    )
    # the codc the player is sent from the Content-Type of the response
    codc = SlimClient._parse_codc(MagicMock(), get_mime_type(output_format.output_format_str))
    assert codc == b"p" + PCM_SAMPLE_SIZE[24] + PCM_SAMPLE_RATE[48000] + b"21"


def _player_with_mocked_mass() -> tuple[SqueezelitePlayer, MagicMock]:
    """Return an uninitialized SqueezelitePlayer alongside its mocked mass instance."""
    player = SqueezelitePlayer.__new__(SqueezelitePlayer)
    player.mass = mass = MagicMock()
    player._protocol_id = "p1"
    player._player = None
    player._provider = MagicMock(get_protocol=lambda pid: mass.players.get_protocol(pid))
    return player, mass


def _player_set_to(method: PlaybackMethod | None) -> tuple[SqueezelitePlayer, MagicMock]:
    """
    Return a player that takes its next track, with the playback method the user picked.

    :param method: The playback method the user picked, None for none.
    """
    player, mass = _player_with_mocked_mass()
    player._cache = {}
    player._attr_supported_features = {
        PlayerFeature.PLAY_MEDIA,
        PlayerFeature.ENQUEUE,
        PlayerFeature.GAPLESS_PLAYBACK,
    }
    values = {CONF_PLAYBACK_METHOD: method.value if method else None}
    player._config = MagicMock()
    player._config.get_value = MagicMock(
        side_effect=lambda key, default=None: values.get(key, default)
    )
    return player, mass


@pytest.mark.parametrize(
    ("media_type", "expected", "repeated"),
    [
        (MediaType.RADIO, (64, 1), True),
        # an AudioSource plays outside the queue, whose repeat is not for it
        (MediaType.AUDIO_SOURCE, (64, 1), False),
        (MediaType.ANNOUNCEMENT, (64, 1), True),
        (MediaType.TRACK, (64, 20), True),
    ],
)
async def test_live_streams_start_on_a_smaller_buffer(
    media_type: MediaType, expected: tuple[int, int], repeated: bool
) -> None:
    """Radio, AudioSource and announcement streams start on a smaller buffer, also when repeated."""
    player, mass = _player_set_to(None)
    mass.player_queues.get.return_value = MagicMock(
        repeat_mode=RepeatMode.ONE, shuffle_enabled=False
    )
    player.client = slimplayer = MagicMock()
    slimplayer.play_url = AsyncMock()

    await player._handle_play_url_for_slimplayer(
        url="http://127.0.0.1:8097/stream.flac",
        media=PlayerMedia(uri="fake://x", media_type=media_type, source_id="queue_1"),
    )
    if repeated:
        # the repeat-one re-enqueue is scheduled, not awaited here
        mass.call_later.call_args.args[1].close()

    assert slimplayer.play_url.call_count == (2 if repeated else 1)
    for play_call in slimplayer.play_url.call_args_list:
        thresholds = (play_call.kwargs["stream_threshold"], play_call.kwargs["output_threshold"])
        assert thresholds == expected


@pytest.mark.parametrize(
    ("method", "handed_the_repeat"),
    [
        (PlaybackMethod.PLAYER_QUEUE, True),
        (PlaybackMethod.CONTINUOUS, True),
        (PlaybackMethod.TRACK_BY_TRACK, False),
    ],
)
async def test_a_track_that_repeats_is_handed_again_unless_the_queue_starts_each_track(
    method: PlaybackMethod, handed_the_repeat: bool
) -> None:
    """Track by track the queue starts the repeat itself, so the player gets no copy to play."""
    player, mass = _player_set_to(method)
    mass.player_queues.get.return_value = MagicMock(
        repeat_mode=RepeatMode.ONE, shuffle_enabled=False
    )
    player.client = slimplayer = MagicMock()
    slimplayer.play_url = AsyncMock()

    await player._handle_play_url_for_slimplayer(
        url="http://127.0.0.1:8097/stream.flac",
        media=PlayerMedia(uri="fake://x", media_type=MediaType.TRACK, source_id="queue_1"),
    )

    assert mass.call_later.called is handed_the_repeat
    if handed_the_repeat:
        # the repeat-one re-enqueue is scheduled, not awaited here
        mass.call_later.call_args.args[1].close()
    slimplayer.play_url.assert_awaited_once()


async def test_a_quiet_track_fills_the_stream_buffer_from_its_head_start() -> None:
    """A player can start on the audio a stream hands over at once, also for a quiet track."""
    player, mass = _player_with_mocked_mass()
    mass.player_queues.get.return_value = None
    player.client = slimplayer = MagicMock()
    slimplayer.play_url = AsyncMock()

    await player._handle_play_url_for_slimplayer(
        url="http://127.0.0.1:8097/stream.flac",
        media=PlayerMedia(uri="fake://x", media_type=MediaType.TRACK, source_id="queue_1"),
    )

    stream_threshold_kb = slimplayer.play_url.call_args.kwargs["stream_threshold"]
    head_start = STREAM_HEAD_START[PacingProfile.BUFFERED]
    assert stream_threshold_kb <= head_start * PLAIN_TONE_FLAC_KB_PER_SECOND


@pytest.mark.parametrize(
    ("device_model", "expected"),
    [
        # generic squeezelite (software) players are full players
        ("SqueezeLite", False),
        ("SqueezeLite-HA-Addon", False),
        ("SqueezePlay", False),
        ("SqueezeESP32", False),
        # hardware players are full players
        ("Squeezebox Boom", False),
        ("Transporter", False),
        # unknown/absent model info defaults to a full player
        ("", False),
        ("Unknown", False),
        # WiiM/LinkPlay devices use squeezelite as a secondary protocol
        ("WiiM Player", True),
        ("wiim mini", True),
        # LMS bridge tools represent devices that are already players themselves
        ("RaopBridge", True),
        ("CastBridge", True),
        ("UPnPBridge", True),
    ],
)
def test_is_protocol_only_device(device_model: str, expected: bool) -> None:
    """Test protocol-only device detection based on the reported device model."""
    assert is_protocol_only_device(device_model) is expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8097/single/s1/queue_1/q2/p1.flac", "audio/flac"),
        ("http://127.0.0.1:8097/flow/s1/queue_1/q2/p1.mp3?seek=4", "audio/mpeg"),
    ],
)
async def test_play_url_mime_type_follows_the_url_extension(url: str, expected: str) -> None:
    """The player is told the codec of the stream its url names."""
    player, mass = _player_with_mocked_mass()
    mass.player_queues.get.return_value = None
    player.client = slimplayer = MagicMock()
    slimplayer.play_url = AsyncMock()

    await player._handle_play_url_for_slimplayer(
        url=url,
        media=PlayerMedia(uri="fake://x", media_type=MediaType.TRACK, source_id="queue_1"),
    )

    assert slimplayer.play_url.call_args.kwargs["mime_type"] == expected


@pytest.mark.parametrize(
    ("media_type", "duration", "stream_duration", "expected"),
    [
        (MediaType.TRACK, 198, 4, 198),
        (MediaType.TRACK, None, 4, 4),
        (MediaType.RADIO, None, None, None),
        (MediaType.TRACK, 198.0, 4.0, 198),
        (MediaType.TRACK, 198.6, 4.4, 199),
        (MediaType.TRACK, None, 4.4, 4),
    ],
    ids=[
        "track_after_a_seek",
        "stream_length_only",
        "radio",
        "whole_number_as_float",
        "fraction",
        "fraction_of_stream_length",
    ],
)
async def test_a_stream_gets_the_whole_tracks_duration_also_after_a_seek(
    media_type: MediaType,
    duration: float | None,
    stream_duration: float | None,
    expected: int | None,
) -> None:
    """The position reported is the one in the track, so the duration is the track's."""
    player, mass = _player_with_mocked_mass()
    mass.player_queues.get.return_value = None
    player.client = slimplayer = MagicMock()
    slimplayer.play_url = AsyncMock()
    media = PlayerMedia(
        uri="fake://x",
        media_type=media_type,
        source_id="queue_1",
        duration=duration,
        stream_duration=stream_duration,
    )

    await player._handle_play_url_for_slimplayer(
        url="http://127.0.0.1:8097/single/s1/queue_1/q2/p1.flac", media=media
    )

    told = slimplayer.play_url.call_args.kwargs["metadata"]["duration"]
    assert told == expected
    # slimproto takes whole seconds
    assert type(told) is type(expected)


async def test_play_media_resets_elapsed_anchor() -> None:
    """A new stream does not carry the previous stream's position."""
    player, mass = _player_with_mocked_mass()
    player.client = MagicMock(elapsed_seconds=0)
    player._provider = MagicMock(mass=mass)
    player._attr_elapsed_time = 3.9
    player._attr_elapsed_time_last_updated = time.time() - 4
    mass.streams.resolve_stream_url = AsyncMock(return_value="http://127.0.0.1:8097/x.flac")

    started = time.time()
    with (
        patch.object(player, "_handle_play_url_for_slimplayer", new=AsyncMock()),
        patch.object(player, "update_attributes"),
        patch.object(player, "update_state"),
    ):
        await player.play_media(
            PlayerMedia(uri="fake://x", media_type=MediaType.TRACK, source_id="queue_1")
        )

    assert player._attr_elapsed_time == 0
    assert started <= player._attr_elapsed_time_last_updated <= time.time()


async def test_play_media_drops_heartbeat_from_before_the_flush() -> None:
    """An old-stream heartbeat that lands before the flush does not survive the restart."""
    player, mass = _player_with_mocked_mass()
    player.client = client = MagicMock(elapsed_seconds=0)
    client.play_url = AsyncMock()
    player._provider = MagicMock(mass=mass)
    mass.player_queues.get.return_value = None

    async def _resolve_with_heartbeat(*_args: object) -> str:
        player._attr_elapsed_time = 3.9
        return "http://127.0.0.1:8097/x.flac"

    mass.streams.resolve_stream_url = _resolve_with_heartbeat

    await player.play_media(
        PlayerMedia(uri="fake://x", media_type=MediaType.TRACK, source_id="queue_1")
    )

    assert player._attr_elapsed_time == 0


def _player_for_volume_restore(
    stored: dict[str, object], legacy_cache: list[object] | None, *, known: bool = True
) -> tuple[SqueezelitePlayer, MagicMock]:
    """
    Return a protocol whose stored config values and legacy cache entry are mocked.

    :param stored: The values stored on the record of protocol ``p1``.
    :param legacy_cache: The legacy cache entry of the protocol.
    :param known: Whether the protocol has a record before its attach creates one.
    """
    player, mass = _player_with_mocked_mass()
    player._provider = MagicMock(mass=mass, instance_id="squeezelite_1")
    player.logger = MagicMock()
    # no power control, so these tests leave the power state alone
    player._attr_supported_features = set()
    player.client = MagicMock(player_id="p1", muted=False, volume_level=20)
    player.client.stop = AsyncMock()
    player.client.mute = AsyncMock()
    player.client.volume_set = AsyncMock(
        side_effect=lambda level: setattr(player.client, "volume_level", level)
    )

    def _get_protocol_value(protocol_id: str, key: str, default: object = None) -> object:
        return stored.get(key, default) if protocol_id == "p1" else default

    def _set_protocol_value(protocol_id: str, key: str, value: object) -> None:
        # like the config controller: a protocol without a record that is not attached
        if protocol_id != "p1" or not (known or player._player is not None):
            raise KeyError(protocol_id)
        stored[key] = value

    async def _attach(protocol: SqueezelitePlayer) -> None:
        protocol._player = MagicMock(player_id="pl_p1")

    mass.config.get_protocol_value.side_effect = _get_protocol_value
    mass.config.set_protocol_value.side_effect = _set_protocol_value
    mass.cache.get = AsyncMock(return_value=legacy_cache)
    mass.players.register = AsyncMock(side_effect=_attach)
    return player, mass


@pytest.mark.parametrize(
    ("stored", "legacy_cache", "expected_volume"),
    [
        # volume mapped to an AVR: the provider never sends volume commands, so the
        # cache entry expired, but the stored value must still be restored
        ({CONF_STORED_VOLUME: 100}, None, 100),
        ({CONF_STORED_VOLUME: 35}, [False, 80], 35),
        # stored before the volume moved out of the cache
        ({}, [True, 55], 55),
        ({}, None, DEFAULT_PLAYER_VOLUME),
    ],
)
async def test_connect_restores_volume_without_a_valid_cache_entry(
    stored: dict[str, object],
    legacy_cache: list[object] | None,
    expected_volume: int,
) -> None:
    """A reconnecting player starts at its last volume even after the cache entry expired."""
    _, mass = _player_for_volume_restore(stored, legacy_cache)
    provider = MagicMock(mass=mass, instance_id="squeezelite_1")

    assert await SqueezelitePlayerProvider._get_initial_volume(provider, "p1") == expected_volume


async def test_setup_sends_no_volume() -> None:
    """The volume goes out once, on connect: a WiiM keeps the first of two quick volume commands."""
    player, mass = _player_for_volume_restore({CONF_STORED_VOLUME: 35}, None)

    with patch.object(player, "update_attributes"):
        await player.setup()

    client = cast("MagicMock", player.client)
    client.mute.assert_not_called()
    client.volume_set.assert_not_called()
    mass.players.register.assert_awaited_once_with(player)


async def test_a_first_connect_stores_the_volume_once_attached() -> None:
    """A new device has no record until its attach creates one, so its volume is stored after."""
    stored: dict[str, object] = {}
    player, mass = _player_for_volume_restore(stored, None, known=False)

    with patch.object(player, "update_attributes"):
        await player.setup()

    mass.players.register.assert_awaited_once_with(player)
    assert stored[CONF_STORED_VOLUME] == DEFAULT_PLAYER_VOLUME


async def test_volume_changed_on_the_player_is_stored() -> None:
    """A volume change made on the player itself (e.g. JiveLite) is kept for the next connect."""
    stored: dict[str, object] = {}
    player, mass = _player_for_volume_restore(stored, None)
    with patch.object(player, "update_attributes"), patch.object(player, "update_state"):
        await player.setup()
        mass.config.set_protocol_value.reset_mock()
        event = SlimEvent(type=SlimEventType.PLAYER_UPDATED, player_id="p1")

        cast("MagicMock", player.client).volume_level = 65
        player.handle_slim_event(event)
        assert stored[CONF_STORED_VOLUME] == 65

        player.handle_slim_event(event)
        mass.config.set_protocol_value.assert_called_once()


def _protocol_of_a_device(volume_control: str = PLAYER_CONTROL_NATIVE) -> SqueezelitePlayer:
    """
    Return the protocol of a WiiM at level 20, attached to the player of that device.

    :param volume_control: The control that owns the volume of what the protocol plays.
    """
    protocol, _mass = _connected_player("WiiM Player")
    client = cast("MagicMock", protocol.client)
    client.muted = False
    client.volume_level = 20
    client.device_address = "192.0.2.10"
    protocol._player = MagicMock(own_protocol=MagicMock())
    protocol._player.volume_control_for_output.return_value = volume_control
    return protocol


def test_a_level_told_by_a_device_with_its_own_volume_is_taken_over() -> None:
    """The level a device tells is the one it is at, so it is not set on the device again."""
    protocol = _protocol_of_a_device()
    client = cast("MagicMock", protocol.client)

    assert protocol.take_reported_volume(30, "192.0.2.10") is True

    assert client.volume_control.volume == 30
    client.signal_update.assert_called_once_with()
    client.volume_set.assert_not_called()


def test_a_level_the_client_already_has_is_not_reported_again() -> None:
    """A device also tells a level it was given, which changes nothing."""
    protocol = _protocol_of_a_device()

    assert protocol.take_reported_volume(20, "192.0.2.10") is True

    cast("MagicMock", protocol.client).signal_update.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "volume control of the client",
        "client is the own protocol",
        "muted",
        "not attached",
        "sent by a controller",
        "sender unknown",
    ],
)
def test_a_level_to_set_on_the_client_is_not_taken_over(case: str) -> None:
    """A level is one to set on the client, unless the device tells its own volume itself."""
    protocol = _protocol_of_a_device(
        "aa:bb:cc:dd:ee:ff" if case == "volume control of the client" else PLAYER_CONTROL_NATIVE
    )
    client = cast("MagicMock", protocol.client)
    if case == "client is the own protocol":
        cast("MagicMock", protocol._player).own_protocol = protocol
    elif case == "muted":
        # a level unmutes a muted client, which is left to aioslimproto
        client.muted = True
    elif case == "not attached":
        protocol._player = None
    sender_address = {"sent by a controller": "192.0.2.99", "sender unknown": None}.get(
        case, "192.0.2.10"
    )

    assert protocol.take_reported_volume(30, sender_address) is False

    client.signal_update.assert_not_called()


def test_the_player_offers_its_mute_to_music_assistant() -> None:
    """The library mutes with zero gain, so the mute is safe to offer and shows in Music Assistant."""
    player, _ = _connected_player()

    assert PlayerFeature.VOLUME_MUTE in player.supported_features


@pytest.mark.parametrize("muted", [True, False])
async def test_the_mute_goes_to_the_client(muted: bool) -> None:
    """The library mutes and unmutes the player; the level it returns to stays in its model."""
    player, _ = _player_for_volume_restore({}, None)

    await player.volume_mute(muted)

    cast("MagicMock", player.client).mute.assert_awaited_once_with(muted)


async def test_a_saved_mute_is_restored_when_the_player_connects() -> None:
    """A player that was muted when it went away comes back muted, until it is unmuted."""
    stored: dict[str, object] = {CONF_STORED_VOLUME: 20, CONF_STORED_MUTED: True}
    player, mass = _player_for_volume_restore(stored, None)

    with patch.object(player, "update_attributes"):
        await player.setup()

    cast("MagicMock", player.client).mute.assert_awaited_once_with(True)
    mass.players.register.assert_awaited_once_with(player)


@pytest.mark.parametrize("stored_muted", [None, False])
async def test_a_player_that_was_not_muted_is_not_muted_when_it_connects(
    stored_muted: bool | None,
) -> None:
    """Nothing saved, or a saved unmuted state, leaves the player as it connected."""
    stored: dict[str, object] = {CONF_STORED_VOLUME: 20}
    if stored_muted is not None:
        stored[CONF_STORED_MUTED] = stored_muted
    player, _ = _player_for_volume_restore(stored, None)

    with patch.object(player, "update_attributes"):
        await player.setup()

    cast("MagicMock", player.client).mute.assert_not_awaited()


async def test_the_unmuted_state_a_player_connects_with_is_not_saved_over_a_saved_mute() -> None:
    """The client starts unmuted: an update before the saved mute is restored must not save that."""
    stored: dict[str, object] = {CONF_STORED_VOLUME: 20, CONF_STORED_MUTED: True}
    player, _ = _player_for_volume_restore(stored, None)

    with patch.object(player, "update_attributes"), patch.object(player, "update_state"):
        player.handle_slim_event(SlimEvent(type=SlimEventType.PLAYER_UPDATED, player_id="p1"))

    assert stored[CONF_STORED_MUTED] is True


async def test_a_change_of_the_mute_after_connecting_is_saved_once() -> None:
    """A mute or an unmute, from the device or from Music Assistant, is kept for the next connect."""
    stored: dict[str, object] = {}
    player, mass = _player_for_volume_restore(stored, None)
    client = cast("MagicMock", player.client)
    with patch.object(player, "update_attributes"), patch.object(player, "update_state"):
        await player.setup()
        mass.config.set_protocol_value.reset_mock()
        event = SlimEvent(type=SlimEventType.PLAYER_UPDATED, player_id="p1")

        client.muted = True
        player.handle_slim_event(event)
        player.handle_slim_event(event)
        assert stored[CONF_STORED_MUTED] is True
        mass.config.set_protocol_value.assert_called_once()

        client.muted = False
        player.handle_slim_event(event)
        assert stored[CONF_STORED_MUTED] is False


def _connecting_player(
    features: set[PlayerFeature], saved_power: bool | None = None
) -> tuple[SqueezelitePlayer, MagicMock]:
    """
    Return a connecting player whose stored config values are mocked.

    :param features: The supported features of the player.
    :param saved_power: The power state stored for the player, None when none is stored.
    """
    player, mass = _player_with_mocked_mass()
    stored: dict[str, object] = {CONF_STORED_VOLUME: 50}
    if saved_power is not None:
        stored[CONF_STORED_POWER] = saved_power
    mass.config.get_protocol_value.side_effect = lambda _pid, key, default=None: stored.get(
        key, default
    )
    mass.config.set_protocol_value.side_effect = lambda _pid, key, value: stored.update(
        {key: value}
    )
    client = MagicMock(
        player_id="p1",
        connected=True,
        powered=False,
        state=SlimPlayerState.STOPPED,
        current_media=None,
        device_model="Squeezebox",
        device_type="touch",
        device_address="127.0.0.1",
        volume_level=50,
        muted=False,
    )
    client.name = "Kitchen"
    client.stop = AsyncMock()
    client.power = AsyncMock()
    player.client = client
    mass.players.register = AsyncMock()
    mass.players.cmd_power = AsyncMock()
    player.logger = MagicMock()
    player._attr_supported_features = features
    return player, mass


def _saved_power_states(mass: MagicMock) -> list[object]:
    """Return the power states stored, in order."""
    return [
        args[2]
        for args, _kwargs in mass.config.set_protocol_value.call_args_list
        if args[1] == CONF_STORED_POWER
    ]


@pytest.mark.parametrize("saved_power", [True, False, None])
async def test_setting_up_a_player_sends_no_power_command(saved_power: bool | None) -> None:
    """The player connected in its saved power state already, so setup leaves it as it is."""
    player, mass = _connecting_player({PlayerFeature.POWER}, saved_power)
    await player.setup()
    cast("MagicMock", player.client).power.assert_not_awaited()
    # Music Assistant's power command would also run its auto play
    mass.players.cmd_power.assert_not_awaited()
    mass.player_queues.resume.assert_not_called()
    mass.players.register.assert_awaited_once_with(player)
    assert player._power_tracking


async def test_a_player_without_power_control_is_not_powered_on() -> None:
    """Only players that can be powered are asked to, or have a state to restore."""
    player, _ = _connecting_player(set(), saved_power=True)
    await player.setup()
    cast("MagicMock", player.client).power.assert_not_awaited()
    assert not player._power_tracking


async def test_the_power_state_is_saved_when_it_changes_after_connecting() -> None:
    """Switching a connected player on or off is remembered for the next connection."""
    player, mass = _connecting_player({PlayerFeature.POWER}, saved_power=True)
    await player.setup()
    for powered in (True, False):
        cast("MagicMock", player.client).powered = powered
        player.update_attributes()
    assert _saved_power_states(mass) == [True, False]


async def test_an_unchanged_power_state_is_not_saved_again() -> None:
    """Every player event updates the attributes, but only a change is written."""
    player, mass = _connecting_player({PlayerFeature.POWER}, saved_power=True)
    await player.setup()
    for _ in range(3):
        player.update_attributes()
    assert _saved_power_states(mass) == []


async def test_the_state_a_player_starts_with_is_not_saved_over_the_remembered_one() -> None:
    """A fresh player object is off until restored; that must not overwrite "on"."""
    player, mass = _connecting_player({PlayerFeature.POWER}, saved_power=True)
    # before setup has restored the state, an event arrives with the player off
    cast("MagicMock", player.client).powered = True
    player.update_attributes()
    cast("MagicMock", player.client).powered = False
    player.update_attributes()
    assert _saved_power_states(mass) == []


async def test_a_disconnected_player_does_not_save_its_power_state() -> None:
    """When the connection drops the player reports off, which is not a choice to remember."""
    player, mass = _connecting_player({PlayerFeature.POWER}, saved_power=True)
    await player.setup()
    cast("MagicMock", player.client).powered = True
    player.update_attributes()
    cast("MagicMock", player.client).powered = False
    cast("MagicMock", player.client).connected = False
    player.update_attributes()
    assert _saved_power_states(mass) == [True]


@pytest.mark.parametrize("entry", [CONF_ENTRY_DISPLAY, CONF_ENTRY_VISUALIZATION])
def test_the_settings_entries_of_a_player_can_be_serialized(entry: ConfigEntry) -> None:
    """The settings page of a player turns its entries into a dict, which a bad default breaks."""
    entry.to_dict()
    if entry.options:
        assert entry.default_value in {option.value for option in entry.options}


@pytest.mark.parametrize(
    ("device_model", "role", "powered_by_client"),
    [("SqueezeLite", ProtocolRole.NATIVE, True), ("WiiM Player", ProtocolRole.AUDIO, False)],
)
async def test_the_role_follows_the_device_model(
    device_model: str, role: ProtocolRole, powered_by_client: bool
) -> None:
    """A device of its own is an audio protocol, powered with the stream; a player has power."""
    provider = MagicMock(instance_id="squeezelite")
    provider.mass.config.get_base_protocol_config.return_value = MagicMock()
    use_real_create_task(provider.mass)
    client = MagicMock(device_model=device_model, max_sample_rate=96000)
    client.stop = AsyncMock()
    client.power = AsyncMock()
    player = SqueezelitePlayer(provider, "aa:bb:cc:dd:ee:ff", client)
    player.update_state = MagicMock()  # type: ignore[misc,method-assign]

    await player.stop()

    assert player.role == role
    assert (PlayerFeature.POWER in player.supported_features) is powered_by_client
    client.stop.assert_awaited_once()
    client.power.assert_not_awaited()


@pytest.mark.parametrize(
    ("max_sample_rate", "expected_rates"),
    [
        (11025, [8000, 11025]),
        (32000, [8000, 11025, 12000, 16000, 22050, 24000, 32000]),
        (44100, [44100]),
        (96000, [44100, 48000, 88200, 96000]),
        (384000, [44100, 48000, 88200, 96000, 176400, 192000]),
    ],
)
def test_the_sample_rates_go_up_to_the_max_sample_rate_of_the_player(
    max_sample_rate: int, expected_rates: list[int]
) -> None:
    """
    A player is offered 44.1 kHz and up to its MaxSampleRate, in 16 and 24 bits.

    A player that cannot play 44.1 kHz is offered the lower rates of slimproto instead.
    """
    provider = MagicMock(instance_id="squeezelite")
    provider.mass.config.get_base_protocol_config.return_value = MagicMock()
    client = MagicMock(device_model="SqueezeLite", max_sample_rate=max_sample_rate)

    player = SqueezelitePlayer(provider, "aa:bb:cc:dd:ee:ff", client)

    assert player.get_supported_sample_rates() == [
        (sr, bd) for sr in expected_rates for bd in (16, 24)
    ]


def _connected_player(device_model: str = "SqueezeLite") -> tuple[SqueezelitePlayer, MagicMock]:
    """Return the protocol of a connected client alongside its mocked mass instance."""
    provider = MagicMock(instance_id="squeezelite")
    mass = provider.mass
    mass.config.get_base_protocol_config.return_value = MagicMock()
    client = MagicMock(device_model=device_model, max_sample_rate=96000, elapsed_seconds=0)
    client.player_id = "aa:bb:cc:dd:ee:ff"
    client.play_url = AsyncMock()
    return SqueezelitePlayer(provider, client.player_id, client), mass


@pytest.mark.parametrize(
    ("device_model", "glides"),
    [
        ("SqueezeLite", True),
        ("Squeezebox Boom", True),
        ("WiiM Player", False),
        ("RaopBridge", False),
        ("CastBridge", False),
        ("UPnPBridge", False),
    ],
)
def test_only_a_player_of_its_own_glides_its_volume(device_model: str, glides: bool) -> None:
    """A device that uses squeezelite as a second protocol offers no smooth volume transitions."""
    player, _mass = _connected_player(device_model)

    assert (PlayerFeature.SMOOTH_VOLUME in player.supported_features) is glides


@pytest.mark.parametrize("device_model", ["SqueezeLite", "WiiM Player"])
def test_the_protocol_groups_no_players_itself(device_model: str) -> None:
    """A group of squeezelite players is one of their Sendspin outputs, never of the protocol."""
    player, _mass = _connected_player(device_model)

    assert PlayerFeature.SET_MEMBERS not in player.supported_features
    assert player.can_group_with == set()
    assert player.group_members == []
    assert player.synced_to is None
    assert player.native_grouping_requires_own_stream is False


async def test_play_media_plays_the_stream_of_the_player_itself() -> None:
    """A player on its own gets its own stream, in its own codec, started once it is buffered."""
    player, mass = _connected_player()
    mass.player_queues.get.return_value = None
    mass.streams.resolve_stream_url = AsyncMock(
        return_value="http://127.0.0.1:8097/single/s1/queue_1/q2/aa:bb:cc:dd:ee:ff.flac"
    )
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        title="Track",
        source_id="queue_1",
        queue_item_id="q2",
        duration=198,
    )

    await player.play_media(media)

    mass.streams.resolve_stream_url.assert_awaited_once_with("aa:bb:cc:dd:ee:ff", media)
    cast("MagicMock", player.client).play_url.assert_awaited_once_with(
        url="http://127.0.0.1:8097/single/s1/queue_1/q2/aa:bb:cc:dd:ee:ff.flac",
        mime_type="audio/flac",
        metadata={
            "item_id": "library://track/1",
            "title": "Track",
            "album": "",
            "artist": "",
            "image_url": "",
            "duration": 198,
            "source_id": "queue_1",
            "queue_item_id": "q2",
        },
        enqueue=False,
        send_flush=True,
        autostart=False,
        stream_threshold=64,
        output_threshold=20,
    )


async def test_play_media_reports_the_new_item_once_it_returns() -> None:
    """The queue reads the player's media as play_media returns, before the client's event."""
    player, mass = _connected_player()
    client = cast("MagicMock", player.client)
    client.state = SlimPlayerState.PLAYING
    client.volume_level = 20
    client.muted = False
    client.current_media = MediaDetails(
        url="http://127.0.0.1:8097/single/s1/queue_1/q1/aa:bb:cc:dd:ee:ff.flac",
        metadata=cast("MediaMetadata", {"source_id": "queue_1", "queue_item_id": "q1"}),
    )
    player.update_attributes()

    async def _play_url(**kwargs: object) -> None:
        # the client reports a flushed stream's replacement as current right away
        client.current_media = MediaDetails(
            url=cast("str", kwargs["url"]), metadata=cast("MediaMetadata", kwargs["metadata"])
        )

    client.play_url = AsyncMock(side_effect=_play_url)
    mass.player_queues.get.return_value = None
    mass.streams.resolve_stream_url = AsyncMock(
        return_value="http://127.0.0.1:8097/single/s2/queue_1/q2/aa:bb:cc:dd:ee:ff.flac"
    )

    await player.play_media(
        PlayerMedia(
            uri="library://track/2",
            media_type=MediaType.TRACK,
            source_id="queue_1",
            queue_item_id="q2",
        )
    )

    assert player.current_media is not None
    assert player.current_media.queue_item_id == "q2"


async def test_a_screen_gets_no_null_for_what_is_not_known() -> None:
    """A SqueezePlay stops drawing its screen on a null album, artist or cover."""
    player, mass = _connected_player()
    client = cast("MagicMock", player.client)
    mass.player_queues.get.return_value = None
    url = "http://127.0.0.1:8097/single/s1/queue_1/q2/aa:bb:cc:dd:ee:ff.flac"
    mass.streams.resolve_stream_url = AsyncMock(return_value=url)

    async def _play_url(**kwargs: object) -> None:
        client.current_media = MediaDetails(
            url=url, metadata=cast("MediaMetadata", kwargs["metadata"])
        )

    client.play_url = AsyncMock(side_effect=_play_url)

    await player.play_media(
        PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO, title="Station")
    )

    item = cast("dict[str, Any]", menu_item_from_media_details(client.current_media))
    assert (item["track"], item["album"], item["artist"], item["icon"]) == ("Station", "", "", "")
    # the protocol itself still reports that they are not known
    assert (media := player.current_media) is not None
    assert (media.album, media.artist, media.image_url) == (None, None, None)


# ---------------------------------------------------------------- Sendspin bridge


def _player_with_bridge(*, owns_stream: bool = True) -> tuple[SqueezelitePlayer, MagicMock]:
    """Return a player whose Sendspin bridge has, or does not have, its stream on the player."""
    player, _mass = _player_with_mocked_mass()
    player.client = MagicMock(player_id="p1")
    player.sendspin_bridge = bridge = MagicMock(owns_stream=owns_stream)
    return player, bridge


@pytest.mark.parametrize("owns_stream", [True, False])
async def test_a_stream_of_the_bridge_is_started_by_the_bridge(owns_stream: bool) -> None:
    """The bridge starts its stream at an instant of its timeline, the player would start it now."""
    player, _bridge = _player_with_bridge(owns_stream=owns_stream)
    use_real_create_task(cast("MagicMock", player.mass))
    client = cast("MagicMock", player.client)
    client.jiffies = 1234
    client.unpause_at = AsyncMock()
    event = SlimEvent(type=SlimEventType.PLAYER_BUFFER_READY, player_id="p1")

    player.handle_slim_event(event)
    await asyncio.sleep(0)

    if owns_stream:
        client.unpause_at.assert_not_awaited()
    else:
        client.unpause_at.assert_awaited_once_with(1234)


@pytest.mark.parametrize("owns_stream", [True, False])
def test_the_position_of_a_bridge_stream_is_not_that_of_the_protocol(owns_stream: bool) -> None:
    """The elapsed time of the protocol does not follow a bridge stream."""
    player, _bridge = _player_with_bridge(owns_stream=owns_stream)
    cast("MagicMock", player.client).elapsed_seconds = 42.0
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_elapsed_time = 0
    event = SlimEvent(type=SlimEventType.PLAYER_HEARTBEAT, player_id="p1")

    with patch.object(player, "update_state"):
        player.handle_slim_event(event)

    assert player._attr_elapsed_time == (0 if owns_stream else 42.0)


@pytest.mark.parametrize("owns_stream", [True, False])
def test_a_bridge_stream_is_no_media_of_the_protocol(owns_stream: bool) -> None:
    """The protocol reports that it plays, but not what: that is what Sendspin shows."""
    provider = MagicMock(instance_id="squeezelite")
    provider.mass.config.get_base_protocol_config.return_value = MagicMock()
    client = MagicMock(
        device_model="SqueezeLite",
        max_sample_rate=96000,
        state=SlimPlayerState.PLAYING,
        volume_level=20,
        muted=False,
    )
    client.current_media.metadata = {"item_id": "library://track/1", "title": "Before"}
    player = SqueezelitePlayer(provider, "aa:bb:cc:dd:ee:ff", client)
    player.sendspin_bridge = MagicMock(owns_stream=owns_stream)

    player.update_attributes()

    assert player.playback_state == PlaybackState.PLAYING
    if owns_stream:
        assert player.current_media is None
    else:
        assert player.current_media is not None
        assert player.current_media.title == "Before"


def test_a_track_change_of_the_player_goes_to_its_bridge() -> None:
    """The stream of a bridge plays on from track to track: the bridge shows what plays now."""
    player, bridge = _player_with_bridge()

    player.on_player_media_updated()

    bridge.update_now_playing.assert_called_once_with()
    # without a bridge there is nothing to tell
    player.sendspin_bridge = None
    player.on_player_media_updated()


async def test_a_stream_of_the_protocol_takes_the_player_back_from_its_bridge() -> None:
    """Before the protocol plays on its player, the bridge that plays on it lets go."""
    player, bridge = _player_with_bridge()
    mass = cast("MagicMock", player.mass)
    player._provider = MagicMock(mass=mass)
    mass.streams.resolve_stream_url = AsyncMock(return_value="http://127.0.0.1:8097/x.flac")
    steps = MagicMock()
    steps.attach_mock(bridge.stop_streaming, "bridge")
    play_url = AsyncMock()
    steps.attach_mock(play_url, "play_url")

    with (
        patch.object(player, "_handle_play_url_for_slimplayer", new=play_url),
        patch.object(player, "update_state"),
    ):
        await player.play_media(
            PlayerMedia(uri="fake://x", media_type=MediaType.TRACK, source_id="queue_1")
        )

    assert [step[0] for step in steps.mock_calls] == ["bridge", "play_url"]


async def test_a_stop_of_the_protocol_ends_the_stream_of_its_bridge() -> None:
    """The bridge gives the player back and leaves its session, then the player is stopped."""
    provider = MagicMock(instance_id="squeezelite")
    provider.mass.config.get_base_protocol_config.return_value = MagicMock()
    use_real_create_task(provider.mass)
    client = MagicMock(device_model="SqueezeLite", max_sample_rate=96000)
    client.stop = AsyncMock()
    player = SqueezelitePlayer(provider, "aa:bb:cc:dd:ee:ff", client)
    player.update_state = MagicMock()  # type: ignore[misc,method-assign]
    player.sendspin_bridge = bridge = MagicMock()
    steps = MagicMock()
    steps.attach_mock(bridge.stop_streaming, "bridge")
    steps.attach_mock(client.stop, "client")

    await player.stop()

    assert steps.mock_calls == [call.bridge(), call.client()]


def test_a_stream_that_takes_the_player_over_ends_the_position_of_the_protocol() -> None:
    """The protocol reports no position of its own under a stream that takes the player over."""
    player, _mass = _player_with_mocked_mass()
    player._attr_elapsed_time = 80.0
    player._attr_elapsed_time_last_updated = time.time() - 80
    started = time.time()

    player.release_native_playback()

    assert player._attr_elapsed_time == 0
    assert started <= player._attr_elapsed_time_last_updated <= time.time()


@pytest.mark.parametrize(
    ("event_data", "command"),
    [
        ("button fwd", "cmd_next_track"),
        ("button jump_fwd", "cmd_next_track"),
        ("button rew", "cmd_previous_track"),
        ("button jump_rew", "cmd_previous_track"),
    ],
)
@pytest.mark.parametrize(
    ("target", "commanded"), [("living_room", "living_room"), (None, "kitchen")]
)
async def test_buttons_act_on_the_player_that_leads_the_sendspin_group(
    event_data: str, command: str, target: str | None, commanded: str
) -> None:
    """Skip buttons control their player or active Sendspin leader through player commands."""
    player, bridge = _player_with_bridge()
    mass = cast("MagicMock", player.mass)
    player._player = MagicMock(player_id="kitchen")
    player.logger = MagicMock()
    bridge.transport_command_target.return_value = target
    mass.players.cmd_next_track = AsyncMock()
    mass.players.cmd_previous_track = AsyncMock()
    mass.player_queues.next = AsyncMock()
    mass.player_queues.previous = AsyncMock()
    event = SlimEvent(type=SlimEventType.PLAYER_BTN_EVENT, player_id="p1", data=event_data)

    await player._handle_player_cli_event(event)

    mass.player_queues.get_active_queue.assert_called_once_with(commanded)
    getattr(mass.players, command).assert_awaited_once_with(commanded)
    other = "cmd_previous_track" if command == "cmd_next_track" else "cmd_next_track"
    getattr(mass.players, other).assert_not_called()
    mass.player_queues.next.assert_not_called()
    mass.player_queues.previous.assert_not_called()


@pytest.mark.parametrize(
    ("target", "queue_of"), [("living_room", "living_room"), (None, "kitchen")]
)
def test_the_client_shows_repeat_and_shuffle_of_the_queue_it_plays(
    target: str | None, queue_of: str
) -> None:
    """While the player plays for its bridge, that is the queue of its Sendspin group."""
    player, bridge = _player_with_bridge()
    mass = cast("MagicMock", player.mass)
    player._player = MagicMock(player_id="kitchen")
    bridge.transport_command_target.return_value = target
    queue = mass.player_queues.get_active_queue.return_value
    queue.repeat_mode = RepeatMode.ONE
    queue.shuffle_enabled = True
    client = cast("MagicMock", player.client)
    client.extra_data = {"playlist repeat": 0, "playlist shuffle": 0}

    player.on_player_media_updated()

    mass.player_queues.get_active_queue.assert_called_once_with(queue_of)
    assert client.extra_data == {"playlist repeat": 1, "playlist shuffle": 1}
    client.signal_update.assert_called_once_with()


def _queue_of_a_player_alone(player: SqueezelitePlayer) -> MagicMock:
    """Return the queue of the player itself, for a player without a Sendspin bridge."""
    mass = cast("MagicMock", player.mass)
    player._player = MagicMock(player_id="kitchen")
    player.sendspin_bridge = None
    player.logger = MagicMock()
    player.client = MagicMock(extra_data={})
    mass.player_queues.set_repeat = AsyncMock()
    mass.player_queues.set_shuffle = AsyncMock()
    return cast("MagicMock", mass.player_queues.get_active_queue.return_value)


def _cli_event(data: str) -> SlimEvent:
    """Return a CLI request aioslimproto passes on for the client."""
    return SlimEvent(type=SlimEventType.PLAYER_CLI_EVENT, player_id="p1", data=data)


@pytest.mark.parametrize(
    ("event_data", "before", "after"),
    [
        ("playlist repeat 0", RepeatMode.ONE, RepeatMode.OFF),
        ("playlist repeat 1", RepeatMode.ONE, RepeatMode.ONE),
        ("playlist repeat 2", RepeatMode.OFF, RepeatMode.ALL),
        ("playlist repeat", RepeatMode.OFF, RepeatMode.ONE),
        ("button repeat", RepeatMode.ALL, RepeatMode.OFF),
    ],
)
async def test_a_repeat_from_the_client_sets_its_queue(
    event_data: str, before: RepeatMode, after: RepeatMode
) -> None:
    """A WiiM sets repeat by its LMS number; a button, or a request without one, cycles."""
    player, mass = _player_with_mocked_mass()
    queue = _queue_of_a_player_alone(player)
    queue.repeat_mode = before

    await player._handle_player_cli_event(_cli_event(event_data))

    mass.player_queues.set_repeat.assert_awaited_once_with(queue.queue_id, after)
    assert player.client.extra_data == {"playlist repeat": REPEATMODE_MAP[after]}


@pytest.mark.parametrize(
    ("event_data", "before", "after"),
    [
        ("playlist shuffle 0", True, False),
        ("playlist shuffle 1", True, True),
        ("playlist shuffle 2", False, True),
        ("playlist shuffle", True, False),
        ("button shuffle", False, True),
    ],
)
async def test_a_shuffle_from_the_client_sets_its_queue(
    event_data: str, before: bool, after: bool
) -> None:
    """A WiiM sets shuffle by its LMS number; a button, or a request without one, toggles."""
    player, mass = _player_with_mocked_mass()
    queue = _queue_of_a_player_alone(player)
    queue.shuffle_enabled = before

    await player._handle_player_cli_event(_cli_event(event_data))

    mass.player_queues.set_shuffle.assert_awaited_once_with(queue.queue_id, after)
    assert player.client.extra_data == {"playlist shuffle": int(after)}


def _button_event(data: dict[str, int | str]) -> SlimEvent:
    """Return a button event aioslimproto passes on for the device."""
    return SlimEvent(type=SlimEventType.PLAYER_BTN_EVENT, player_id="p1", data=data)


@pytest.mark.parametrize(
    ("data", "target", "command", "played"),
    [
        ({"type": "butn", "timestamp": 1, "button": ButtonCode.PLAY}, None, "cmd_play", "kitchen"),
        ({"type": "ir", "timestamp": 1, "code": RemoteCode.PLAY}, None, "cmd_play", "kitchen"),
        (
            {"type": "ir", "timestamp": 1, "code": RemoteCode.PAUSE},
            None,
            "cmd_play_pause",
            "kitchen",
        ),
        (
            {"type": "butn", "timestamp": 1, "button": ButtonCode.PAUSE},
            "living_room",
            "cmd_play_pause",
            "living_room",
        ),
    ],
)
async def test_play_or_pause_passed_on_by_the_device_goes_to_its_player(
    data: dict[str, int | str], target: str | None, command: str, played: str
) -> None:
    """Play plays and pause toggles, on the leader of its group while it plays for its bridge."""
    player, bridge = _player_with_bridge()
    mass = cast("MagicMock", player.mass)
    player._player = MagicMock(player_id="kitchen")
    bridge.transport_command_target.return_value = target
    mass.players.cmd_play = AsyncMock()
    mass.players.cmd_play_pause = AsyncMock()

    await player._handle_player_button_event(_button_event(data))

    getattr(mass.players, command).assert_awaited_once_with(played)
    other = "cmd_play" if command == "cmd_play_pause" else "cmd_play_pause"
    getattr(mass.players, other).assert_not_called()


@pytest.mark.parametrize(
    "data",
    [
        {"type": "knob", "timestamp": 1, "position": 5, "sync": 0},
        {"type": "butn", "timestamp": 1, "button": ButtonCode.PRESET_1},
        {"type": "ir", "timestamp": 1, "code": RemoteCode.FORWARD},
    ],
)
async def test_other_buttons_of_the_device_do_nothing(
    data: dict[str, int | str], caplog: pytest.LogCaptureFixture
) -> None:
    """A knob or a button without a meaning for Music Assistant is no failure either."""
    player, mass = _player_with_mocked_mass()
    use_real_create_task(mass)
    player._player = MagicMock(player_id="kitchen")
    player.logger = MagicMock()
    player.sendspin_bridge = None
    mass.players.cmd_play = AsyncMock()
    mass.players.cmd_play_pause = AsyncMock()

    player.handle_slim_event(_button_event(data))
    await asyncio.sleep(0)

    mass.players.cmd_play.assert_not_called()
    mass.players.cmd_play_pause.assert_not_called()
    assert "Exception in task" not in caplog.text


async def test_a_play_from_the_device_that_fails_is_logged() -> None:
    """A play the player controller refuses does not fail the event of the device."""
    player, mass = _player_with_mocked_mass()
    player._player = MagicMock(player_id="kitchen")
    player._player.name = "Kitchen"
    player.logger = MagicMock()
    player.sendspin_bridge = None
    mass.players.cmd_play = AsyncMock(side_effect=PlayerUnavailableError("unavailable"))

    await player._handle_player_button_event(
        _button_event({"type": "butn", "timestamp": 1, "button": ButtonCode.PLAY})
    )

    player.logger.warning.assert_called_once()
    assert player.logger.warning.call_args.args[1] == "Kitchen"


async def test_the_bridge_is_evaluated_when_the_config_of_the_protocol_is_loaded() -> None:
    """Every attach and config change brings the Sendspin bridge in line."""
    player, mass = _player_with_mocked_mass()
    use_real_create_task(mass)

    with (
        patch.object(player, "_set_preset_items", new=AsyncMock()),
        patch.object(player, "_set_display", new=AsyncMock()),
        patch(
            "music_assistant.providers.squeezelite.player.evaluate_bridge_of", new=AsyncMock()
        ) as evaluate,
    ):
        await player.on_config_updated()
        await asyncio.sleep(0)

    evaluate.assert_awaited_once_with(mass, "p1")


async def test_a_protocol_that_is_removed_takes_its_bridge_client_along() -> None:
    """The Sendspin protocol of the bridge is removed with the protocol it rides on."""
    player, _mass = _player_with_mocked_mass()
    player._provider = MagicMock()
    player._provider.bridge_manager.remove_bridge = remove_bridge = AsyncMock()

    await player.on_remove()

    remove_bridge.assert_awaited_once_with("p1", permanent=True)


# ---------------------------------------------------------------- delivered format

FLAC_96_24 = AudioFormat(content_type=ContentType.FLAC, sample_rate=96000, bit_depth=24)
MP3_44_16 = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16)
QUEUE_ITEM_METADATA = {"title": "One", "source_id": "queue_1", "queue_item_id": "item_1"}
# a source with no known codec or bitrate, so the tests of the stream format see only that
UNKNOWN_SOURCE = AudioFormat()


def _player_streamed(
    outputs: list[AudioOutputDetails] | None, **metadata: str | None
) -> SqueezelitePlayer:
    """
    Return a player that plays a queue item, with the outputs recorded for its stream.

    :param outputs: The outputs the stream controller recorded for the queue item, None
        when it recorded none.
    :param metadata: Metadata of the stream on the player, over that of the queue item.
    """
    player, mass = _player_with_mocked_mass()
    use_real_create_task(mass)
    player._player = MagicMock(player_id="pl_p1")
    player.client = MagicMock(player_id="p1", update_metadata=AsyncMock())
    player.client.current_media.metadata = {**QUEUE_ITEM_METADATA, **metadata}
    queue_item = MagicMock()
    queue_item.streamdetails.audio_format = UNKNOWN_SOURCE
    queue_item.streamdetails.audio_processing = (
        None if outputs is None else AudioProcessingChain(outputs=outputs)
    )
    mass.player_queues.get_item.side_effect = lambda queue_id, item_id: (
        queue_item if (queue_id, item_id) == ("queue_1", "item_1") else None
    )
    # what the player makes of the state of its client is not what these tests are about
    for method in ("update_attributes", "update_state", "_store_volume"):
        setattr(player, method, MagicMock())
    return player


async def _report_update(player: SqueezelitePlayer) -> None:
    """Let the client of a player report an update, and the tasks it starts run."""
    player.handle_slim_event(SlimEvent(type=SlimEventType.PLAYER_UPDATED, player_id="p1"))
    await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("output_format", "quality"),
    [
        (FLAC_96_24, {"samplerate": "96000", "samplesize": "24"}),
        # a lossy stream has no bit depth, as LMS reports it
        (MP3_44_16, {"samplerate": "44100"}),
    ],
)
async def test_the_player_reports_the_format_it_is_streamed(
    output_format: AudioFormat, quality: dict[str, str]
) -> None:
    """Clients of the player (e.g. a WiiM) show the format the stream to the player is in."""
    player = _player_streamed(
        [
            AudioOutputDetails(player_ids=["other"], output_format=FLAC_96_24),
            AudioOutputDetails(player_ids=["another", "pl_p1"], output_format=output_format),
        ]
    )

    await _report_update(player)

    # the whole metadata goes along: the update replaces it
    cast("AsyncMock", player.client.update_metadata).assert_awaited_once_with(
        {**QUEUE_ITEM_METADATA, **quality}
    )


@pytest.mark.parametrize(
    ("source", "quality"),
    [
        (
            AudioFormat(content_type=ContentType.MP3, bit_rate=320),
            {"type": "mp3", "bitrate": "320kbps"},
        ),
        # a container names the codec it holds
        (
            AudioFormat(content_type=ContentType.M4A, codec_type=ContentType.AAC, bit_rate=256),
            {"type": "aac", "bitrate": "256kbps"},
        ),
        # a lossless source of no known bitrate
        (AudioFormat(content_type=ContentType.FLAC), {"type": "flac"}),
        (UNKNOWN_SOURCE, {}),
    ],
    ids=["mp3", "m4a_aac", "flac", "unknown"],
)
async def test_the_player_reports_the_codec_and_bitrate_of_the_source(
    source: AudioFormat, quality: dict[str, str]
) -> None:
    """Now Playing shows the codec and bitrate of the source, as on LMS."""
    player = _player_streamed([AudioOutputDetails(player_ids=["pl_p1"], output_format=FLAC_96_24)])
    queue_item = player.mass.player_queues.get_item("queue_1", "item_1")
    cast("MagicMock", queue_item).streamdetails.audio_format = source

    await _report_update(player)

    cast("AsyncMock", player.client.update_metadata).assert_awaited_once_with(
        {**QUEUE_ITEM_METADATA, "samplerate": "96000", "samplesize": "24", **quality}
    )


@pytest.mark.parametrize(
    ("outputs", "metadata"),
    [
        # the stream of another player was fetched, that of this one not yet
        ([AudioOutputDetails(player_ids=["other"], output_format=FLAC_96_24)], {}),
        # nothing recorded for the queue item
        (None, {}),
        # what the update of the stream comes back with
        (
            [AudioOutputDetails(player_ids=["pl_p1"], output_format=FLAC_96_24)],
            {"samplerate": "96000", "samplesize": "24"},
        ),
        # a stream that started already: the item restarts in another format, and the
        # update would reach the new stream before it plays
        (
            [AudioOutputDetails(player_ids=["pl_p1"], output_format=FLAC_96_24)],
            {"samplerate": "44100", "samplesize": "16"},
        ),
        # a live source that plays outside a queue
        (
            [AudioOutputDetails(player_ids=["pl_p1"], output_format=FLAC_96_24)],
            {"queue_item_id": None},
        ),
    ],
)
async def test_a_format_that_is_not_known_or_reported_leaves_the_stream_as_it_is(
    outputs: list[AudioOutputDetails] | None, metadata: dict[str, str | None]
) -> None:
    """Without a format recorded for the player, or with that format reported, nothing changes."""
    player = _player_streamed(outputs, **metadata)

    await _report_update(player)

    cast("AsyncMock", player.client.update_metadata).assert_not_called()


async def test_the_stream_of_the_bridge_reports_its_own_format() -> None:
    """While the player plays for its Sendspin bridge, the format of a queue item does not apply."""
    player = _player_streamed([AudioOutputDetails(player_ids=["pl_p1"], output_format=FLAC_96_24)])
    player.sendspin_bridge = MagicMock(owns_stream=True)

    await _report_update(player)

    cast("AsyncMock", player.client.update_metadata).assert_not_called()


# ---------------------------------------------------------------- live stream metadata

LIVE_MEDIA = PlayerMedia(
    uri="library://radio/1",
    media_type=MediaType.RADIO,
    title="Highway Star",
    artist="Deep Purple",
    image_url="https://cdn.example/cover.jpg",
    source_id="queue_1",
    queue_item_id="item_1",
)
# the artwork of a queue item is proxied on the webserver, which a device may not reach at all
OWN_ARTWORK = "http://webserver:8095/imageproxy/abc?size=512&fmt=jpeg"
# what the device is handed instead: the stream server it already fetches its audio from
DEVICE_ARTWORK_URL = "http://streams:8097/imageproxy/abc?size=512&fmt=jpeg"
# a cover the server has to fetch itself, scaled for the screen of the player
PLAYER_ARTWORK_URL = "http://streams:8097/imageproxy/def?size=512&fmt=jpeg"


def _client_of(player: SqueezelitePlayer) -> MagicMock:
    """Return the mocked slimproto client of a player, whose media is always there."""
    return cast("MagicMock", player.client)


def _sent_metadata(player: SqueezelitePlayer) -> dict[str, Any]:
    """Return the metadata the player last handed to its client."""
    update_metadata = cast("AsyncMock", player.client.update_metadata)
    assert update_metadata.await_args is not None
    return cast("dict[str, Any]", update_metadata.await_args.args[0])


def _player_playing_a_radio(
    live: PlayerMedia | None = LIVE_MEDIA, held_item: str = "item_1"
) -> tuple[SqueezelitePlayer, MagicMock]:
    """
    Return a player that plays a radio station, alongside its mocked mass instance.

    :param live: What the player has loaded as its media, None for a player without media.
    :param held_item: The queue item the player holds the media of.
    """
    player, mass = _player_with_mocked_mass()
    use_real_create_task(mass)
    player._player = MagicMock(current_media=live)
    player.client = MagicMock()
    _client_of(player).current_media.metadata = {"title": "Station", "queue_item_id": held_item}
    player.client.update_metadata = AsyncMock()
    mass.webserver.base_url = "http://webserver:8095"
    mass.streams.base_url = "http://streams:8097"
    mass.metadata.get_image_url.return_value = PLAYER_ARTWORK_URL
    # the callback also reports the repeat and shuffle of the queue, which these tests do not
    # exercise: they hand it a queue that reports neither
    mass.player_queues.get_active_queue.return_value = MagicMock(
        repeat_mode=RepeatMode.OFF, shuffle_enabled=False
    )
    return player, mass


async def test_a_live_stream_hands_its_title_and_cover_to_the_player() -> None:
    """A radio changes title under one media item: the player is told what it carries now."""
    player, mass = _player_playing_a_radio()

    player.on_player_media_updated()
    await asyncio.sleep(0)

    metadata = _sent_metadata(player)
    assert (metadata["title"], metadata["artist"]) == ("Highway Star", "Deep Purple")
    # a cover the device cannot fetch itself (https) is served by this server, on the stream
    # server, scaled for the screen of the player
    assert metadata["image_url"] == PLAYER_ARTWORK_URL
    assert mass.metadata.get_image_url.call_args.args[0].path == "https://cdn.example/cover.jpg"
    assert mass.metadata.get_image_url.call_args.kwargs["size"] == PLAYER_ARTWORK_SIZE
    # the media of the client is left alone: the library replaces its contents
    assert _client_of(player).current_media.metadata["title"] == "Station"


async def test_the_cover_of_a_queue_item_moves_to_the_stream_server() -> None:
    """The artwork of a queue item is on our webserver, which the device may not reach at all."""
    player, mass = _player_playing_a_radio(
        PlayerMedia(
            uri="library://radio/1",
            media_type=MediaType.RADIO,
            title="Station",
            source_id="queue_1",
            queue_item_id="item_1",
            image_url=OWN_ARTWORK,
        )
    )

    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player)["image_url"] == DEVICE_ARTWORK_URL
    # ours is reused, not proxied a second time
    mass.metadata.get_image_url.assert_not_called()


async def test_a_cover_the_device_can_fetch_is_left_alone() -> None:
    """Plain http is what the device speaks itself: that cover needs no hop through the proxy."""
    player, mass = _player_playing_a_radio(
        PlayerMedia(
            uri="library://radio/1",
            media_type=MediaType.RADIO,
            title="Station",
            source_id="queue_1",
            queue_item_id="item_1",
            image_url="http://cdn.example/cover.jpg",
        )
    )

    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player)["image_url"] == "http://cdn.example/cover.jpg"
    mass.metadata.get_image_url.assert_not_called()


async def test_a_playing_track_is_not_rewritten() -> None:
    """A track carries what it carries: its media is not replaced, least of all while the next one buffers."""
    player, _mass = _player_playing_a_radio(
        PlayerMedia(
            uri="library://track/1",
            media_type=MediaType.TRACK,
            title="Highway Star",
            artist="Deep Purple",
            source_id="queue_1",
            queue_item_id="item_1",
        )
    )
    update_metadata = cast("AsyncMock", player.client.update_metadata)

    player.on_player_media_updated()
    await asyncio.sleep(0)

    update_metadata.assert_not_awaited()


@pytest.mark.parametrize(
    ("media_type", "queue_id"),
    [(MediaType.RADIO, "queue_1"), (MediaType.TRACK, "queue_2")],
    ids=["station_after_it", "track_of_another_queue"],
)
async def test_a_continuous_stream_gets_only_the_tracks_it_carries(
    media_type: MediaType, queue_id: str
) -> None:
    """What plays next to or after a continuous stream is not written onto that stream."""
    player, _mass = _player_playing_a_radio(
        PlayerMedia(
            uri="library://item/2",
            media_type=media_type,
            title="Highway Star",
            source_id=queue_id,
            queue_item_id="item_2",
        )
    )
    held = _client_of(player).current_media
    held.url = "http://streams:8097/flow/session/queue_1/item_1/player_1.flac"
    held.metadata["source_id"] = "queue_1"

    player.on_player_media_updated()
    await asyncio.sleep(0)

    cast("AsyncMock", player.client.update_metadata).assert_not_awaited()


async def test_a_track_without_a_cover_has_our_logo_in_a_continuous_stream() -> None:
    """The cover of the track before it does not stay, and the device can fetch the logo."""
    player, mass = _player_playing_a_radio(
        PlayerMedia(
            uri="library://track/2",
            media_type=MediaType.TRACK,
            title="Highway Star",
            source_id="queue_1",
            queue_item_id="item_2",
        )
    )
    held = _client_of(player).current_media
    held.url = "http://streams:8097/flow/session/queue_1/item_1/player_1.flac"
    held.metadata |= {"source_id": "queue_1", "image_url": DEVICE_ARTWORK_URL}

    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player)["image_url"] == PLAYER_ARTWORK_URL
    assert mass.metadata.get_image_url.call_args.args[0].path == MASS_LOGO_ONLINE


async def test_a_station_without_an_artist_clears_the_one_of_before() -> None:
    """A station that sends no ICY titles must not keep the artist of the previous station."""
    player, _mass = _player_playing_a_radio(
        PlayerMedia(
            uri="library://radio/1",
            media_type=MediaType.RADIO,
            title="Radiostation",
            source_id="queue_1",
            queue_item_id="item_1",
        )
    )

    player.on_player_media_updated()
    await asyncio.sleep(0)

    metadata = _sent_metadata(player)
    assert metadata["artist"] == ""
    # without a cover the one that is there stays: a device does not repaint what it loses
    assert "image_url" not in metadata


async def test_a_title_that_did_not_change_is_not_sent_again() -> None:
    """The callback also fires for our own change: only a stream that moved may repaint again."""
    player, _mass = _player_playing_a_radio()
    _client_of(player).current_media.metadata = {
        "title": LIVE_MEDIA.title,
        "artist": LIVE_MEDIA.artist,
        "image_url": PLAYER_ARTWORK_URL,
        "queue_item_id": "item_1",
    }
    update_metadata = cast("AsyncMock", player.client.update_metadata)

    player.on_player_media_updated()
    await asyncio.sleep(0)

    update_metadata.assert_not_awaited()
    cast("MagicMock", player.player).current_media = PlayerMedia(
        uri="library://radio/1",
        media_type=MediaType.RADIO,
        title="Space Truckin'",
        artist="Deep Purple",
        image_url="https://cdn.example/cover.jpg",
        source_id="queue_1",
        queue_item_id="item_1",
    )
    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player)["title"] == "Space Truckin'"


async def test_the_item_that_plays_next_gets_no_live_title() -> None:
    """A player that buffered the next item holds media that carries something else entirely."""
    player, _mass = _player_playing_a_radio(held_item="item_2")
    update_metadata = cast("AsyncMock", player.client.update_metadata)

    player.on_player_media_updated()
    await asyncio.sleep(0)

    update_metadata.assert_not_awaited()
    # once that item is the one that plays, its own live title goes to the player again
    _client_of(player).current_media.metadata["queue_item_id"] = "item_1"
    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player)["title"] == LIVE_MEDIA.title


# a track of a live source such as Spotify Connect, which is no queue item
SOURCE_TRACK = PlayerMedia(
    uri="spotify_connect://audio_source/main",
    media_type=MediaType.AUDIO_SOURCE,
    title="Child in Time",
    artist="Deep Purple",
    album="Deep Purple in Rock",
    image_url="https://cdn.example/in-rock.jpg",
    duration=617.6,
    source_id="player_1",
)
# what the client holds of it once its stream is requested
SOURCE_STREAM = {
    "item_id": "spotify_connect://audio_source/main",
    "title": "Spotify Connect",
    "album": "",
    "artist": "",
    "image_url": "",
    "duration": None,
    "source_id": "player_1",
    "queue_item_id": None,
}


async def test_a_live_source_hands_its_track_to_the_player() -> None:
    """The stream of a live source plays on across its tracks: the player is told each one."""
    player, _mass = _player_playing_a_radio(SOURCE_TRACK)
    _client_of(player).current_media.metadata = dict(SOURCE_STREAM)

    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player) == {
        **SOURCE_STREAM,
        "title": "Child in Time",
        "artist": "Deep Purple",
        "album": "Deep Purple in Rock",
        "image_url": PLAYER_ARTWORK_URL,
        "duration": 618,
    }


async def test_a_live_source_clears_what_its_next_track_does_not_tell() -> None:
    """A track without an artist, album, duration or cover must not keep those of the last one."""
    player, _mass = _player_playing_a_radio(
        replace(
            SOURCE_TRACK, title="Jingle", artist=None, album=None, duration=None, image_url=None
        )
    )
    _client_of(player).current_media.metadata = {
        **SOURCE_STREAM,
        "title": "Child in Time",
        "artist": "Deep Purple",
        "album": "Deep Purple in Rock",
        "image_url": PLAYER_ARTWORK_URL,
        "duration": 618,
    }

    player.on_player_media_updated()
    await asyncio.sleep(0)

    sent = _sent_metadata(player)
    assert (sent["title"], sent["artist"], sent["album"], sent["duration"]) == (
        "Jingle",
        "",
        "",
        None,
    )
    assert sent["image_url"] == ""
    # what the player holds then reads back as no cover, not as an empty one
    _client_of(player).current_media.metadata = sent
    player._update_current_media()
    assert player._attr_current_media is not None
    assert player._attr_current_media.image_url is None


@pytest.mark.parametrize(
    "held",
    [
        {"item_id": "http://streams:8097/announcement/player_1.mp3", "source_id": None},
        {"item_id": "http://streams:8097/ugp/group_1.mp3", "source_id": "player_1"},
        {"item_id": "airplay_receiver://audio_source/main", "source_id": "player_1"},
        {"item_id": SOURCE_TRACK.uri},
    ],
    ids=["announcement", "group_stream", "other_source", "bridge_stream"],
)
async def test_a_stream_that_is_not_of_the_live_source_keeps_its_own_details(
    held: dict[str, str | None],
) -> None:
    """None of these streams is a queue item either, so their lack of one tells nothing."""
    player, _mass = _player_playing_a_radio(SOURCE_TRACK)
    _client_of(player).current_media.metadata = {"title": "Something else", **held}
    update_metadata = cast("AsyncMock", player.client.update_metadata)

    player.on_player_media_updated()
    await asyncio.sleep(0)

    update_metadata.assert_not_awaited()


async def test_a_radio_keeps_the_album_and_duration_it_started_with() -> None:
    """Only the title, artist and cover of a station follow what it plays."""
    player, _mass = _player_playing_a_radio(replace(LIVE_MEDIA, album="Machine Head", duration=366))

    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player).keys() == {"title", "artist", "image_url", "queue_item_id"}


async def test_a_radio_without_a_cover_for_its_song_keeps_the_one_it_has() -> None:
    """A station often sends a title alone, its own cover then stays."""
    player, _mass = _player_playing_a_radio(replace(LIVE_MEDIA, image_url=None))
    _client_of(player).current_media.metadata["image_url"] = PLAYER_ARTWORK_URL

    player.on_player_media_updated()
    await asyncio.sleep(0)

    assert _sent_metadata(player)["image_url"] == PLAYER_ARTWORK_URL


async def test_a_live_source_that_resumes_shows_its_track_again() -> None:
    """A resume starts a new stream under the name of the source, with no media update after it."""
    player, mass = _player_playing_a_radio(SOURCE_TRACK)
    cast("MagicMock", player.provider).mass = mass
    client = _client_of(player)
    mass.player_queues.get.return_value = None
    mass.streams.resolve_stream_url = AsyncMock(
        return_value="http://streams:8097/source/s2/player_1/p1.wav"
    )

    async def _play_url(**kwargs: object) -> None:
        client.current_media.metadata = kwargs["metadata"]

    client.play_url = AsyncMock(side_effect=_play_url)

    await player.play_media(
        PlayerMedia(
            uri=SOURCE_TRACK.uri,
            media_type=MediaType.AUDIO_SOURCE,
            title="Spotify Connect",
            source_id="player_1",
        )
    )
    await asyncio.sleep(0)

    assert client.play_url.await_args.kwargs["metadata"] == SOURCE_STREAM
    assert _sent_metadata(player)["title"] == "Child in Time"
