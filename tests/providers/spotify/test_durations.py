"""Tests for the durations the Spotify provider takes from the Spotify API."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Audiobook

from music_assistant.providers.spotify.parsers import (
    parse_audiobook,
    parse_podcast_episode,
    parse_track,
)
from music_assistant.providers.spotify.provider import SpotifyProvider

# a duration in milliseconds as Spotify gives it and in seconds as it is kept. The first
# two tell a kept fraction from one that is cut and from one that is rounded
_DURATIONS = [(256013, 256.013), (275999, 275.999), (180000, 180)]


def _make_provider(chapters: list[dict[str, Any]] | None = None) -> SpotifyProvider:
    """
    Return a Spotify provider that needs no Spotify account.

    :param chapters: The chapters Spotify lists for every audiobook.
    """
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.manifest = MagicMock(domain="spotify")
    provider.logger = MagicMock()
    provider._audiobooks_supported = True
    provider.backend = MagicMock()
    provider._get_audiobook_chapters_data = AsyncMock(  # type: ignore[method-assign]
        return_value=chapters or []
    )
    return provider


def _track(**duration: int) -> dict[str, Any]:
    """Return a track as the Spotify API gives it."""
    return {
        "id": "track1",
        "name": "Track 1",
        "external_urls": {"spotify": "https://open.spotify.com/track/track1"},
        "is_local": False,
        "is_playable": True,
        "explicit": False,
        **duration,
    }


def _episode(**duration: int | None) -> dict[str, Any]:
    """Return a podcast episode as the Spotify API gives it."""
    return {
        "id": "episode1",
        "name": "Episode 1",
        "external_urls": {"spotify": "https://open.spotify.com/episode/episode1"},
        **duration,
    }


def _audiobook(**duration: int) -> dict[str, Any]:
    """Return an audiobook as the Spotify API gives it."""
    return {
        "id": "book1",
        "name": "Book 1",
        "external_urls": {"spotify": "https://open.spotify.com/show/book1"},
        **duration,
    }


def _chapters(*durations_ms: int) -> list[dict[str, Any]]:
    """Return the chapters of an audiobook as the Spotify API lists them."""
    return [
        {"id": f"chapter{idx}", "name": f"Chapter {idx}", "duration_ms": duration_ms}
        for idx, duration_ms in enumerate(durations_ms, start=1)
    ]


@pytest.mark.parametrize(("duration_ms", "duration"), _DURATIONS)
def test_track_keeps_its_milliseconds(duration_ms: int, duration: float) -> None:
    """A track is as long as Spotify says, to the millisecond."""
    track = parse_track(_track(duration_ms=duration_ms), _make_provider())

    assert track.duration == duration


@pytest.mark.parametrize(("duration_ms", "duration"), _DURATIONS)
def test_podcast_episode_keeps_its_milliseconds(duration_ms: int, duration: float) -> None:
    """A podcast episode is as long as Spotify says, to the millisecond."""
    episode = parse_podcast_episode(_episode(duration_ms=duration_ms), _make_provider())

    assert episode.duration == duration


@pytest.mark.parametrize(
    "episode", [_episode(), _episode(duration_ms=None)], ids=["absent", "null"]
)
def test_podcast_episode_without_a_duration(episode: dict[str, Any]) -> None:
    """A podcast episode Spotify gives no duration for has none."""
    assert parse_podcast_episode(episode, _make_provider()).duration == 0


@pytest.mark.parametrize(("duration_ms", "duration"), _DURATIONS)
def test_audiobook_keeps_its_milliseconds(duration_ms: int, duration: float) -> None:
    """An audiobook is as long as Spotify says, to the millisecond."""
    audiobook = parse_audiobook(_audiobook(duration_ms=duration_ms), _make_provider())

    assert audiobook.duration == duration


def test_audiobook_without_a_duration() -> None:
    """An audiobook Spotify gives no duration for has none until its chapters are read."""
    assert parse_audiobook(_audiobook(), _make_provider()).duration == 0


async def test_audiobook_is_as_long_as_its_chapters() -> None:
    """The duration of an audiobook is the sum of its chapters, to the millisecond."""
    provider = _make_provider(_chapters(256013, 275999, 180000))
    audiobook = parse_audiobook(_audiobook(), provider)

    await provider._add_audiobook_chapters(audiobook)

    assert audiobook.duration == pytest.approx(712.012)
    assert audiobook.metadata.chapters is not None
    assert [chapter.end for chapter in audiobook.metadata.chapters] == pytest.approx(
        [256.013, 532.012, 712.012]
    )


async def test_audiobook_without_chapters_keeps_its_duration() -> None:
    """An audiobook Spotify lists no chapters for keeps the duration it has."""
    provider = _make_provider()
    audiobook = Audiobook(
        item_id="book1", provider="spotify--test", name="Book 1", provider_mappings=set()
    )

    await provider._add_audiobook_chapters(audiobook)

    assert audiobook.duration == 0


@pytest.mark.parametrize(
    ("chapters_ms", "duration"),
    [((256013, 275999), 532.012), ((180000, 60000), 240), ((256013,), 256.013)],
)
async def test_audiobook_stream_is_as_long_as_its_chapters(
    chapters_ms: tuple[int, ...], duration: float
) -> None:
    """The stream of an audiobook lasts the sum of its chapters, to the millisecond."""
    provider = _make_provider(_chapters(*chapters_ms))

    streamdetails = await provider.get_stream_details("book1", MediaType.AUDIOBOOK)

    assert streamdetails.duration == duration
