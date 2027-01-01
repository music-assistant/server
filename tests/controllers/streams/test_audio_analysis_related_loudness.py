"""Tests for the relations of played items and the loudness estimate taken from them."""

from __future__ import annotations

import asyncio
import logging
import pathlib
import sqlite3
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import (
    AudioFormat,
    ItemMapping,
    PodcastEpisode,
    ProviderMapping,
    Track,
)
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

import music_assistant.controllers.streams.audio_analysis as audio_analysis_mod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    PROVIDER_LOUDNESS_DOMAIN,
    RELATED_LOUDNESS_MIN_MEASUREMENTS,
    SMART_FADES_ANALYSIS_DOMAIN,
    AudioAnalysisController,
    RelatedLoudness,
    RelatedLoudnessBasis,
)
from music_assistant.controllers.streams.constants import AA_TABLE_ANALYSIS, AA_TABLE_RELATIONS
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

FS = "filesystem_local--a"
SPOTIFY = "spotify--x"


def _music_provider(instance_id: str, domain: str, streaming: bool) -> MagicMock:
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance_id
    provider.domain = domain
    provider.is_streaming_provider = streaming
    return provider


@pytest.fixture
async def ctrl(tmp_path: pathlib.Path) -> AsyncGenerator[AudioAnalysisController]:
    """Return a controller with an open analysis database and the loudness provider loaded."""
    streams = MagicMock()
    mass = MagicMock()
    streams.mass = mass
    mass.storage_path = str(tmp_path)
    mass.logger = logging.getLogger("test_audio_analysis_related_loudness")
    providers = {
        FS: _music_provider(FS, "filesystem_local", streaming=False),
        SPOTIFY: _music_provider(SPOTIFY, "spotify", streaming=True),
    }
    mass.get_provider = MagicMock(side_effect=providers.get)
    loudness_provider = MagicMock(spec=AudioAnalysisProvider)
    loudness_provider.domain = LOUDNESS_ANALYSIS_DOMAIN
    loudness_provider.available = True
    mass.get_providers = MagicMock(return_value=[loudness_provider])
    controller = AudioAnalysisController(streams)
    await controller.setup_database()
    yield controller
    await controller.close_database()


def _streamdetails(
    item_id: str, provider: str = FS, media_type: MediaType = MediaType.TRACK
) -> StreamDetails:
    return StreamDetails(
        provider=provider,
        item_id=item_id,
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        media_type=media_type,
    )


def _mapping(media_type: MediaType, item_id: str, provider: str = "library") -> ItemMapping:
    return ItemMapping(media_type=media_type, item_id=item_id, provider=provider, name=item_id)


def _track(
    item_id: str, album: str | None = None, artists: tuple[str, ...] = (), provider: str = FS
) -> Track:
    track = Track(item_id=item_id, provider=provider, name=item_id, provider_mappings=set())
    if album is not None:
        track.album = _mapping(MediaType.ALBUM, album)
    for artist in artists:
        track.artists.append(_mapping(MediaType.ARTIST, artist))
    return track


def _episode(item_id: str, podcast: str) -> PodcastEpisode:
    return PodcastEpisode(
        item_id=item_id,
        provider=FS,
        name=item_id,
        provider_mappings=set(),
        position=1,
        podcast=_mapping(MediaType.PODCAST, podcast),
    )


async def _play(
    ctrl: AudioAnalysisController,
    track: Track | PodcastEpisode,
    loudness: float | None = None,
    media_type: MediaType = MediaType.TRACK,
) -> None:
    """Record the relations of a played item and, when given, its measured loudness."""
    await ctrl.set_related_items(_streamdetails(track.item_id, media_type=media_type), track)
    if loudness is not None:
        await ctrl.set_audio_analysis(
            track.item_id,
            FS,
            LOUDNESS_ANALYSIS_DOMAIN,
            AudioAnalysisData(loudness_integrated=loudness),
            media_type=media_type,
        )


async def _relations(ctrl: AudioAnalysisController) -> set[tuple[str, ...]]:
    rows = await ctrl.database.get_rows(AA_TABLE_RELATIONS, limit=0)
    return {
        (
            row["media_type"],
            row["item_id"],
            row["provider"],
            row["relation"],
            row["related_item_id"],
            row["related_provider"],
        )
        for row in rows
    }


@pytest.mark.asyncio
async def test_track_relations_are_written_once(ctrl: AudioAnalysisController) -> None:
    """A track relates to its album and artists, under the keys its analysis rows use."""
    track = _track("t1", album="10", artists=("20",))
    track.artists.append(_mapping(MediaType.ARTIST, "sp-artist", SPOTIFY))
    for _ in range(2):
        await ctrl.set_related_items(_streamdetails("t1"), track)

    assert await _relations(ctrl) == {
        ("track", "t1", FS, "album", "10", "library"),
        ("track", "t1", FS, "artist", "20", "library"),
        # a streaming provider item is keyed by its domain, like its analysis rows
        ("track", "t1", FS, "artist", "sp-artist", "spotify"),
        ("track", "t1", FS, "provider", "track", FS),
        ("track", "t1", FS, "media_type", "track", ""),
    }


@pytest.mark.asyncio
async def test_episode_relates_to_its_podcast(ctrl: AudioAnalysisController) -> None:
    """A podcast episode relates to its podcast."""
    await ctrl.set_related_items(
        _streamdetails("e1", media_type=MediaType.PODCAST_EPISODE), _episode("e1", "p1")
    )

    assert await _relations(ctrl) == {
        ("podcast_episode", "e1", FS, "podcast", "p1", "library"),
        ("podcast_episode", "e1", FS, "provider", "podcast_episode", FS),
        ("podcast_episode", "e1", FS, "media_type", "podcast_episode", ""),
    }


@pytest.mark.asyncio
async def test_other_media_types_relate_to_provider_and_media_type(
    ctrl: AudioAnalysisController,
) -> None:
    """A radio station or audiobook relates only to its provider and media type."""
    await ctrl.set_related_items(
        _streamdetails("r1", SPOTIFY, MediaType.RADIO), _track("r1", album="10")
    )
    await ctrl.set_related_items(_streamdetails("b1", media_type=MediaType.AUDIOBOOK), None)

    assert await _relations(ctrl) == {
        ("radio", "r1", "spotify", "provider", "radio", "spotify"),
        ("radio", "r1", "spotify", "media_type", "radio", ""),
        ("audiobook", "b1", FS, "provider", "audiobook", FS),
        ("audiobook", "b1", FS, "media_type", "audiobook", ""),
    }


@pytest.mark.asyncio
async def test_no_relation_the_item_does_not_carry(ctrl: AudioAnalysisController) -> None:
    """Without album, artists or podcast only provider and media type; nothing when unloaded."""
    await ctrl.set_related_items(_streamdetails("t1"), _track("t1"))
    await ctrl.set_related_items(_streamdetails("t3", provider="gone--z"), _track("t3", "10"))
    track = _track("t4")
    track.album = _mapping(MediaType.ALBUM, "a1", "gone--z")
    await ctrl.set_related_items(_streamdetails("t4"), track)

    assert {row[1:4] for row in await _relations(ctrl)} == {
        ("t1", FS, "provider"),
        ("t1", FS, "media_type"),
        ("t4", FS, "provider"),
        ("t4", FS, "media_type"),
    }


@pytest.mark.asyncio
async def test_album_sibling_wins_and_one_is_enough(ctrl: AudioAnalysisController) -> None:
    """One measured track of the album gives the estimate, ahead of the artist."""
    await _play(ctrl, _track("t1", album="10", artists=("20",)), -9.0)
    await _play(ctrl, _track("t2", album="11", artists=("20",)), -15.0)
    track = _track("t3", album="10", artists=("20",))
    await _play(ctrl, track)

    assert await ctrl.get_related_loudness(_streamdetails("t3"), track) == RelatedLoudness(
        -9.0, RelatedLoudnessBasis.ALBUM, 1
    )


@pytest.mark.asyncio
async def test_artist_estimate_spans_all_artists(ctrl: AudioAnalysisController) -> None:
    """Without a measured album sibling, the tracks of all its artists give the estimate."""
    await _play(ctrl, _track("t1", album="10", artists=("20",)), -8.0)
    await _play(ctrl, _track("t2", album="11", artists=("21",)), -12.0)
    await _play(ctrl, _track("t3", album="12", artists=("20", "21")), -10.0)
    track = _track("t4", album="13", artists=("20", "21"))

    assert await ctrl.get_related_loudness(_streamdetails("t4"), track) == RelatedLoudness(
        -10.0, RelatedLoudnessBasis.ARTIST, 3
    )


@pytest.mark.asyncio
async def test_episode_estimate_from_its_podcast(ctrl: AudioAnalysisController) -> None:
    """The other measured episodes of the podcast give the estimate, never the episode itself."""
    episode_type = MediaType.PODCAST_EPISODE
    await _play(ctrl, _episode("e1", "p1"), -18.0, episode_type)
    await _play(ctrl, _episode("e2", "p1"), -20.0, episode_type)
    await _play(ctrl, _episode("e3", "p2"), -10.0, episode_type)

    assert await ctrl.get_related_loudness(
        _streamdetails("e2", media_type=episode_type), _episode("e2", "p1")
    ) == RelatedLoudness(-18.0, RelatedLoudnessBasis.PODCAST, 1)


@pytest.mark.asyncio
async def test_provider_supplied_loudness_wins_per_item(ctrl: AudioAnalysisController) -> None:
    """Per related item, a value from tags or the provider wins over the measured one."""
    await _play(ctrl, _track("t1", album="10"), -9.0)
    await ctrl.set_track_loudness("t1", FS, -7.0)
    track = _track("t2", album="10")

    estimate = await ctrl.get_related_loudness(_streamdetails("t2"), track)

    assert estimate == RelatedLoudness(-7.0, RelatedLoudnessBasis.ALBUM, 1)


async def _store_unrelated(
    ctrl: AudioAnalysisController, count: int, loudness: float | None, provider: str
) -> None:
    """Play items of a provider that share no album or artist, measured when given."""
    for index in range(count):
        item_id = f"{provider}-{index}"
        await ctrl.set_related_items(_streamdetails(item_id, provider), _track(item_id))
        if loudness is not None:
            await ctrl.set_audio_analysis(
                item_id,
                provider,
                LOUDNESS_ANALYSIS_DOMAIN,
                AudioAnalysisData(loudness_integrated=loudness),
            )


async def _estimate(ctrl: AudioAnalysisController, provider: str = FS) -> RelatedLoudness | None:
    return await ctrl.get_related_loudness(_streamdetails("new", provider), _track("new"))


@pytest.mark.asyncio
async def test_provider_mean_from_twenty_measurements(ctrl: AudioAnalysisController) -> None:
    """Without related values the provider's mean is used once it has 20 values."""
    await _store_unrelated(ctrl, RELATED_LOUDNESS_MIN_MEASUREMENTS, -10.0, FS)
    await _store_unrelated(ctrl, 5, -20.0, SPOTIFY)

    assert await _estimate(ctrl) == RelatedLoudness(
        -10.0, RelatedLoudnessBasis.PROVIDER, RELATED_LOUDNESS_MIN_MEASUREMENTS
    )


@pytest.mark.asyncio
async def test_media_type_mean_below_twenty_for_the_provider(
    ctrl: AudioAnalysisController,
) -> None:
    """Below 20 values of its provider, the mean of the media type is used from 20 values."""
    await _store_unrelated(ctrl, 10, -10.0, FS)
    await _store_unrelated(ctrl, 10, -20.0, SPOTIFY)
    await ctrl.set_audio_analysis(
        "e1",
        FS,
        LOUDNESS_ANALYSIS_DOMAIN,
        AudioAnalysisData(loudness_integrated=-30.0),
        media_type=MediaType.PODCAST_EPISODE,
    )

    assert await _estimate(ctrl) == RelatedLoudness(-15.0, RelatedLoudnessBasis.MEDIA_TYPE, 20)


@pytest.mark.asyncio
async def test_no_estimate_below_twenty_measurements(ctrl: AudioAnalysisController) -> None:
    """With fewer than 20 values of the media type there is no estimate."""
    await _store_unrelated(ctrl, RELATED_LOUDNESS_MIN_MEASUREMENTS - 1, -10.0, FS)

    assert await _estimate(ctrl) is None


@pytest.mark.asyncio
async def test_relation_walk_is_bounded(
    ctrl: AudioAnalysisController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The estimate walks a bounded number of relation rows, valued or not."""
    monkeypatch.setattr(audio_analysis_mod, "RELATED_LOUDNESS_MAX_RELATIONS", 25)
    await _store_unrelated(ctrl, 10, None, FS)
    await _store_unrelated(ctrl, 30, -10.0, SPOTIFY)

    # 25 relation rows of the media type: 10 without a value, so only 15 values to sample
    assert await _estimate(ctrl, FS) is None
    monkeypatch.setattr(audio_analysis_mod, "RELATED_LOUDNESS_MAX_RELATIONS", 30)
    assert await _estimate(ctrl, FS) == RelatedLoudness(-10.0, RelatedLoudnessBasis.MEDIA_TYPE, 20)


async def _play_station(ctrl: AudioAnalysisController, item_id: str, loudness: float) -> None:
    """Record the relations of a played station and store its measured loudness."""
    await ctrl.set_related_items(_streamdetails(item_id, media_type=MediaType.RADIO), None)
    await ctrl.set_audio_analysis(
        item_id,
        FS,
        LOUDNESS_ANALYSIS_DOMAIN,
        AudioAnalysisData(loudness_integrated=loudness),
        media_type=MediaType.RADIO,
    )


@pytest.mark.asyncio
async def test_a_station_starts_from_its_own_earlier_measurement(
    ctrl: AudioAnalysisController,
) -> None:
    """A station's value from an earlier play wins, and a new measurement replaces it."""
    for index in range(RELATED_LOUDNESS_MIN_MEASUREMENTS):
        await _play_station(ctrl, f"r{index}", -20.0)
    await _play_station(ctrl, "station", -10.0)
    station = _streamdetails("station", media_type=MediaType.RADIO)

    assert await ctrl.get_related_loudness(station, None) == RelatedLoudness(
        -10.0, RelatedLoudnessBasis.STATION, 1
    )

    relations = await _relations(ctrl)
    await _play_station(ctrl, "station", -12.0)

    assert await ctrl.get_related_loudness(station, None) == RelatedLoudness(
        -12.0, RelatedLoudnessBasis.STATION, 1
    )
    assert await _relations(ctrl) == relations
    rows = await ctrl.database.get_rows(AA_TABLE_ANALYSIS, {"item_id": "station"})
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_a_new_station_starts_from_the_other_stations(
    ctrl: AudioAnalysisController,
) -> None:
    """A station never measured before gets the estimate of the other stations of its provider."""
    for index in range(RELATED_LOUDNESS_MIN_MEASUREMENTS):
        await _play_station(ctrl, f"r{index}", -20.0)
    # a track that shares the station's id is no measurement of the station
    await _play(ctrl, _track("station"), -5.0)
    station = _streamdetails("station", media_type=MediaType.RADIO)
    await ctrl.set_related_items(station, None)

    assert await ctrl.get_related_loudness(station, None) == RelatedLoudness(
        -20.0, RelatedLoudnessBasis.PROVIDER, RELATED_LOUDNESS_MIN_MEASUREMENTS
    )


async def _store_measured_without_relations(
    ctrl: AudioAnalysisController, item_id: str, domain: str, media_type: MediaType
) -> None:
    await ctrl.set_audio_analysis(
        item_id, FS, domain, AudioAnalysisData(loudness_integrated=-10.0), media_type=media_type
    )


@pytest.mark.asyncio
async def test_seed_relates_measured_items_once(ctrl: AudioAnalysisController) -> None:
    """The seed relates every item with a loudness to its provider and media type, once."""
    await _store_measured_without_relations(ctrl, "t1", LOUDNESS_ANALYSIS_DOMAIN, MediaType.TRACK)
    await _store_measured_without_relations(ctrl, "t1", PROVIDER_LOUDNESS_DOMAIN, MediaType.TRACK)
    await _store_measured_without_relations(
        ctrl, "e1", LOUDNESS_ANALYSIS_DOMAIN, MediaType.PODCAST_EPISODE
    )
    await _store_measured_without_relations(
        ctrl, "t2", SMART_FADES_ANALYSIS_DOMAIN, MediaType.TRACK
    )

    await ctrl.seed_related_loudness()

    seeded = {
        ("track", "t1", FS, "provider", "track", FS),
        ("track", "t1", FS, "media_type", "track", ""),
        ("podcast_episode", "e1", FS, "provider", "podcast_episode", FS),
        ("podcast_episode", "e1", FS, "media_type", "podcast_episode", ""),
    }
    assert await _relations(ctrl) == seeded
    await _store_measured_without_relations(ctrl, "t3", LOUDNESS_ANALYSIS_DOMAIN, MediaType.TRACK)
    await ctrl.seed_related_loudness()
    assert await _relations(ctrl) == seeded


@pytest.mark.asyncio
async def test_failed_seed_is_logged_and_tried_again(
    ctrl: AudioAnalysisController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A seed that fails does not raise and runs again at the next start."""
    await _store_measured_without_relations(ctrl, "t1", LOUDNESS_ANALYSIS_DOMAIN, MediaType.TRACK)
    real_execute = ctrl.database.execute
    monkeypatch.setattr(
        ctrl.database, "execute", AsyncMock(side_effect=sqlite3.OperationalError("disk I/O error"))
    )

    await ctrl.seed_related_loudness()

    assert "disk I/O error" in caplog.text
    monkeypatch.setattr(ctrl.database, "execute", real_execute)
    await ctrl.seed_related_loudness()
    assert len(await _relations(ctrl)) == 2


@pytest.mark.asyncio
async def test_related_estimate_reads_a_bounded_sample(
    ctrl: AudioAnalysisController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An artist with many measured tracks gives the mean of a bounded sample of them."""
    monkeypatch.setattr(audio_analysis_mod, "RELATED_LOUDNESS_MAX_ROWS", 4)
    for index in range(10):
        await _play(ctrl, _track(f"t{index}", artists=("20",)), -10.0)
    track = _track("new", artists=("20",))

    estimate = await ctrl.get_related_loudness(_streamdetails("new"), track)

    assert estimate == RelatedLoudness(-10.0, RelatedLoudnessBasis.ARTIST, 4)


@pytest.mark.asyncio
async def test_delete_audio_analysis_removes_the_item_relations(
    ctrl: AudioAnalysisController,
) -> None:
    """Deleting an item's analysis removes its relations and keeps those of other items."""
    await _play(ctrl, _track("t1", album="10"), -9.0)
    await _play(ctrl, _track("t2", album="10"), -11.0)

    await ctrl.delete_audio_analysis("t1", FS)

    assert {row[1] for row in await _relations(ctrl)} == {"t2"}


@pytest.mark.asyncio
async def test_no_estimate_without_database(ctrl: AudioAnalysisController) -> None:
    """Without the analysis database nothing is written or estimated, and nothing raises."""
    await ctrl.close_database()

    await ctrl.set_related_items(_streamdetails("t1"), _track("t1", album="10"))
    assert await ctrl.get_related_loudness(_streamdetails("t1"), _track("t1", "10")) is None


@pytest.mark.asyncio
async def test_recording_relations_does_not_wait_for_the_write(
    ctrl: AudioAnalysisController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recording returns before a slow write ends, and a failing write does not raise."""
    tasks: list[asyncio.Task[None]] = []
    ctrl.mass.create_task = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda coro: tasks.append(asyncio.ensure_future(coro))
    )
    release = asyncio.Event()

    async def _slow_write(*_args: Any) -> None:
        await release.wait()

    monkeypatch.setattr(ctrl, "set_related_items", _slow_write)
    ctrl.record_related_items(_streamdetails("t1"), _track("t1", album="10"))
    await asyncio.sleep(0)
    assert not tasks[0].done()
    release.set()
    await tasks[0]

    monkeypatch.setattr(ctrl, "set_related_items", AsyncMock(side_effect=RuntimeError("locked")))
    ctrl.record_related_items(_streamdetails("t1"), _track("t1", album="10"))
    with pytest.raises(RuntimeError):
        await tasks[1]


@pytest.mark.asyncio
async def test_stream_details_record_the_relations_of_the_streamed_item() -> None:
    """Fetching stream details for a queue item records the relations of what streams."""
    flac = AudioFormat(content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16)

    async def _get_stream_details(item_id: str, media_type: MediaType) -> StreamDetails:
        return StreamDetails(
            provider="tidal--abc",
            item_id=item_id,
            audio_format=flac,
            media_type=media_type,
            stream_type=StreamType.HTTP,
            path="http://localhost/track.flac",
            duration=200,
        )

    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = "tidal--abc"
    provider.domain = "tidal"
    provider.available = True
    provider.is_streaming_provider = True
    provider.stream_format_supersedes_catalog = False
    provider.get_stream_details = _get_stream_details
    mass = MagicMock()
    mass.get_provider.side_effect = lambda instance, **_kwargs: (
        provider if instance == "tidal--abc" else None
    )
    mass.providers = [provider]
    mass.player_queues.queue_data_or_none.return_value = None
    mass.webserver.auth.get_user = AsyncMock(return_value=None)
    set_music_source_access(mass, {"tidal--abc": None})
    mass.streams.get_config_value.return_value = -17
    mass.streams.audio.queue_channel_count.return_value = 2
    track = _track("79280548", album="10", provider="tidal--abc")
    track.provider_mappings = {
        ProviderMapping(
            item_id="79280548",
            provider_domain="tidal",
            provider_instance="tidal--abc",
            audio_format=flac,
        )
    }
    queue_item = QueueItem(
        queue_id="q1", queue_item_id="qi1", name=track.name, duration=200, media_item=track
    )

    streamdetails = await StreamsAudio(mass).get_stream_details(queue_item=queue_item)

    mass.streams.audio_analysis.record_related_items.assert_called_once_with(streamdetails, track)
