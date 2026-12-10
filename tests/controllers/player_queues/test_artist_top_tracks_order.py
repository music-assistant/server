"""
Tests for the ranked artist order (``ArtistOrder.TOP_TRACKS_IN_ORDER``).

The ranked order plays an artist's top tracks in the order the provider ranks them, instead of
shuffling them like the other song order does. It is the one order that ignores the
tracks-to-play selection: the ranked listing itself decides what plays. When no provider ranks
the artist, it falls back to the selected tracks, which then play shuffled.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from music_assistant_models.media_items import Artist, ProviderMapping, Track
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.player_queues.constants import (
    CONF_DEFAULT_ENQUEUE_ORDER_ARTIST,
    CONF_DEFAULT_ENQUEUE_SELECT_ARTIST,
    ArtistOrder,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

RANKED = ("First", "Second", "Third")


def _library_mapping() -> set[ProviderMapping]:
    """Create a single library provider mapping with a unique provider item id."""
    return {
        ProviderMapping(
            item_id=uuid4().hex,
            provider_domain="library",
            provider_instance="library",
            in_library=True,
        )
    }


def _track(name: str) -> Track:
    """Build a playable track as a provider ranks it."""
    return Track(
        item_id=name,
        provider="test",
        name=name,
        provider_mappings={
            ProviderMapping(item_id=name, provider_domain="test", provider_instance="test")
        },
    )


def _set_order(mass: MusicAssistant, order: ArtistOrder) -> None:
    """Set the artist order option."""
    mass.config.set_raw_core_config_value(
        "player_queues", CONF_DEFAULT_ENQUEUE_ORDER_ARTIST, order.value
    )


def _set_selection(mass: MusicAssistant, selection: str) -> None:
    """Set the artist selection option."""
    mass.config.set_raw_core_config_value(
        "player_queues", CONF_DEFAULT_ENQUEUE_SELECT_ARTIST, selection
    )


async def _library_artist(mass: MusicAssistant) -> Artist:
    """Add a library artist and return the stored item."""
    return await mass.music.artists.add_item_to_library(
        Artist(item_id="0", provider="library", name="ABBA", provider_mappings=_library_mapping())
    )


async def _library_track(mass: MusicAssistant, name: str, artist: Artist) -> None:
    """Add a minimal library track credited to the artist."""
    await mass.music.tracks.add_item_to_library(
        Track(
            item_id="0",
            provider="library",
            name=name,
            provider_mappings=_library_mapping(),
            artists=UniqueList([artist]),
        )
    )


async def test_ranked_order_plays_top_tracks_in_provider_order(mass: MusicAssistant) -> None:
    """The ranked order keeps the order the provider returns the artist's top tracks in."""
    artist = await _library_artist(mass)
    mass.music.artists.top_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track(name) for name in RANKED]
    )
    _set_order(mass, ArtistOrder.TOP_TRACKS_IN_ORDER)

    resolved = await mass.player_queues._media_resolver.resolve_artist_tracks(artist)

    assert [track.name for track in resolved.tracks] == list(RANKED)
    assert resolved.plays_in_order is True
    assert resolved.plays_albums is False
    mass.music.artists.top_tracks.assert_awaited_once_with(
        artist.item_id, artist.provider, limit=None
    )


@pytest.mark.parametrize("selection", ["library_tracks", "prefer_library", "library_album_tracks"])
async def test_ranked_order_ignores_the_selection_setting(
    mass: MusicAssistant, selection: str
) -> None:
    """The ranked order always plays the top tracks, whatever the selection says."""
    artist = await _library_artist(mass)
    mass.music.artists.top_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track(name) for name in RANKED]
    )
    _set_selection(mass, selection)
    _set_order(mass, ArtistOrder.TOP_TRACKS_IN_ORDER)

    resolved = await mass.player_queues._media_resolver.resolve_artist_tracks(artist)

    assert [track.name for track in resolved.tracks] == list(RANKED)


async def test_shuffled_order_still_shuffles_top_tracks(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shuffled order is unchanged: top tracks play in a random order."""
    artist = await _library_artist(mass)
    mass.music.artists.top_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track(name) for name in RANKED]
    )
    _set_selection(mass, "top_tracks")
    _set_order(mass, ArtistOrder.SHUFFLED_TRACKS)
    # make the shuffle deterministic: reverse the batch instead of randomising it
    monkeypatch.setattr(random, "shuffle", list.reverse)

    resolved = await mass.player_queues._media_resolver.resolve_artist_tracks(artist)

    assert [track.name for track in resolved.tracks] == list(reversed(RANKED))
    assert resolved.plays_in_order is False


async def test_ranked_order_falls_back_to_the_selected_tracks(mass: MusicAssistant) -> None:
    """A library artist no provider ranks falls back to the selected tracks, shuffled."""
    artist = await _library_artist(mass)
    await _library_track(mass, "Local", artist)
    _set_selection(mass, "prefer_library")
    _set_order(mass, ArtistOrder.TOP_TRACKS_IN_ORDER)

    resolved = await mass.player_queues._media_resolver.resolve_artist_tracks(artist)

    assert [track.name for track in resolved.tracks] == ["Local"]
    assert resolved.plays_in_order is False
    assert resolved.plays_albums is False
