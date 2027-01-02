"""Tests for the loudness of an album taken from the stored loudness of its tracks."""

from __future__ import annotations

import logging
import pathlib
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Track

from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    PROVIDER_LOUDNESS_DOMAIN,
    AudioAnalysisController,
    album_loudness_from_tracks,
    stereo_mix_loudness,
)
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

FS = "filesystem_local--a"
QOBUZ = "qobuz--x"
QOBUZ_OTHER = "qobuz--y"


def _music_provider(instance_id: str, domain: str, streaming: bool) -> MagicMock:
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance_id
    provider.domain = domain
    provider.is_streaming_provider = streaming
    return provider


def _controller(tmp_path: pathlib.Path) -> AudioAnalysisController:
    """Return a controller with the loudness provider loaded and its database not yet open."""
    streams = MagicMock()
    mass = MagicMock()
    streams.mass = mass
    mass.storage_path = str(tmp_path)
    mass.logger = logging.getLogger("test_audio_analysis_album_loudness")
    providers = {
        FS: _music_provider(FS, "filesystem_local", streaming=False),
        QOBUZ: _music_provider(QOBUZ, "qobuz", streaming=True),
        QOBUZ_OTHER: _music_provider(QOBUZ_OTHER, "qobuz", streaming=True),
    }
    mass.get_provider = MagicMock(side_effect=providers.get)
    loudness_provider = MagicMock(spec=AudioAnalysisProvider)
    loudness_provider.domain = LOUDNESS_ANALYSIS_DOMAIN
    loudness_provider.available = True
    mass.get_providers = MagicMock(return_value=[loudness_provider])
    return AudioAnalysisController(streams)


@pytest.fixture
async def ctrl(tmp_path: pathlib.Path) -> AsyncGenerator[AudioAnalysisController]:
    """Return a controller with an open analysis database and the loudness provider loaded."""
    controller = _controller(tmp_path)
    await controller.setup_database()
    yield controller
    await controller.close_database()


def _track(duration: int, *mappings: tuple[str, str, ContentType]) -> Track:
    """Build a track with one mapping per (item id, provider instance, content type)."""
    return Track(
        item_id=mappings[0][0],
        provider="library",
        name=mappings[0][0],
        duration=duration,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=instance.split("--")[0],
                provider_instance=instance,
                audio_format=AudioFormat(content_type=content_type),
            )
            for item_id, instance, content_type in mappings
        },
    )


async def _store(
    ctrl: AudioAnalysisController, item_id: str, instance: str, domain: str, loudness: float
) -> None:
    await ctrl.set_audio_analysis(
        item_id, instance, domain, AudioAnalysisData(loudness_integrated=loudness)
    )


@pytest.mark.parametrize(
    ("tracks", "expected"),
    [
        pytest.param([(-10.0, 200), (-10.0, 100)], -10.0, id="one level"),
        # the mean energy weighted by duration: a plain mean gives -14.0, the duration-weighted
        # mean of the values -11.0 and the unweighted mean energy -10.74
        pytest.param([(-8.0, 300), (-20.0, 100)], -9.16, id="energy weighted by duration"),
        pytest.param([(-10.0, 90), (None, 10)], -10.0, id="90% known"),
        pytest.param([(-10.0, 89), (None, 11)], None, id="89% known"),
        # a track without a duration counts neither for the value nor for the coverage
        pytest.param(
            [(-10.0, 100), (-30.0, None), (-30.0, 0), (None, None)], -10.0, id="no duration"
        ),
        pytest.param([(None, 300), (None, 100)], None, id="nothing known"),
        pytest.param([(-10.0, None)], None, id="nothing to weigh"),
        pytest.param([], None, id="no tracks"),
    ],
)
def test_the_album_loudness_from_its_tracks(
    tracks: list[tuple[float | None, int | None]], expected: float | None
) -> None:
    """An album gets a value once the tracks with one cover 90% of its playing time."""
    assert album_loudness_from_tracks(tracks) == expected


@pytest.mark.asyncio
async def test_the_album_loudness_reads_each_tracks_stored_value(
    ctrl: AudioAnalysisController,
) -> None:
    """The stored values of the tracks give the album's, a streaming track's under its domain."""
    await _store(ctrl, "t1", FS, LOUDNESS_ANALYSIS_DOMAIN, -9.0)
    # stored under the streaming domain, so any instance of it finds the row
    await _store(ctrl, "t2", QOBUZ, LOUDNESS_ANALYSIS_DOMAIN, -15.0)
    mp3 = ContentType.MP3
    tracks = [_track(240, ("t1", FS, mp3)), _track(180, ("t2", QOBUZ_OTHER, mp3))]

    assert await ctrl.get_album_loudness(tracks) == -10.68


@pytest.mark.asyncio
async def test_a_value_from_tags_or_the_provider_wins_over_the_measured_one(
    ctrl: AudioAnalysisController,
) -> None:
    """Per track the provider value is used, as in playback, the measured one only without it."""
    await _store(ctrl, "t1", FS, LOUDNESS_ANALYSIS_DOMAIN, -20.0)
    await _store(ctrl, "t1", FS, PROVIDER_LOUDNESS_DOMAIN, -8.0)
    await _store(ctrl, "t2", FS, LOUDNESS_ANALYSIS_DOMAIN, -8.0)
    mp3 = ContentType.MP3

    assert await ctrl.get_album_loudness([_track(100, ("t1", FS, mp3))]) == -8.0
    assert (
        await ctrl.get_album_loudness([_track(100, ("t1", FS, mp3)), _track(100, ("t2", FS, mp3))])
        == -8.0
    )


@pytest.mark.parametrize(
    ("provided", "measured", "channels", "expected"),
    [
        pytest.param(-8.0, None, 2, -8.0, id="stereo"),
        pytest.param(-8.0, None, 6, -15.66, id="5.1"),
        pytest.param(-8.0, -15.0, 8, -17.89, id="7.1"),
        pytest.param(None, -8.0, 6, -8.0, id="measured"),
        # read back from a tag, which has two decimals
        pytest.param(-18 - -9.66, -8.34, 6, -8.34, id="tag of the measurement"),
        pytest.param(None, None, 6, None, id="no value"),
    ],
)
def test_the_loudness_of_the_stereo_mix(
    provided: float | None, measured: float | None, channels: int, expected: float | None
) -> None:
    """A provided value is that of the layout, unless it is the measured one."""
    loudness = stereo_mix_loudness(provided, measured, channels)

    assert loudness == (None if expected is None else pytest.approx(expected, abs=0.001))


@pytest.mark.asyncio
async def test_the_value_of_the_copy_playback_would_pick_is_used(
    ctrl: AudioAnalysisController,
) -> None:
    """Copies are tried in playback order: the lossless one first, then the next with a value."""
    await _store(ctrl, "lofi", FS, LOUDNESS_ANALYSIS_DOMAIN, -20.0)
    await _store(ctrl, "hifi", FS, LOUDNESS_ANALYSIS_DOMAIN, -8.0)
    mp3, flac = ContentType.MP3, ContentType.FLAC

    assert await ctrl.get_album_loudness([_track(100, ("lofi", FS, mp3), ("hifi", FS, flac))]) == (
        -8.0
    )
    # the lossless copy has no value, so the next copy's counts
    assert (
        await ctrl.get_album_loudness([_track(100, ("lofi", FS, mp3), ("missing", FS, flac))])
        == -20.0
    )


@pytest.mark.asyncio
async def test_a_track_on_a_provider_that_is_not_loaded_has_no_value(
    ctrl: AudioAnalysisController,
) -> None:
    """Such a track still counts for the album's playing time, and nothing raises."""
    await _store(ctrl, "t1", FS, LOUDNESS_ANALYSIS_DOMAIN, -9.0)
    mp3 = ContentType.MP3
    tracks = [_track(900, ("t1", FS, mp3)), _track(100, ("t2", "unloaded--z", mp3))]

    assert await ctrl.get_album_loudness(tracks) == -9.0
    tracks.append(_track(100, ("t3", "unloaded--z", mp3)))
    assert await ctrl.get_album_loudness(tracks) is None


@pytest.mark.asyncio
async def test_the_album_is_read_in_one_query_per_provider(
    ctrl: AudioAnalysisController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored values of all tracks are read in one query per provider key."""
    mp3 = ContentType.MP3
    for index in range(12):
        await _store(ctrl, f"t{index}", FS, LOUDNESS_ANALYSIS_DOMAIN, -10.0)
    query = AsyncMock(wraps=ctrl.database.get_rows_from_query)
    monkeypatch.setattr(ctrl.database, "get_rows_from_query", query)

    tracks = [_track(100, (f"t{index}", FS, mp3)) for index in range(12)]
    tracks.append(_track(100, ("s1", QOBUZ, mp3)))

    assert await ctrl.get_album_loudness(tracks) == -10.0
    assert query.await_count == 2


@pytest.mark.asyncio
async def test_no_album_loudness_without_database(tmp_path: pathlib.Path) -> None:
    """Without an open analysis database an album has no value, and nothing raises."""
    controller = _controller(tmp_path)

    assert await controller.get_album_loudness([_track(100, ("t1", FS, ContentType.MP3))]) is None
