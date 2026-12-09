"""Tests for the player-queue genre track selection (``get_genre_tracks``)."""

from __future__ import annotations

import logging
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Album, Artist, Genre, ProviderMapping, Track

from music_assistant.controllers.player_queues.media_resolver import MediaResolver


def _track(name: str, *, available: bool = True) -> Track:
    # a mapping is needed for the track to count as available
    mapping = ProviderMapping(
        item_id=name, provider_domain="test", provider_instance="test", available=available
    )
    return Track(item_id=name, provider="test", name=name, provider_mappings={mapping})


def _artist(name: str) -> Artist:
    return Artist(item_id=name, provider="test", name=name, provider_mappings=set())


def _album(name: str) -> Album:
    return Album(item_id=name, provider="test", name=name, provider_mappings=set())


def _genre() -> Genre:
    return Genre(item_id="1", provider="library", name="Jazz", provider_mappings=set())


def _fake_resolver(
    albums: list[Album], artists: list[Artist] | None = None, tracks: list[Track] | None = None
) -> MagicMock:
    """Create a mock resolver whose genre maps to the given tracks, albums and artists only."""
    fake = MagicMock()
    fake.mass.music.genres.mapped_media = AsyncMock(
        return_value=(tracks or [], albums, artists or [])
    )
    return fake


async def test_genre_tracks_skip_failing_artist() -> None:
    """One artist whose tracks cannot be fetched is skipped; the other artists still contribute."""
    fake = _fake_resolver([], [_artist("Broken"), _artist("Fine")])

    async def _top_tracks(item_id: str, _provider: str, **_kwargs: Any) -> list[Track]:
        if item_id == "Broken":
            raise MediaNotFoundError("provider returned garbage")
        return [_track("Song")]

    fake.mass.music.artists.top_tracks = AsyncMock(side_effect=_top_tracks)

    result = await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), None)

    assert [track.name for track in result] == ["Song"]
    # an artist a provider no longer lists is noted, not warned about on every play
    fake.logger.log.assert_called_once()
    assert fake.logger.log.call_args.args[0] == logging.DEBUG


async def test_genre_tracks_fall_back_when_top_tracks_are_unavailable() -> None:
    """Top tracks that are all unavailable do not stand in for the artist's playable tracks."""
    fake = _fake_resolver([], [_artist("Artist")])
    fake.mass.music.artists.top_tracks = AsyncMock(return_value=[_track("Gone", available=False)])
    fake.mass.music.artists.tracks = AsyncMock(return_value=[_track("Song")])

    result = await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), None)

    assert [track.name for track in result] == ["Song"]
    fake.mass.music.artists.tracks.assert_awaited_once_with("Artist", "test", limit=None)
    fake.logger.log.assert_not_called()


async def test_genre_tracks_skip_failing_album() -> None:
    """One album whose tracks cannot be fetched is skipped; the other albums still contribute."""
    albums = [_album("Broken"), _album("Fine")]
    fake = _fake_resolver(albums)

    async def _album_tracks(album: Album, _start_item: str | None) -> list[Track]:
        if album.name == "Broken":
            raise MediaNotFoundError("provider returned garbage")
        return [_track("Song")]

    fake.get_album_tracks = AsyncMock(side_effect=_album_tracks)

    result = await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), None)

    assert [track.name for track in result] == ["Song"]
    fake.logger.log.assert_called_once()
    assert fake.logger.log.call_args.args[0] == logging.DEBUG


async def test_genre_tracks_raise_when_nothing_playable() -> None:
    """With every source failing and nothing to play, the provider error still surfaces."""
    fake = _fake_resolver([_album("Broken")])
    fake.get_album_tracks = AsyncMock(side_effect=MediaNotFoundError("provider returned garbage"))

    with pytest.raises(MediaNotFoundError):
        await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), None)


@pytest.mark.parametrize("start_item", [None, "Third", "test://track/Third"])
async def test_genre_tracks_play_the_available_mapped_tracks(start_item: str | None) -> None:
    """The genre's own available tracks are played, from the start item on when one is given."""
    tracks = [_track("First"), _track("Second", available=False), _track("Third"), _track("Last")]
    fake = _fake_resolver([], tracks=tracks)

    result = await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), start_item)

    expected = ["Third", "Last"] if start_item else ["First", "Third", "Last"]
    assert [track.name for track in result] == expected


async def test_genre_tracks_list_a_track_once() -> None:
    """A track the genre, its albums and its artists all hold is listed once, where it came first."""
    first, second = _track("First"), _track("Second")
    fake = _fake_resolver(
        [_album("Album")], [_artist("Artist"), _artist("Other")], tracks=[first, second]
    )
    fake.get_album_tracks = AsyncMock(
        return_value=[_track("Opener"), _track("Second"), _track("Closer")]
    )

    async def _top_tracks(item_id: str, _provider: str, **_kwargs: Any) -> list[Track]:
        if item_id == "Artist":
            return [_track("First")]
        return [_track("Opener"), _track("Single")]

    fake.mass.music.artists.top_tracks = AsyncMock(side_effect=_top_tracks)

    result = await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), None)

    assert [track.name for track in result] == ["First", "Second", "Opener", "Closer", "Single"]
    assert result[0] is first
    assert result[1] is second
