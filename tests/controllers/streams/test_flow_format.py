"""Tests for the flow mode format selection and for what ends a flow stream."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import pytest
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import AudioError, QueueEmpty
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_SURROUND_OUTPUT
from music_assistant.controllers.streams.audio import StreamsAudio, _snap_supported_rate_up
from music_assistant.models.player_protocol import PlayableFormat

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

# --- snap helpers ---


@pytest.mark.parametrize(
    ("target", "supported", "expected"),
    [
        (48000, [44100, 48000, 96000], 48000),  # exact match
        (50000, [44100, 48000, 96000], 96000),  # snap up to next higher
        (200000, [44100, 48000, 96000], 96000),  # no higher; fall back to max
        (88200, [44100, 48000], 44100),  # preserve the source sample-rate family
        (40000, [44100, 48000], 44100),  # snap up to lowest higher
    ],
)
def test_snap_supported_rate_up(target: int, supported: list[int], expected: int) -> None:
    """_snap_supported_rate_up prefers a higher rate, then a source-family divisor."""
    assert _snap_supported_rate_up(target, supported) == expected


# --- select_flow_pcm_format ---


_HIRES_RATES = [(44100, 24), (48000, 24), (88200, 24), (96000, 24), (192000, 24)]


@pytest.mark.parametrize(
    ("supported", "start_rate", "expected"),
    [
        # a player that takes 44.1 and 48 kHz only, such as AirPlay at 24 bit or Sonos S1
        ([(44100, 24), (48000, 24)], 44100, 44100),
        ([(44100, 24), (48000, 24)], 96000, 48000),
        # a player of one fixed rate, such as a universal group
        ([(48000, 16)], 44100, 48000),
        # a hi-res player
        (_HIRES_RATES, 44100, 44100),
        (_HIRES_RATES, 96000, 96000),
    ],
)
@pytest.mark.asyncio
async def test_select_flow_pcm_format_anchors_on_start_track(
    supported: list[tuple[int, int]], start_rate: int, expected: int
) -> None:
    """The flow takes the first track's sample rate, snapped to a rate the player takes."""
    audio = _make_streams_audio()
    player = _make_player(supported=supported)
    streamdetails = _make_streamdetails(sample_rate=start_rate, bit_depth=16)
    fmt = await audio.select_flow_pcm_format(player, start_streamdetails=streamdetails)
    assert fmt.sample_rate == expected


@pytest.mark.asyncio
async def test_select_flow_pcm_format_snaps_up_unsupported_rate() -> None:
    """When the anchor rate isn't supported, the flow snaps up to the next higher rate."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(48000, 24), (96000, 24)])
    streamdetails = _make_streamdetails(sample_rate=44100, bit_depth=16)
    fmt = await audio.select_flow_pcm_format(player, start_streamdetails=streamdetails)
    assert fmt.sample_rate == 48000


@pytest.mark.asyncio
async def test_select_flow_pcm_format_without_start_format_uses_max() -> None:
    """Without start_streamdetails the flow falls back to the player's highest rate."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (96000, 24)])
    fmt = await audio.select_flow_pcm_format(player)
    assert fmt.sample_rate == 96000


@pytest.mark.asyncio
async def test_select_flow_pcm_format_uses_fallback_rate_without_start_format() -> None:
    """A caller-provided fallback rate is used when stream details are unavailable."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    fmt = await audio.select_flow_pcm_format(player, fallback_sample_rate=44100)
    assert fmt.sample_rate == 44100


@pytest.mark.asyncio
async def test_select_flow_pcm_format_takes_the_widest_output() -> None:
    """
    A shared flow opens at the widest member, and a stereo member is downmixed.

    Four channels sits between stereo and 5.1. The flow is six wide, which is
    the stream the stereo member converts on the next read.
    """
    audio = _make_streams_audio()
    surround = _make_player(supported=[(48000, 24)])
    surround.protocol_id = "surround"
    surround.output_codec = ContentType.FLAC
    surround.playable_formats = [
        PlayableFormat(ContentType.FLAC, (48000,), (24,), channels=(2, 4, 6))
    ]
    stereo = _make_player(supported=[(48000, 24)])
    stereo.protocol_id = "stereo"
    stereo.output_codec = ContentType.FLAC
    stereo.playable_formats = [PlayableFormat(ContentType.FLAC, (48000,), (24,), channels=(2,))]

    def _protocol_value(protocol_id: str, key: str, default: str | None = None) -> str | None:
        if key == CONF_SURROUND_OUTPUT and protocol_id == "surround":
            return "5.1"
        return default

    audio.mass.config.get_protocol_value = _protocol_value  # type: ignore[method-assign]
    streamdetails = _make_streamdetails(sample_rate=48000, bit_depth=24, channels=6)
    fmt = await audio.select_flow_pcm_format(
        surround,
        start_streamdetails=streamdetails,
        output_players=(surround, stereo),
    )
    assert fmt.channels == 6

    surround.playable_formats = [PlayableFormat(ContentType.FLAC, (48000,), (24,), channels=(2, 4))]

    def _quad_value(protocol_id: str, key: str, default: str | None = None) -> str | None:
        if key == CONF_SURROUND_OUTPUT and protocol_id == "surround":
            return "4.0"
        return default

    audio.mass.config.get_protocol_value = _quad_value  # type: ignore[method-assign]
    quad = await audio.select_flow_pcm_format(
        surround,
        start_streamdetails=streamdetails,
        output_players=(surround, stereo),
    )
    assert quad.channels == 4


async def test_select_flow_pcm_format_uses_common_output_rates() -> None:
    """A shared flow only selects sample rates supported by every output player."""
    audio = _make_streams_audio()
    leader = _make_player(supported=[(44100, 24), (48000, 24)])
    member = _make_player(supported=[(44100, 16)])
    streamdetails = _make_streamdetails(sample_rate=48000, bit_depth=24)

    fmt = await audio.select_flow_pcm_format(
        leader,
        start_streamdetails=streamdetails,
        output_players=(leader, member),
    )

    assert fmt.sample_rate == 44100


@pytest.mark.asyncio
async def test_select_flow_pcm_format_rejects_outputs_without_common_rate() -> None:
    """A shared flow requires at least one sample rate supported by every output."""
    audio = _make_streams_audio()
    leader = _make_player(supported=[(48000, 24)])
    member = _make_player(supported=[(44100, 16)])

    with pytest.raises(AudioError, match="do not share"):
        await audio.select_flow_pcm_format(
            leader,
            output_players=(leader, member),
        )


@pytest.mark.asyncio
async def test_select_flow_pcm_format_uses_headroom_for_any_output_dsp() -> None:
    """DSP on any shared output requires float headroom for the complete flow."""
    audio = _make_streams_audio()
    leader = _make_player(supported=[(44100, 24), (48000, 24)])
    member = _make_player(supported=[(44100, 24), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=48000, bit_depth=24)

    with patch.object(
        audio,
        "_resolve_player_dsp_config",
        side_effect=(MagicMock(enabled=False), MagicMock(enabled=True)),
    ):
        fmt = await audio.select_flow_pcm_format(
            leader,
            start_streamdetails=streamdetails,
            output_players=(leader, member),
        )

    assert fmt.content_type == ContentType.PCM_F32LE
    assert fmt.bit_depth == 32


# --- bit-depth optimization ---


@pytest.mark.asyncio
async def test_select_flow_pcm_format_uses_source_bit_depth_without_processing() -> None:
    """When no processing is active, the source's bit depth is reused (no F32 upcast)."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=44100, bit_depth=16)
    fmt = await audio.select_flow_pcm_format(player, start_streamdetails=streamdetails)
    assert fmt.bit_depth == 16


@pytest.mark.asyncio
async def test_select_flow_pcm_format_uses_f32_when_crossfade_enabled() -> None:
    """Smartfades requires F32 headroom; bit depth must be 32 regardless of source."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=44100, bit_depth=16)
    fmt = await audio.select_flow_pcm_format(
        player, start_streamdetails=streamdetails, crossfade_enabled=True
    )
    assert fmt.bit_depth == 32


@pytest.mark.asyncio
async def test_select_flow_pcm_format_uses_f32_when_overlay_active() -> None:
    """An active audio overlay requires F32 headroom for clipping-free mixing."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=44100, bit_depth=16)
    fmt = await audio.select_flow_pcm_format(
        player, start_streamdetails=streamdetails, overlay_active=True
    )
    assert fmt.bit_depth == 32


@pytest.mark.asyncio
async def test_select_pcm_format_uses_stereo_f32_for_radio_overlay() -> None:
    """A mixed radio overlay gets float headroom and a stereo pivot."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=44100, bit_depth=16)
    streamdetails.media_type = MediaType.RADIO
    streamdetails.audio_format.channels = 1

    fmt = await audio.select_pcm_format(
        player,
        streamdetails,
        crossfade_enabled=False,
        overlay_active=True,
    )

    assert fmt.content_type == ContentType.PCM_F32LE
    assert fmt.bit_depth == 32
    assert fmt.channels == 2


@pytest.mark.asyncio
async def test_select_pcm_format_folds_surround_source_to_stereo() -> None:
    """A surround source stays stereo while the player has not turned surround output on."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=48000, bit_depth=24, channels=6)

    fmt = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)

    assert fmt.channels == 2


@pytest.mark.asyncio
async def test_select_pcm_format_uses_the_player_layout() -> None:
    """
    A player with surround output on is given that layout for every source.

    Four channels sits between stereo and 5.1. The format the stream is opened
    in is still six, which is what the next item of the same queue is read as.
    """
    audio = _make_streams_audio()
    player = _make_player(supported=[(48000, 24)])
    player.group_members = []
    player.protocol_id = "sendspin_player"
    player.output_codec = ContentType.FLAC
    player.playable_formats = [
        PlayableFormat(ContentType.FLAC, (48000,), (24,), channels=(2, 4, 6))
    ]

    def _protocol_value(_protocol_id: str, key: str, default: str | None = None) -> str | None:
        if key == CONF_SURROUND_OUTPUT:
            return "5.1"
        return default

    audio.mass.config.get_protocol_value = _protocol_value  # type: ignore[method-assign]
    streamdetails = _make_streamdetails(sample_rate=48000, bit_depth=24, channels=6)
    fmt = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)
    assert fmt.channels == 6

    streamdetails.audio_format.channels = 4
    quad = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)
    assert quad.channels == 6

    player.group_members = ["sendspin_player", "stereo_player"]
    grouped = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)
    assert grouped.channels == 6


@pytest.mark.asyncio
async def test_select_pcm_format_keeps_mono_source_mono() -> None:
    """A mono source is not widened when no processing stage needs a stereo pivot."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=48000, bit_depth=24, channels=1)

    fmt = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)

    assert fmt.channels == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dsp_stage", "content_type"),
    [(True, ContentType.PCM_F32LE), (False, ContentType.PCM_S16LE)],
)
async def test_select_pcm_format_uses_f32_for_the_dsp_stage_while_the_dsp_is_live(
    dsp_stage: bool, content_type: ContentType
) -> None:
    """Only a stream that can get the DSP stage gets float headroom while the DSP is live."""
    audio = _make_streams_audio()
    audio.mass.loop.time = MagicMock(return_value=1000.0)  # type: ignore[method-assign]
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    player.player.player_id = "player-1"
    audio.mark_dsp_live("player-1")
    streamdetails = _make_streamdetails(sample_rate=44100, bit_depth=16)

    fmt = await audio.select_pcm_format(
        player, streamdetails, crossfade_enabled=False, dsp_stage=dsp_stage
    )

    assert fmt.content_type == content_type


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_rate", "expected"),
    [(44100, 44100), (48000, 48000), (96000, 48000), (22050, 44100)],
    ids=["supported", "highest-supported", "above-every-rate", "below-every-rate"],
)
async def test_an_item_is_read_at_the_highest_rate_its_player_takes_up_to_its_source(
    source_rate: int, expected: int
) -> None:
    """A source is never upsampled, unless it is below every rate its player takes."""
    audio = _make_streams_audio()
    audio.mass.config.get_protocol_value = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda _id, _key, default=None: default
    )
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(sample_rate=source_rate, bit_depth=16)

    pcm_format = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)

    assert pcm_format.sample_rate == expected
    assert audio.item_output_format(ContentType.WAV, player, streamdetails).sample_rate == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("crossfade", [False, True], ids=["plain", "crossfade"])
@pytest.mark.parametrize(
    ("supported", "source_rate", "source_depth"),
    [
        ([(44100, 16), (48000, 24)], 44100, 16),
        ([(44100, 16), (48000, 24)], 48000, 24),
        ([(44100, 16), (48000, 24)], 96000, 24),
        ([(44100, 16), (48000, 24)], 22050, 16),
        ([(44100, 16), (48000, 16), (96000, 24), (192000, 24)], 96000, 24),
        ([(44100, 16), (48000, 16), (96000, 24), (192000, 24)], 48000, 24),
        ([(48000, 16)], 44100, 24),
    ],
)
async def test_the_format_of_an_item_is_known_before_its_stream_is_asked_for(
    supported: list[tuple[int, int]], source_rate: int, source_depth: int, crossfade: bool
) -> None:
    """The format worked out beforehand is the one the stream of the item is encoded in."""
    audio = _make_streams_audio()
    audio.mass.config.get_protocol_value = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda _id, _key, default=None: default
    )
    player = _make_player(supported=supported)
    streamdetails = _make_streamdetails(sample_rate=source_rate, bit_depth=source_depth)
    streamdetails.audio_format.content_type = ContentType.FLAC

    pcm_format = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=crossfade)
    sent_in = await audio.get_output_format(
        "wav",
        player,
        pcm_format.sample_rate,
        pcm_format.bit_depth,
        streamdetails.media_type,
        source_depth,
    )

    assert audio.item_output_format(ContentType.WAV, player, streamdetails) == sent_in


@pytest.mark.asyncio
async def test_select_flow_pcm_format_uses_f32_when_volume_normalization_active() -> None:
    """Active volume normalization on the start track triggers F32 headroom."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(
        sample_rate=44100,
        bit_depth=16,
        volume_normalization_mode=VolumeNormalizationMode.MEASUREMENT_ONLY,
    )
    fmt = await audio.select_flow_pcm_format(player, start_streamdetails=streamdetails)
    assert fmt.bit_depth == 32


@pytest.mark.asyncio
async def test_select_flow_pcm_format_uses_f32_when_no_start_streamdetails() -> None:
    """Without streamdetails we conservatively fall back to F32."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (96000, 24)])
    fmt = await audio.select_flow_pcm_format(player)
    assert fmt.bit_depth == 32


# --- select_pcm_format (AUDIO_SOURCE passthrough) ---


@pytest.mark.asyncio
async def test_select_pcm_format_audio_source_passthrough_when_supported() -> None:
    """AUDIO_SOURCE keeps source rate/bit depth/channels even with smartfades requested."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24), (96000, 24)])
    streamdetails = _make_streamdetails(
        sample_rate=48000, bit_depth=24, channels=1, media_type=MediaType.AUDIO_SOURCE
    )
    fmt = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=True)
    assert fmt.sample_rate == 48000
    assert fmt.bit_depth == 24
    assert fmt.channels == 1


@pytest.mark.asyncio
async def test_select_pcm_format_audio_source_snaps_down_unsupported_rate() -> None:
    """AUDIO_SOURCE snaps the sample rate down when the player can't accept the source rate."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(
        sample_rate=88200, bit_depth=24, media_type=MediaType.AUDIO_SOURCE
    )
    fmt = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)
    assert fmt.sample_rate == 48000
    assert fmt.bit_depth == 24


@pytest.mark.asyncio
async def test_select_pcm_format_audio_source_falls_back_to_min_supported() -> None:
    """When the source rate is below every supported rate, fall back to the player's lowest."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(
        sample_rate=22050, bit_depth=16, media_type=MediaType.AUDIO_SOURCE
    )
    fmt = await audio.select_pcm_format(player, streamdetails, crossfade_enabled=False)
    assert fmt.sample_rate == 44100


# --- select_flow_pcm_format (AUDIO_SOURCE passthrough) ---


@pytest.mark.asyncio
async def test_select_flow_pcm_format_audio_source_passes_the_source_through() -> None:
    """AUDIO_SOURCE as start item passes the source through."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24), (96000, 24)])
    streamdetails = _make_streamdetails(
        sample_rate=44100, bit_depth=16, media_type=MediaType.AUDIO_SOURCE
    )
    fmt = await audio.select_flow_pcm_format(
        player, start_streamdetails=streamdetails, crossfade_enabled=True
    )
    assert fmt.sample_rate == 44100
    assert fmt.bit_depth == 16
    assert fmt.channels == 2


@pytest.mark.asyncio
async def test_select_flow_pcm_format_audio_source_preserves_mono() -> None:
    """AUDIO_SOURCE keeps source channels — no forced stereo widening."""
    audio = _make_streams_audio()
    player = _make_player(supported=[(44100, 16), (48000, 24)])
    streamdetails = _make_streamdetails(
        sample_rate=44100, bit_depth=16, channels=1, media_type=MediaType.AUDIO_SOURCE
    )
    fmt = await audio.select_flow_pcm_format(player, start_streamdetails=streamdetails)
    assert fmt.channels == 1


# --- the end of a flow stream ---


def test_needs_restart_radio_always_breaks() -> None:
    """Radio items always break out of flow, even on the first track."""
    audio = _make_streams_audio()
    track = _make_queue_track(rate=44100, media_type=MediaType.RADIO)
    assert audio._flow_stream_needs_restart(track) is True


def test_needs_restart_not_for_a_track_of_another_format() -> None:
    """A track at another sample rate or bit depth does not end the flow."""
    audio = _make_streams_audio()
    track = _make_queue_track(rate=192000)
    assert audio._flow_stream_needs_restart(track) is False


@pytest.mark.parametrize(
    ("later_rate", "later_bit_depth"),
    [(96000, 24), (48000, 16), (44100, 24), (192000, 24), (22050, 16)],
)
@pytest.mark.asyncio
async def test_flow_stream_plays_later_tracks_in_its_own_format(
    later_rate: int, later_bit_depth: int
) -> None:
    """A later track of another sample rate or bit depth plays on in the flow's format."""
    pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
    items = [
        _flow_item("0", 44100, 16),
        _flow_item("1", later_rate, later_bit_depth),
        _flow_item("2", 44100, 16),
    ]

    played, formats = await _flow_items_played(items, pcm_format)

    assert played == ["0", "1", "2"]
    assert formats == [pcm_format] * 3


@pytest.mark.parametrize("media_type", [MediaType.RADIO])
@pytest.mark.asyncio
async def test_flow_stream_ends_before_a_live_item(media_type: MediaType) -> None:
    """A flow stream ends before a radio station."""
    pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
    items = [
        _flow_item("0", 44100, 16),
        _flow_item("1", 96000, 24),
        _flow_item("2", 48000, 16, media_type),
        _flow_item("3", 44100, 16),
    ]

    played, _ = await _flow_items_played(items, pcm_format)

    assert played == ["0", "1"]


# --- helpers ---


def _make_streams_audio() -> StreamsAudio:
    """Return a StreamsAudio with everything mocked out except the logger."""
    audio = StreamsAudio(MagicMock())
    # DSP must be disabled in tests so the bit-depth optimization can engage;
    # individual tests opt back in via smartfades or volume normalization.
    audio.mass.config.get_player_dsp_config = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(enabled=False)
    )
    audio.mass.room_correction.playing_profile = MagicMock(  # type: ignore[method-assign]
        return_value=None
    )
    return audio


def _make_player(*, supported: list[tuple[int, int]]) -> MagicMock:
    """Build a player double exposing only what select_flow_pcm_format needs."""
    player = MagicMock()
    player.get_supported_sample_rates = MagicMock(return_value=supported)
    return player


def _make_streamdetails(
    *,
    sample_rate: int,
    bit_depth: int,
    channels: int = 2,
    volume_normalization_mode: VolumeNormalizationMode = VolumeNormalizationMode.DISABLED,
    media_type: MediaType = MediaType.TRACK,
) -> MagicMock:
    """Build a StreamDetails double carrying just the fields the format selector reads."""
    streamdetails = MagicMock()
    streamdetails.audio_format = AudioFormat(
        sample_rate=sample_rate, bit_depth=bit_depth, channels=channels
    )
    # a real StreamDetails leaves this unset unless the provider handed over
    # already-decoded audio, and a MagicMock attribute would read as one
    streamdetails.decoded_audio_format = None
    streamdetails.volume_normalization_mode = volume_normalization_mode
    streamdetails.media_type = media_type
    return streamdetails


def _make_queue_track(*, rate: int, media_type: MediaType = MediaType.TRACK) -> MagicMock:
    """Build a queue_item double with the minimum fields the helper inspects."""
    track = MagicMock()
    track.queue_item_id = "item-1"
    track.name = "Test Track"
    track.media_type = media_type
    track.streamdetails = MagicMock()
    track.streamdetails.audio_format = AudioFormat(sample_rate=rate, bit_depth=16, channels=2)
    return track


def _flow_item(
    item_id: str, sample_rate: int, bit_depth: int, media_type: MediaType = MediaType.TRACK
) -> SimpleNamespace:
    """Return a queue item with stream details of the given format."""
    return SimpleNamespace(
        queue_item_id=item_id,
        name=item_id,
        media_type=media_type,
        duration=300,
        extra_attributes={},
        streamdetails=StreamDetails(
            provider="test",
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.FLAC, sample_rate=sample_rate, bit_depth=bit_depth
            ),
            media_type=media_type,
            duration=300,
        ),
    )


async def _flow_items_played(
    items: list[SimpleNamespace], pcm_format: AudioFormat
) -> tuple[list[str], list[AudioFormat]]:
    """
    Return the items a flow stream plays before it ends, and the format each plays in.

    :param items: The queue items, from the first on.
    :param pcm_format: The format of the flow stream.
    """
    item_formats: list[AudioFormat] = []

    async def _load_next(_queue_id: str, current_id: str) -> Any:
        if (index := int(current_id) + 1) < len(items):
            return items[index]
        raise QueueEmpty

    async def _one_chunk(_queue_item: object, **kwargs: Any) -> AsyncGenerator[bytes]:
        item_formats.append(kwargs["pcm_format"])
        yield b"\x00" * 8

    audio = _make_streams_audio()
    queue_data = SimpleNamespace(session_id="session-1", flow_mode_stream_log=[])
    mass = cast("MagicMock", audio.mass)
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.load_next_queue_item = _load_next
    mass.player_queues.get_active_queue.return_value = None
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 0
    # the queue's player takes every rate of the tracks
    player = mass.players.get_player.return_value
    player.resolve_output_protocol.return_value = _make_player(supported=_HIRES_RATES)
    audio.get_queue_item_stream = _one_chunk  # type: ignore[method-assign,assignment]
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    async for _chunk in audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", items[0]), pcm_format, session_id="session-1"
    ):
        pass
    return [entry.queue_item_id for entry in queue_data.flow_mode_stream_log], item_formats
