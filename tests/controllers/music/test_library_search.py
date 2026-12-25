"""Tests for the library search, literal and tolerant to spelling errors and number notations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from music_assistant_models.access import PlaylistAccess
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    Genre,
    Playlist,
    Podcast,
    ProviderMapping,
    Radio,
    Track,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.music.library_search import (
    FUZZY_TRIGRAM_LIMIT,
    fuzzy_search_terms,
    number_variants,
    rank_fuzzy_matches,
    trigram_match_expression,
)
from music_assistant.controllers.music.media import base, playlists

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

SEARCH_USER = User(user_id="search-user", username="search-user", role=UserRole.USER)


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        # number words to digits, in the groupings people speak
        ("twenty one pilots", ["21 pilots"]),
        ("Twenty-One Pilots", ["21 pilots"]),
        ("blink one eighty two", ["blink 182"]),
        ("nineteen eighty four", ["1984"]),
        ("three eleven", ["311"]),
        ("front two four two", ["front 242"]),
        ("haircut one hundred", ["haircut 100"]),
        ("one hundred eighty two", ["182"]),
        ("one hundred and one dalmatians", ["101 dalmatians"]),
        ("two thousand seventeen", ["2017"]),
        ("two thousand one hundred eighty two", ["2182"]),
        ("ten thousand maniacs", ["10000 maniacs"]),
        # digits to number words, up to 99
        ("21 pilots", ["twenty one pilots"]),
        ("3 doors down", ["three doors down"]),
        ("30 seconds to mars", ["thirty seconds to mars"]),
        ("blink 182", []),
        ("1984", []),
        ("007", []),
        # a number ends at the dash between artist and title
        ("nineteen eighty four - three eleven", ["1984 - 311"]),
        # one or two digits on their own are a part of too many names
        ("one", []),
        ("twenty one", []),
        ("zero 7", ["zero seven"]),
        ("u2 - one", []),
        ("u2 - nineteen eighty four", ["u2 - 1984"]),
        # nothing to convert
        ("someone like you", []),
        ("attention", []),
        ("hundreds of ways", []),
        ("", []),
        # letters that only equal those of a number word when case is ignored
        ("FİVE", []),
        ("\N{LATIN SMALL LETTER LONG S}ix", []),
    ],
)
def test_number_variants(search_query: str, expected: list[str]) -> None:
    """A query is offered with its numbers written the other way, if that makes a difference."""
    assert number_variants(search_query) == expected


@pytest.mark.parametrize(
    ("search_query", "name"),
    [
        ("hoodie ellen", "Hoodie Allen"),
        ("beetles", "The Beatles"),
        ("blurry faces", "Blurryface"),
        ("colplay", "Coldplay"),
        ("adelle", "Adele"),
        ("metalica", "Metallica"),
        ("led zepelin", "Led Zeppelin"),
        ("pink floid", "Pink Floyd"),
        ("nirvanna", "Nirvana"),
        ("rihana", "Rihanna"),
        ("ed sheran", "Ed Sheeran"),
        ("bohemian rapsody", "Bohemian Rhapsody"),
        ("dark side of the mon", "The Dark Side of the Moon (Remastered)"),
        ("21 pilotz", "Twenty One Pilots"),
        ("twenty one pilotz", "21 Pilots"),
        ("u2", "U2"),
        # a word that the name writes as a sign or leaves out
        ("simon and garfunkel", "Simon & Garfunkel"),
        ("the rolling stones", "Rolling Stones"),
    ],
)
def test_fuzzy_match(search_query: str, name: str) -> None:
    """A name that the query approximates, as a whole or in part, matches."""
    assert _matches(search_query, name)


@pytest.mark.parametrize(
    ("search_query", "name"),
    [
        # a name that only covers a part of the query
        ("hoodie ellen", "Ellen"),
        ("hoodie ellen", "Hoodie"),
        ("pink floid", "Pink"),
        ("the best of me", "Best"),
        ("twenty one pilots stressed out", "Out"),
        ("twenty one pilots stressed out", "Stressed Out"),
        ("comfortably numb live", "Comfortably Numb"),
        # a part of the query at the edge of a name
        ("train", "Rainbow"),
        ("heart", "Earth, Wind & Fire"),
        ("prince", "Principal"),
        # a different name
        ("stairway to heaven", "Highway to Hell"),
        ("michael jackson", "Janet Jackson"),
        ("one more time", "One More Night"),
        ("hello", "Hallo"),
        # one edit makes a short word another word
        ("muse", "Mouse"),
        ("abba", "Aba"),
        ("low", "Love"),
    ],
)
def test_no_fuzzy_match(search_query: str, name: str) -> None:
    """A name that is something else than the query does not match."""
    assert not _matches(search_query, name)


def test_rank_fuzzy_matches_best_first() -> None:
    """The name closest to the query comes first, whatever the order of the candidates."""
    candidates = [
        (1, "beatlestributeband"),
        (2, "beelesutherland"),
        (3, "thebeatles"),
        (4, "beatles"),
        (5, "thebeachboys"),
    ]
    assert rank_fuzzy_matches(["beetles"], candidates) == [4, 3, 2, 1]


def test_trigram_match_expression() -> None:
    """The expression holds each trigram of the terms once, and needs at least one."""
    assert trigram_match_expression(["adele", "adel"]) == '"ade" OR "del" OR "ele"'
    assert trigram_match_expression(["u2", ""]) is None
    # a long term is looked up by its start only
    expression = trigram_match_expression(["abcdefghijklmnopqrstuvwxyz0123456789"])
    assert expression is not None
    assert expression.split(" OR ") == [
        f'"{"abcdefghijklmnopqrstuvwxyz"[start : start + 3]}"'
        for start in range(FUZZY_TRIGRAM_LIMIT)
    ]


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        ("21 pilots", ["Twenty One Pilots"]),
        ("twenty one pilotz", ["Twenty One Pilots"]),
        ("21 pilotz", ["Twenty One Pilots"]),
        ("blink one eighty two", ["blink-182"]),
        ("hoodie ellen", ["Hoodie Allen"]),
        ("something else entirely", []),
    ],
)
async def test_search_artists(
    music_mass: MusicAssistant, search_query: str, expected: list[str]
) -> None:
    """An artist is found with a spelling error or its number written the other way."""
    for name in ("Twenty One Pilots", "Twenty One Pints", "blink-182", "Hoodie Allen", "Hoodie"):
        await _add_artist(music_mass, name)
    found = await music_mass.music.artists.search(search_query, "library")
    assert [artist.name for artist in found] == expected


async def test_search_long_name(music_mass: MusicAssistant) -> None:
    """A long name is found by a spelling error beyond the part that is looked up."""
    for name in ("The Presidents of the United States of America", "The Presidents"):
        await _add_artist(music_mass, name)
    found = await music_mass.music.artists.search(
        "the presidents of the united states of amerika", "library"
    )
    assert [artist.name for artist in found] == ["The Presidents of the United States of America"]


@pytest.mark.parametrize("artists_in_library", [True, False])
@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        ("21 Pilots - blurryface", ["Blurryface"]),
        ("twenty one pilots - blurry faces", ["Blurryface"]),
        ("21 pilots - blurry faces", ["Blurryface"]),
        ("twenty one pilotz - blurryface", ["Blurryface"]),
        ("blurry faces", ["Blurryface", "Blurryfaced"]),
        ("twenty one pilotz", ["Blurryface", "Trench"]),
        # the album is there, but of someone else
        ("twenty one pilotz - best of", []),
        ("someone else entirely - blurryface", []),
    ],
)
async def test_search_albums(
    music_mass: MusicAssistant, artists_in_library: bool, search_query: str, expected: list[str]
) -> None:
    """An album is found through an approximate title, artist or both."""
    pilots = await _add_artist(music_mass, "Twenty One Pilots", in_library=artists_in_library)
    other = await _add_artist(music_mass, "Hoodie Allen", in_library=artists_in_library)
    await _add_album(music_mass, "Blurryface", pilots)
    await _add_album(music_mass, "Trench", pilots)
    await _add_album(music_mass, "Blurryfaced", other)
    await _add_album(music_mass, "Best Of", other)
    found = await music_mass.music.albums.search(search_query, "library")
    assert [album.name for album in found] == expected


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        ("21 pilots - stressed out", ["Stressed Out"]),
        ("twenty one pilotz - stresed out", ["Stressed Out"]),
        ("twenty one pilotz", ["Ride", "Stressed Out"]),
        ("stresed out", ["Stressed Out", "Stressed Out Loud"]),
    ],
)
async def test_search_tracks(
    music_mass: MusicAssistant, search_query: str, expected: list[str]
) -> None:
    """A track is found through an approximate title, artist or both."""
    pilots = await _add_artist(music_mass, "Twenty One Pilots")
    other = await _add_artist(music_mass, "Hoodie Allen")
    await _add_track(music_mass, "Stressed Out Loud", other)
    await _add_track(music_mass, "Stressed Out", pilots)
    await _add_track(music_mass, "Ride", pilots)
    await _add_track(music_mass, "Out", other)
    found = await music_mass.music.tracks.search(search_query, "library")
    assert [track.name for track in found] == expected


async def test_search_artist_items_after_titles(music_mass: MusicAssistant) -> None:
    """Approximate titles come before the other tracks of an approximate artist, each once."""
    metallica = await _add_artist(music_mass, "Metallica")
    cover_band = await _add_artist(music_mass, "Aaa Cover Band")
    await _add_track(music_mass, "Battery", metallica)
    await _add_track(music_mass, "Metallica", metallica)
    await _add_track(music_mass, "Metallica Tribute", cover_band)
    await _add_track(music_mass, "Another Song", cover_band)
    found = await music_mass.music.tracks.search("metalica", "library")
    assert [track.name for track in found] == ["Metallica", "Metallica Tribute", "Battery"]
    found = await music_mass.music.tracks.search("metalica", "library", limit=2)
    assert [track.name for track in found] == ["Metallica", "Metallica Tribute"]


async def test_search_title_of_approximate_artist(music_mass: MusicAssistant) -> None:
    """A title is matched among the tracks of the approximate artists, the closest artist first."""
    metallica = await _add_artist(music_mass, "Metallica")
    tribute_band = await _add_artist(music_mass, "Metallica Tribute Band")
    await _add_track(music_mass, "Master of Puppets", tribute_band)
    await _add_track(music_mass, "Master of Puppets", metallica)
    await _add_track(music_mass, "Iffy", tribute_band)
    await _add_track(music_mass, "If", metallica)
    found = await music_mass.music.tracks.search("metalica - master of pupets", "library")
    assert [track.artists[0].name for track in found] == ["Metallica", "Metallica Tribute Band"]
    # a title too short for the trigram index
    found = await music_mass.music.tracks.search("metalica - if", "library")
    assert [track.name for track in found] == ["If", "Iffy"]


@pytest.mark.parametrize(
    ("item_cls", "media_type", "extra_fields"),
    [
        (Playlist, MediaType.PLAYLIST, {"owner": "Test"}),
        (Radio, MediaType.RADIO, {}),
        (Podcast, MediaType.PODCAST, {}),
        (Audiobook, MediaType.AUDIOBOOK, {}),
        (Genre, MediaType.GENRE, {"translation_key": "test"}),
    ],
)
async def test_search_other_media_types(
    music_mass: MusicAssistant,
    item_cls: type[Playlist | Radio | Podcast | Audiobook | Genre],
    media_type: MediaType,
    extra_fields: dict[str, Any],
) -> None:
    """Any type of item is found by an approximate name and by its number written differently."""
    controller: Any = music_mass.music.get_controller(media_type)
    for name in ("Zydecoo Ninety Nine", "Ninety Kinds"):
        await controller.add_item_to_library(
            item_cls(
                item_id="0",
                provider="library",
                name=name,
                provider_mappings=set() if media_type == MediaType.GENRE else {_mapping()},
                **extra_fields,
            )
        )
    for search_query in ("zydecoo 99", "zidecoo ninety nine", "zidecoo 99"):
        found = await controller.search(search_query, "library")
        assert [item.name for item in found] == ["Zydecoo Ninety Nine"]


async def test_fuzzy_search_follows_the_genre_listing(music_mass: MusicAssistant) -> None:
    """A genre that the genre listing leaves out does not take the place of one it shows."""
    genres = [
        await music_mass.music.genres.add_item_to_library(
            Genre(item_id="0", provider="library", name=name, provider_mappings=set())
        )
        for name in ("Zydecoo", "Zydecoo Blues")
    ]
    await music_mass.music.genres.remove_item_from_library(genres[0].item_id)
    found = await music_mass.music.genres.search("zidecoo", "library", limit=1)
    assert [genre.name for genre in found] == ["Zydecoo Blues"]


async def test_search_best_match_first_within_limit(music_mass: MusicAssistant) -> None:
    """The best matches are returned, in that order, when there are more than the limit."""
    for name in ("A Coldplay Tribute Evening", "Coldplay Tribute", "Coldplay", "Cold Chisel"):
        await _add_artist(music_mass, name)
    found = await music_mass.music.artists.search("colplay", "library")
    assert [artist.name for artist in found] == [
        "Coldplay",
        "Coldplay Tribute",
        "A Coldplay Tribute Evening",
    ]
    found = await music_mass.music.artists.search("colplay", "library", limit=2)
    assert [artist.name for artist in found] == ["Coldplay", "Coldplay Tribute"]


@pytest.mark.parametrize(
    ("media_type", "search_query", "expected"),
    [
        (MediaType.ARTIST, "pilots", ["21 Pilots", "Pilots United", "Twenty One Pilots"]),
        (MediaType.ARTIST, "21 pilots", ["21 Pilots"]),
        (MediaType.TRACK, "21 pilots", ["Ride"]),
        (MediaType.TRACK, "21 pilots - ride", ["Ride"]),
    ],
)
async def test_literal_hit_is_not_extended(
    music_mass: MusicAssistant, media_type: MediaType, search_query: str, expected: list[str]
) -> None:
    """A search with a literal hit returns only that, without looking for approximate names."""
    for name, track_name in (
        ("21 Pilots", "Ride"),
        ("Twenty One Pilots", "Rides"),
        ("Pilots United", "Rode"),
        ("21 Pilotz", "Ryde"),
    ):
        await _add_track(music_mass, track_name, await _add_artist(music_mass, name))
    controller = music_mass.music.get_controller(media_type)
    literal = await controller.library_items(search=search_query, limit=25, summary=False)
    with patch.object(
        base, "trigram_match_expression", side_effect=AssertionError("fuzzy search entered")
    ):
        found = await controller.search(search_query, "library")
    assert [item.name for item in found] == expected
    assert found == literal


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        ("metalica", ["Metallica Visible", "Battery"]),
        ("metalica - baterry", ["Battery"]),
        ("metalica - metalica", ["Metallica Visible"]),
    ],
)
async def test_fuzzy_search_hides_what_the_user_may_not_see(
    music_mass: MusicAssistant, search_query: str, expected: list[str]
) -> None:
    """Items of a music source hidden from the user, or outside the library, are not found."""
    metallica = await _add_artist(music_mass, "Metallica")
    await _add_track(music_mass, "Metallica", metallica, provider_instance="hidden_inst")
    await _add_track(music_mass, "Battery", metallica, provider_instance="hidden_inst")
    await _add_track(music_mass, "Metallica", metallica, in_library=False)
    await _add_track(music_mass, "Metallica Visible", metallica)
    await _add_track(music_mass, "Battery", metallica)
    with (
        patch.object(base, "get_current_user", return_value=SEARCH_USER),
        patch.object(base, "visible_music_sources", return_value={"test_inst"}),
    ):
        found = await music_mass.music.tracks.search(search_query, "library")
    assert [track.name for track in found] == expected
    assert all(
        mapping.provider_instance == "test_inst"
        for track in found
        for mapping in track.provider_mappings
    )


async def test_fuzzy_search_hides_a_private_playlist(music_mass: MusicAssistant) -> None:
    """A playlist of another user that is not shared is not found."""
    for name, owner in (("Morning Coffee", "other-user"), ("Morning Coffee Mix", "search-user")):
        await music_mass.music.playlists.add_item_to_library(
            Playlist(
                item_id="0",
                provider="library",
                name=name,
                owner="Test",
                provider_mappings={_mapping("builtin_inst")},
                access=PlaylistAccess(owner=owner),
            )
        )
    with patch.object(base, "visible_music_sources", return_value=None):
        found = await music_mass.music.playlists.search("mornin coffee", "library")
        assert len(found) == 2
        with (
            patch.object(base, "get_current_user", return_value=SEARCH_USER),
            patch.object(playlists, "get_current_user", return_value=SEARCH_USER),
        ):
            found = await music_mass.music.playlists.search("mornin coffee", "library")
    assert [playlist.name for playlist in found] == ["Morning Coffee Mix"]


def _matches(search_query: str, name: str) -> bool:
    """Return whether the name is a fuzzy match for the search query."""
    candidates = [(1, create_safe_string(name, True, True))]
    return rank_fuzzy_matches(fuzzy_search_terms(search_query), candidates) == [1]


def _mapping(provider_instance: str = "test_inst", in_library: bool = True) -> ProviderMapping:
    """Create a mapping to a unique item of a provider."""
    return ProviderMapping(
        item_id=uuid4().hex,
        provider_domain=provider_instance.removesuffix("_inst"),
        provider_instance=provider_instance,
        in_library=in_library,
    )


async def _add_artist(mass: MusicAssistant, name: str, in_library: bool = True) -> Artist:
    """Add an artist to the database."""
    return await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name=name,
            provider_mappings={_mapping(in_library=in_library)},
        )
    )


async def _add_album(mass: MusicAssistant, name: str, artist: Artist) -> Album:
    """Add an album of an artist to the database."""
    return await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name=name,
            provider_mappings={_mapping()},
            artists=UniqueList([artist]),
        )
    )


async def _add_track(
    mass: MusicAssistant,
    name: str,
    artist: Artist,
    provider_instance: str = "test_inst",
    in_library: bool = True,
) -> Track:
    """Add a track of an artist to the database."""
    return await mass.music.tracks.add_item_to_library(
        Track(
            item_id="0",
            provider="library",
            name=name,
            provider_mappings={_mapping(provider_instance, in_library)},
            artists=UniqueList([artist]),
        )
    )
