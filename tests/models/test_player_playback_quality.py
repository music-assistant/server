"""Tests for ``PlaybackQuality`` and the codec a ``PlayerProtocol`` is streamed in."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType

from music_assistant.constants import (
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
    PlaybackQuality,
)
from music_assistant.models.player_protocol import PlayerProtocol


class _LossyOnlyProtocol(PlayerProtocol):
    """A protocol that plays the uncompressed and the compressed level only."""

    @property
    def playback_quality_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return the codecs of the levels it plays."""
        return {
            PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
            PlaybackQuality.COMPRESSED: ContentType.AAC,
        }

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return its default level."""
        return PlaybackQuality.COMPRESSED


class _NoLevelsProtocol(PlayerProtocol):
    """A protocol that picks its format with its own settings."""

    @property
    def playback_quality_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return no levels."""
        return {}


class _LosslessOnlyProtocol(PlayerProtocol):
    """A protocol without a compressed level."""

    @property
    def playback_quality_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return the codecs of the levels it plays."""
        return {
            PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
            PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
        }


class _NoUncompressedProtocol(PlayerProtocol):
    """A protocol without an uncompressed level."""

    @property
    def playback_quality_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return the codecs of the levels it plays."""
        return {
            PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
            PlaybackQuality.COMPRESSED: ContentType.MP3,
        }


class _UncompressedLiveProtocol(PlayerProtocol):
    """A protocol that plays a live source uncompressed unless the user picks otherwise."""

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the uncompressed level."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED


class _CompressedLiveProtocol(PlayerProtocol):
    """A protocol that plays a live source compressed only."""

    @property
    def live_source_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return the compressed level only."""
        return {PlaybackQuality.COMPRESSED: ContentType.MP3}

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the compressed level."""
        return PlaybackQuality.COMPRESSED


@pytest.mark.parametrize(
    ("codec", "quality"),
    [
        (ContentType.WAV, PlaybackQuality.LOSSLESS_UNCOMPRESSED),
        (ContentType.PCM_S16LE, PlaybackQuality.LOSSLESS_UNCOMPRESSED),
        (ContentType.FLAC, PlaybackQuality.LOSSLESS_COMPRESSED),
        (ContentType.ALAC, PlaybackQuality.LOSSLESS_COMPRESSED),
        (ContentType.MP3, PlaybackQuality.COMPRESSED),
        (ContentType.AAC, PlaybackQuality.COMPRESSED),
    ],
)
def test_from_codec(codec: ContentType, quality: PlaybackQuality) -> None:
    """A codec belongs to the level of its compression."""
    assert PlaybackQuality.from_codec(codec) is quality


@pytest.mark.parametrize(
    ("protocol_class", "stored", "codec"),
    [
        (PlayerProtocol, "lossless_uncompressed", ContentType.WAV),
        (PlayerProtocol, "compressed", ContentType.MP3),
        (_LossyOnlyProtocol, "compressed", ContentType.AAC),
        (_LossyOnlyProtocol, "lossless_uncompressed", ContentType.WAV),
    ],
)
def test_output_codec_is_the_codec_of_the_configured_level(
    protocol_class: type[PlayerProtocol], stored: str, codec: ContentType
) -> None:
    """The protocol is streamed in its codec of the level it is set to."""
    assert _protocol(protocol_class, stored).output_codec == codec


@pytest.mark.parametrize(
    ("protocol_class", "stored", "codec"),
    [
        (PlayerProtocol, None, ContentType.WAV),
        (PlayerProtocol, "best", ContentType.WAV),
        (_LossyOnlyProtocol, None, ContentType.AAC),
        # a level the protocol does not offer, stored before it stopped offering it
        (_LossyOnlyProtocol, "lossless_compressed", ContentType.AAC),
        (_NoLevelsProtocol, "compressed", ContentType.FLAC),
    ],
)
def test_output_codec_falls_back_to_the_codec_of_the_default_level(
    protocol_class: type[PlayerProtocol], stored: str | None, codec: ContentType
) -> None:
    """Without a level the protocol offers, it is streamed in the codec of its default level."""
    assert _protocol(protocol_class, stored).output_codec == codec


@pytest.mark.parametrize(
    ("protocol_class", "level"),
    [
        (PlayerProtocol, PlaybackQuality.LOSSLESS_UNCOMPRESSED),
        (_NoUncompressedProtocol, PlaybackQuality.LOSSLESS_COMPRESSED),
        (_NoLevelsProtocol, PlaybackQuality.LOSSLESS_COMPRESSED),
        (_LossyOnlyProtocol, PlaybackQuality.COMPRESSED),
    ],
)
def test_default_level_is_the_highest_level_offered(
    protocol_class: type[PlayerProtocol], level: PlaybackQuality
) -> None:
    """Unless the protocol sets its own default, it defaults to the highest level it offers."""
    assert _protocol(protocol_class, None).default_playback_quality is level


@pytest.mark.parametrize(
    ("protocol_class", "playback", "live", "codec"),
    [
        # same as the playback quality, the default
        (PlayerProtocol, "compressed", None, ContentType.MP3),
        (PlayerProtocol, "compressed", "same_as_playback_quality", ContentType.MP3),
        # uncompressed, also for a protocol without an uncompressed playback quality level
        (_LossyOnlyProtocol, "compressed", "lossless_uncompressed", ContentType.WAV),
        (PlayerProtocol, None, "lossless_compressed", ContentType.FLAC),
        (_UncompressedLiveProtocol, "compressed", None, ContentType.WAV),
        (_UncompressedLiveProtocol, "compressed", "same_as_playback_quality", ContentType.MP3),
        # a value the protocol does not offer falls back to its default
        (PlayerProtocol, "compressed", "best", ContentType.MP3),
        (_UncompressedLiveProtocol, "compressed", "best", ContentType.WAV),
        # nothing but the compressed level, whatever is stored
        (_CompressedLiveProtocol, None, None, ContentType.MP3),
        (_CompressedLiveProtocol, None, "same_as_playback_quality", ContentType.MP3),
        (_CompressedLiveProtocol, None, "lossless_uncompressed", ContentType.MP3),
    ],
)
def test_live_source_codec_follows_the_setting_for_live_sources(
    protocol_class: type[PlayerProtocol], playback: str | None, live: str | None, codec: ContentType
) -> None:
    """A live source is streamed in the codec of the playback quality set for live sources."""
    protocol = _protocol(protocol_class, playback, {CONF_LIVE_SOURCE_PLAYBACK_QUALITY: live})

    assert protocol.output_codec_for(MediaType.AUDIO_SOURCE) == codec


@pytest.mark.parametrize(
    ("protocol_class", "follows"),
    [(PlayerProtocol, True), (_LossyOnlyProtocol, True), (_CompressedLiveProtocol, False)],
)
def test_live_sources_follow_the_playback_quality_where_every_level_fits(
    protocol_class: type[PlayerProtocol], follows: bool
) -> None:
    """Following the playback quality takes a live source codec for every level of it."""
    assert _protocol(protocol_class, None).live_sources_can_follow_playback_quality is follows


@pytest.mark.parametrize(
    ("protocol_class", "radio", "source_is_lossy", "codec"),
    [
        # following the station, the default
        (PlayerProtocol, None, True, ContentType.MP3),
        (PlayerProtocol, "follow_station", True, ContentType.MP3),
        (PlayerProtocol, "follow_station", False, ContentType.WAV),
        (_LossyOnlyProtocol, "follow_station", True, ContentType.AAC),
        # a protocol without a compressed level plays every station in its playback quality
        (_LosslessOnlyProtocol, "follow_station", True, ContentType.WAV),
        (PlayerProtocol, "same_as_playback_quality", True, ContentType.WAV),
        (PlayerProtocol, "lossless_uncompressed", True, ContentType.WAV),
        (PlayerProtocol, "compressed", False, ContentType.MP3),
        # a level the protocol does not offer falls back to following the station
        (_LossyOnlyProtocol, "lossless_compressed", True, ContentType.AAC),
        (_LossyOnlyProtocol, "lossless_compressed", False, ContentType.AAC),
    ],
)
def test_radio_codec_follows_the_setting_for_radio(
    protocol_class: type[PlayerProtocol],
    radio: str | None,
    source_is_lossy: bool,
    codec: ContentType,
) -> None:
    """A radio station is streamed in the codec the setting for radio picks for it."""
    protocol = _protocol(protocol_class, None, {CONF_RADIO_PLAYBACK_QUALITY: radio})

    assert protocol.output_codec_for(MediaType.RADIO, source_is_lossy) == codec


@pytest.mark.parametrize("media_type", [MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK])
@pytest.mark.parametrize(
    ("protocol_class", "playback", "source_is_lossy", "codec"),
    [
        (PlayerProtocol, "lossless_compressed", True, ContentType.MP3),
        (PlayerProtocol, "lossless_compressed", False, ContentType.FLAC),
        (PlayerProtocol, "lossless_uncompressed", True, ContentType.MP3),
        (PlayerProtocol, "lossless_uncompressed", False, ContentType.WAV),
        (_LossyOnlyProtocol, "lossless_uncompressed", True, ContentType.AAC),
        # a protocol without a compressed level plays every source in its playback quality
        (_LosslessOnlyProtocol, "lossless_compressed", True, ContentType.FLAC),
    ],
)
def test_episode_and_audiobook_codec_follows_the_source(
    media_type: MediaType,
    protocol_class: type[PlayerProtocol],
    playback: str,
    source_is_lossy: bool,
    codec: ContentType,
) -> None:
    """A podcast episode or audiobook is streamed compressed when its source is lossy."""
    protocol = _protocol(protocol_class, playback, {CONF_RADIO_PLAYBACK_QUALITY: "compressed"})

    assert protocol.output_codec_for(media_type, source_is_lossy) == codec


def test_other_media_takes_the_playback_quality() -> None:
    """A track ignores the settings for radio and live sources."""
    protocol = _protocol(
        PlayerProtocol,
        "lossless_compressed",
        {
            CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "compressed",
            CONF_RADIO_PLAYBACK_QUALITY: "compressed",
        },
    )

    assert protocol.output_codec_for(MediaType.TRACK, source_is_lossy=True) == ContentType.FLAC


def _protocol(
    protocol_class: type[PlayerProtocol],
    stored: str | None,
    settings: dict[str, str | None] | None = None,
) -> PlayerProtocol:
    """
    Return a protocol of the given class whose config holds the given playback quality.

    :param protocol_class: The protocol class to create.
    :param stored: The stored playback quality.
    :param settings: Other stored settings, by key.
    """
    # the protocol's __init__ depends on a full provider/mass wiring; output_codec only
    # reads the config
    protocol = object.__new__(protocol_class)
    values = {CONF_PLAYBACK_QUALITY: stored, **(settings or {})}
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda key, default=None: values.get(key, default))
    protocol._config = config
    return protocol
