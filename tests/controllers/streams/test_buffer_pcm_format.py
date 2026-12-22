"""Test that PCM formats follow the arriving audio, not the advertised source."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, VolumeNormalizationMode
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

if TYPE_CHECKING:
    from music_assistant.models.player_protocol import PlayerProtocol


def _streamdetails(
    advertised: AudioFormat,
    arriving: AudioFormat | None,
    media_type: MediaType = MediaType.TRACK,
) -> StreamDetails:
    """Return StreamDetails advertising one format while delivering another."""
    return StreamDetails(
        provider="test--1",
        item_id="1",
        audio_format=advertised,
        decoded_audio_format=arriving,
        media_type=media_type,
    )


def test_a_quad_source_is_stored_at_the_player_layout() -> None:
    """
    Four channels, between stereo and 5.1, is stored as six when the player plays 5.1.

    That is the format the buffer asks FFmpeg to decode. The same source stays two
    channels while the player takes stereo.
    """
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=24,
        channels=4,
    )
    details = _streamdetails(advertised, None)
    assert _buffer_pcm_format(details, 6).channels == 6
    assert _buffer_pcm_format(details).channels == 2


def test_the_buffer_follows_the_decoded_format() -> None:
    """A provider that decoded the source for us must not have its depth taken literally."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    # advertised as 16-bit lossy, delivered as 32-bit PCM: taking the advert
    # literally would truncate real audio to 16 bits
    advertised = AudioFormat(
        content_type=ContentType.OGG,
        codec_type=ContentType.VORBIS,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
        bit_rate=160,
    )
    arriving = AudioFormat(
        content_type=ContentType.PCM_S32LE,
        codec_type=ContentType.PCM_S32LE,
        sample_rate=44100,
        bit_depth=32,
        channels=2,
    )
    pcm = _buffer_pcm_format(_streamdetails(advertised, arriving))
    assert pcm.bit_depth == 32
    assert pcm.content_type == ContentType.PCM_S32LE


def test_the_buffer_uses_the_source_when_nothing_was_decoded() -> None:
    """Without a separate handoff the advertised format describes the bytes too."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.FLAC,
        codec_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=24,
        channels=2,
    )
    pcm = _buffer_pcm_format(_streamdetails(advertised, None))
    assert pcm.bit_depth == 24
    assert pcm.sample_rate == 48000


def test_the_buffer_normalizes_ffmpegs_dsd_decoder_output() -> None:
    """DSD's byte-rate probe values must not be mistaken for its decoded PCM format."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.DSF,
        codec_type=ContentType.DSD_LSBF_PLANAR,
        sample_rate=352800,
        bit_depth=8,
        channels=2,
    )

    pcm = _buffer_pcm_format(_streamdetails(advertised, None))

    assert pcm.content_type == ContentType.PCM_F32LE
    assert pcm.codec_type == ContentType.PCM_F32LE
    assert pcm.sample_rate == 352800
    assert pcm.bit_depth == 32
    assert pcm.channels == 2


def test_the_buffer_sizes_an_odd_source_depth_by_its_pcm_container() -> None:
    """DSD inside WavPack probes as 8-bit but ffmpeg emits 32-bit PCM for it."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.WAVPACK,
        codec_type=ContentType.WAVPACK,
        sample_rate=352800,
        bit_depth=8,
        channels=2,
    )

    pcm = _buffer_pcm_format(_streamdetails(advertised, None))

    assert pcm.content_type == ContentType.PCM_S32LE
    assert pcm.bit_depth == 32
    assert pcm.pcm_sample_size == 352800 * 4 * 2


def test_the_buffer_recognizes_dst_compressed_dff_by_path() -> None:
    """DFF/DST needs path-based detection until the shared models expose those types."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.UNKNOWN,
        codec_type=ContentType.UNKNOWN,
        sample_rate=705600,
        bit_depth=16,
        channels=2,
    )
    streamdetails = _streamdetails(advertised, None)
    streamdetails.path = "/music/album/track.dff"

    pcm = _buffer_pcm_format(streamdetails)

    assert pcm.content_type == ContentType.PCM_F32LE
    assert pcm.codec_type == ContentType.PCM_F32LE
    assert pcm.sample_rate == 705600
    assert pcm.bit_depth == 32


def test_an_explicit_decoded_format_overrides_a_dff_path() -> None:
    """A provider's decoded PCM handoff is authoritative even for a DFF source path."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.UNKNOWN,
        codec_type=ContentType.UNKNOWN,
        sample_rate=352800,
        bit_depth=8,
        channels=2,
    )
    arriving = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        codec_type=ContentType.PCM_S16LE,
        sample_rate=88200,
        bit_depth=16,
        channels=2,
    )
    streamdetails = _streamdetails(advertised, arriving)
    streamdetails.path = "/music/album/track.dff"

    pcm = _buffer_pcm_format(streamdetails)

    assert pcm.content_type == ContentType.PCM_S16LE
    assert pcm.sample_rate == 88200
    assert pcm.bit_depth == 16


def test_the_buffer_recognizes_a_multipart_dff_stream() -> None:
    """Every DFF part in a concatenated stream is decoded to float PCM."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.UNKNOWN,
        codec_type=ContentType.UNKNOWN,
        sample_rate=352800,
        bit_depth=8,
        channels=2,
    )
    streamdetails = _streamdetails(advertised, None)
    streamdetails.path = [
        MultiPartPath(path="/music/disc1.dff"),
        MultiPartPath(path="/music/disc2.DFF"),
    ]

    pcm = _buffer_pcm_format(streamdetails)

    assert pcm.content_type == ContentType.PCM_F32LE
    assert pcm.bit_depth == 32


def test_a_mixed_multipart_stream_is_not_assumed_to_be_dsd() -> None:
    """A shared decoded format cannot safely be inferred from only one DFF part."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    advertised = AudioFormat(
        content_type=ContentType.UNKNOWN,
        codec_type=ContentType.UNKNOWN,
        sample_rate=48000,
        bit_depth=16,
        channels=2,
    )
    streamdetails = _streamdetails(advertised, None)
    streamdetails.path = [
        MultiPartPath(path="/music/disc1.dff"),
        MultiPartPath(path="/music/disc2.flac"),
    ]

    pcm = _buffer_pcm_format(streamdetails)

    assert pcm.content_type == ContentType.PCM_S16LE
    assert pcm.bit_depth == 16


@pytest.mark.parametrize(
    "path",
    [
        "/music/Album #1/track.dff",
        "/music/Album ?/track.dff",
    ],
    ids=["hash", "question-mark"],
)
def test_dff_detection_preserves_url_delimiters_in_local_paths(path: str) -> None:
    """URL delimiters are valid local filename characters and must remain intact."""
    from music_assistant.helpers.audio import is_dsd_stream  # noqa: PLC0415

    streamdetails = _streamdetails(
        AudioFormat(content_type=ContentType.UNKNOWN, codec_type=ContentType.UNKNOWN),
        None,
    )
    streamdetails.path = path

    assert is_dsd_stream(streamdetails)


def test_dff_detection_preserves_url_delimiters_in_multipart_paths() -> None:
    """Multipart local DFF paths may also contain URL delimiter characters."""
    from music_assistant.helpers.audio import is_dsd_stream  # noqa: PLC0415

    streamdetails = _streamdetails(
        AudioFormat(content_type=ContentType.UNKNOWN, codec_type=ContentType.UNKNOWN),
        None,
    )
    streamdetails.path = [
        MultiPartPath(path="/music/Album #1/disc1.dff"),
        MultiPartPath(path="/music/Album ?/disc2.dff"),
    ]

    assert is_dsd_stream(streamdetails)


def test_dff_detection_ignores_an_http_query_string() -> None:
    """The HTTP resource path, rather than its query string, identifies the format."""
    from music_assistant.helpers.audio import is_dsd_stream  # noqa: PLC0415

    streamdetails = _streamdetails(
        AudioFormat(content_type=ContentType.UNKNOWN, codec_type=ContentType.UNKNOWN),
        None,
    )
    streamdetails.path = "https://example.com/track.dff?token=abc"

    assert is_dsd_stream(streamdetails)


@pytest.mark.parametrize("path", [None, "", [], [MultiPartPath(path="")], MagicMock()])
def test_dff_detection_requires_a_nonempty_supported_path(
    path: str | list[MultiPartPath] | None,
) -> None:
    """An absent path or an unsupported empty iterable is not evidence of DSD."""
    from music_assistant.helpers.audio import is_dsd_stream  # noqa: PLC0415

    streamdetails = _streamdetails(AudioFormat(content_type=ContentType.FLAC), None)
    streamdetails.path = path

    assert not is_dsd_stream(streamdetails)


def test_the_flow_depth_uses_ffmpegs_decoded_dsd_depth() -> None:
    """Unprocessed DSD-to-PCM playback carries FFmpeg's float output without narrowing it."""
    from music_assistant.controllers.streams.audio import StreamsAudio  # noqa: PLC0415

    advertised = AudioFormat(
        content_type=ContentType.DSF,
        codec_type=ContentType.DSD_LSBF_PLANAR,
        sample_rate=352800,
        bit_depth=8,
        channels=2,
    )
    streamdetails = _streamdetails(advertised, None)
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.DISABLED

    content_type, bit_depth = StreamsAudio._pick_pcm_bit_depth(
        cast("StreamsAudio", SimpleNamespace()),
        players=(),
        streamdetails=streamdetails,
        crossfade_enabled=False,
    )

    assert content_type == ContentType.PCM_F32LE
    assert bit_depth == 32


def test_a_surround_source_is_folded_to_stereo() -> None:
    """The buffer holds the stereo fold, so analysis measures what is played."""
    from music_assistant.controllers.streams.audio_buffer import (  # noqa: PLC0415
        _buffer_pcm_format,
    )

    arriving = AudioFormat(
        content_type=ContentType.PCM_S32LE,
        codec_type=ContentType.PCM_S32LE,
        sample_rate=44100,
        bit_depth=32,
        channels=6,
    )
    advertised = AudioFormat(content_type=ContentType.FLAC, sample_rate=44100, bit_depth=24)
    assert _buffer_pcm_format(_streamdetails(advertised, arriving)).channels == 2


def test_the_flow_depth_follows_the_arriving_audio() -> None:
    """
    The flow must not narrow a stream to a depth its audio never had.

    Reusing the source's native depth is a passthrough optimisation, so it has
    to read the depth the bytes arrive in - a provider that decoded for us may
    advertise something narrower purely for display.
    """
    from music_assistant.controllers.streams.audio import StreamsAudio  # noqa: PLC0415

    advertised = AudioFormat(
        content_type=ContentType.FLAC,
        codec_type=ContentType.FLAC,
        sample_rate=44100,
        bit_depth=24,
        channels=2,
    )
    arriving = AudioFormat(
        content_type=ContentType.PCM_S32LE,
        codec_type=ContentType.PCM_S32LE,
        sample_rate=44100,
        bit_depth=32,
        channels=2,
    )
    streamdetails = _streamdetails(advertised, arriving)
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.DISABLED

    content_type, bit_depth = StreamsAudio._pick_pcm_bit_depth(
        cast("StreamsAudio", SimpleNamespace()),
        players=(),
        streamdetails=streamdetails,
        crossfade_enabled=False,
    )

    assert bit_depth == 32
    assert content_type == ContentType.PCM_S32LE


def test_the_audio_source_passthrough_follows_the_arriving_audio() -> None:
    """
    A live source's passthrough format must not narrow the audio it passes through.

    The passthrough exists to hand the player the source's own samples, so it
    has to read the format the bytes arrive in - an engine that decoded for us
    (Spotify Connect) advertises the quality tier it asked for, which is
    narrower than the PCM it hands over.
    """
    from music_assistant.controllers.streams.audio import StreamsAudio  # noqa: PLC0415

    advertised = AudioFormat(
        content_type=ContentType.OGG,
        codec_type=ContentType.VORBIS,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
        bit_rate=160,
    )
    arriving = AudioFormat(
        content_type=ContentType.PCM_S32LE,
        codec_type=ContentType.PCM_S32LE,
        sample_rate=44100,
        bit_depth=32,
        channels=2,
    )

    pcm_format = StreamsAudio._select_audio_source_pcm_format(
        cast(
            "StreamsAudio",
            SimpleNamespace(
                mass=SimpleNamespace(
                    config=SimpleNamespace(
                        get_protocol_value=lambda *_args, **_kwargs: "off",
                    )
                )
            ),
        ),
        player=cast(
            "PlayerProtocol",
            SimpleNamespace(
                group_members=[],
                playable_formats=[],
                protocol_id="player",
                output_codec=ContentType.FLAC,
            ),
        ),
        streamdetails=_streamdetails(advertised, arriving, MediaType.AUDIO_SOURCE),
        supported_sample_rates=(44100, 48000),
    )

    assert pcm_format.bit_depth == 32
    assert pcm_format.content_type == ContentType.PCM_S32LE
    assert pcm_format.sample_rate == 44100
