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
_SYMPHONY_41 = "Symphony No. 41 in C Major, K. 551: 4. Molto allegro"
# "Twenty-One" in full width letters
_FULL_WIDTH_TWENTY_ONE = "Twenty-One".translate({code: code + 0xFEE0 for code in range(0x21, 0x7F)})


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        # number words to digits, in the groupings people speak
        ("twenty one pilots", ["21 pilots"]),
        ("Twenty-One Pilots", ["21 Pilots"]),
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
        # a number ends at the dash between artist and title, a title can hold a dash too
        ("nineteen eighty four - three eleven", ["1984 - 311"]),
        ("Rush - Part - One", ["Rush - Part - 1"]),
        # the rest of the query stays as it is
        ("KoЯn - twenty one gun salute", ["KoЯn - 21 gun salute"]),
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


def test_number_variants_of_a_long_run_of_number_words() -> None:
    """A run of number words too long to be one number is read in parts."""
    assert len(number_variants("thousand " * 1500)) == 1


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
        # the number of the query, written the other way or next to another number
        ("sum forty one", "Sum 41"),
        ("catch twenty two", "Catch 22nd Street"),
        ("one twenty one pilots", "Area 121 Pilots"),
        ("number one", "Number 1 (2011 Remaster)"),
        ("symphony no. 41", "Symphony No. 41 in C Major, K. 551: 4. Molto allegro"),
        ("k. 551", "Symphony No. 41 in C Major, K. 551: 4. Molto allegro"),
        ("op 27 no 2 monlight", "Sonata 14 Op 27 No 2 Moonlight"),
        # a number that the name spells in its own way
        ("twenty one pilotz", "TWENTY ØNE PILØTS"),
        ("21 pilots", f"{_FULL_WIDTH_TWENTY_ONE} Pilots 2024"),
        ("prelude no. one", "Prelude No. 01 in C Major"),
        # numbers in a row that the query or the name writes as one
        ("one two step", "1, 2 Step"),
        ("1 2 stepp", "One Two Step"),
        ("four forty four", "4:44"),
        ("piano sonata no. 14 op. 27/2", "Piano Sonata No. 14, Op. 27 No. 2"),
        ("27/2 moonlight sonata", "Op. 27 No. 2 Moonlight Sonata"),
        # no number in the name where the query has one
        ("one republik", "OneRepublic"),
        ("one republik", "OneRepublic (Live 2013)"),
        ("one republik", "2013 Live: OneRepublic"),
        ("shrek 2", "Shrek"),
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
        # another number than that of the query
        ("the one", "The 1975"),
        ("number one", "Number 10"),
        ("sum forty one", "Sum 412"),
        ("twenty one pilots", "121 Pilots"),
        ("symphony no. 5", "Symphony No. 9"),
        ("part 4", "Part Fourteen"),
        ("track two", "Track 20"),
        ("shrek 2", "Shrek (2001 Soundtrack)"),
        ("twenty two pilots", f"{_FULL_WIDTH_TWENTY_ONE} Pilots"),
        ("u2", "U2000"),
        # the number of the query further on in the name, another one at its place
        ("symphony no. four", "Symphony No. 41 in C Major, K. 551: 4. Molto allegro"),
        ("symphony no. 4", "Symphony No. 41: 4. Molto allegro"),
        ("symphony no. five", "Symphony No. 6 (5th Movement)"),
        # another number next to a spelling error
        ("symphny no. 5", "Symphony No. 9 (Live)"),
        ("symphony 5", "Symphony 9 Live at the Proms"),
        ("5 symphnies live", "The 9 Symphonies Live"),
        ("piano concerto nr 5", "Piano Concerto No 9 Live"),
    ],
)
def test_no_fuzzy_match(search_query: str, name: str) -> None:
    """A name that is something else than the query does not match."""
    assert not _matches(search_query, name)


@pytest.mark.parametrize(
    ("name", "search_query", "numbers"),
    [
        ("Symphony No. 5 in C Minor, Op. 67", "symphony no. {}", {5}),
        ("Symphony No. 5 in C Minor, Op. 67", "symphny no. {}", {5}),
        ("Piano Sonata No. 14, Op. 27 No. 2", "op. 27 no. {}", {2}),
        # a word that the query leaves out
        ("Symphony No. 5 in C Minor, Op. 67", "symphony {}", {5}),
        # the same words twice
        ("Violin Concerto No. 11 / Violin Concerto No. 3", "violin concrto no. {}", {3, 11}),
        # another number right after or before the one of the query
        ("Golden Years 3 (1989 Remaster)", "glden years {}", {3}),
        ("07. Golden Years 3", "golden years {}", {3}),
        ("Symphony No. 41 in C Major, K. 551: 4. Molto allegro", "symphony no. {}", {41}),
        ("Symphony No. 41 in C Major, K. 551: 4. Molto allegro", "{} nolto allegro", {4}),
        # numbers in a row may be one number
        ("Symphony No. 6 (5th Movement)", "symphony no. {}", {6, 65}),
        ("1, 2 Step", "{} step", {2, 12}),
    ],
)
def test_fuzzy_match_number_at_its_place(name: str, search_query: str, numbers: set[int]) -> None:
    """A name matches with the number it has at the place of the match, and with no other."""
    matching = {number for number in range(200) if _matches(search_query.format(number), name)}
    assert matching == numbers


def test_rank_fuzzy_matches_best_first() -> None:
    """The name closest to the query comes first, whatever the order of the candidates."""
    names = ["Beatles Tribute Band", "Beele Sutherland", "The Beatles", "Beatles", "The Beach Boys"]
    candidates = [_candidate(item_id, name) for item_id, name in enumerate(names, start=1)]
    assert rank_fuzzy_matches("beetles", candidates) == [4, 3, 2, 1]


def test_no_search_terms_match_nothing() -> None:
    """A query without a letter or digit has no terms, and so matches no name."""
    assert fuzzy_search_terms("!!! - ...") == []
    assert rank_fuzzy_matches("!!! - ...", [_candidate(1, "Metallica")]) == []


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
        # the number written the other way is one more spelling: the close name follows
        ("21 pilots", ["Twenty One Pilots", "Twenty One Pints"]),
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
    found = await music_mass.music.artists.search_library_tolerant(search_query)
    assert [artist.name for artist in found] == expected


async def test_search_long_name(music_mass: MusicAssistant) -> None:
    """A long name is found by a spelling error beyond the part that is looked up."""
    for name in ("The Presidents of the United States of America", "The Presidents"):
        await _add_artist(music_mass, name)
    found = await music_mass.music.artists.search_library_tolerant(
        "the presidents of the united states of amerika"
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
        # an approximate artist on its own does not bring its albums
        ("twenty one pilotz", []),
        # the album is there, but of someone else
        ("twenty one pilotz - best of", []),
        ("someone else entirely - blurryface", []),
    ],
)
async def test_search_albums(
    music_mass: MusicAssistant, artists_in_library: bool, search_query: str, expected: list[str]
) -> None:
    """An album is found through an approximate title, or "artist - title" with either."""
    pilots = await _add_artist(music_mass, "Twenty One Pilots", in_library=artists_in_library)
    other = await _add_artist(music_mass, "Hoodie Allen", in_library=artists_in_library)
    await _add_album(music_mass, "Blurryface", pilots)
    await _add_album(music_mass, "Trench", pilots)
    await _add_album(music_mass, "Blurryfaced", other)
    await _add_album(music_mass, "Best Of", other)
    found = await music_mass.music.albums.search_library_tolerant(search_query)
    assert [album.name for album in found] == expected


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        ("21 pilots - stressed out", ["Stressed Out"]),
        ("twenty one pilotz - stresed out", ["Stressed Out"]),
        ("stresed out", ["Stressed Out", "Stressed Out Loud"]),
        # an approximate artist on its own does not bring its tracks
        ("twenty one pilotz", []),
    ],
)
async def test_search_tracks(
    music_mass: MusicAssistant, search_query: str, expected: list[str]
) -> None:
    """A track is found through an approximate title, or "artist - title" with either."""
    pilots = await _add_artist(music_mass, "Twenty One Pilots")
    other = await _add_artist(music_mass, "Hoodie Allen")
    await _add_track(music_mass, "Stressed Out Loud", other)
    await _add_track(music_mass, "Stressed Out", pilots)
    await _add_track(music_mass, "Ride", pilots)
    await _add_track(music_mass, "Out", other)
    found = await music_mass.music.tracks.search_library_tolerant(search_query)
    assert [track.name for track in found] == expected


async def test_search_title_of_approximate_artist(music_mass: MusicAssistant) -> None:
    """A title is matched among the tracks of the approximate artists, the closest artist first."""
    metallica = await _add_artist(music_mass, "Metallica")
    tribute_band = await _add_artist(music_mass, "Metallica Tribute Band")
    await _add_track(music_mass, "Master of Puppets", tribute_band)
    await _add_track(music_mass, "Master of Puppets", metallica)
    await _add_track(music_mass, "Iffy", tribute_band)
    await _add_track(music_mass, "If", metallica)
    found = await music_mass.music.tracks.search_library_tolerant("metalica - master of pupets")
    assert [track.artists[0].name for track in found] == ["Metallica", "Metallica Tribute Band"]
    # a title too short for the trigram index
    found = await music_mass.music.tracks.search_library_tolerant("metalica - if")
    assert [track.name for track in found] == ["If", "Iffy"]
    # a title without a letter or digit
    assert await music_mass.music.tracks.search_library_tolerant("metalica - !!!") == []


async def test_search_number_that_runs_on_in_a_name(music_mass: MusicAssistant) -> None:
    """A number written as words does not find a name with a longer number, nor its items."""
    longer_number = await _add_artist(music_mass, "The 1975")
    await _add_album(music_mass, "Notes", longer_number)
    await _add_album(music_mass, "Number 10", longer_number)
    await _add_track(music_mass, "Chocolate", longer_number)
    same_number = await _add_artist(music_mass, "Sum 41")
    await _add_track(music_mass, "Fat Lip", same_number)
    await _add_track(music_mass, "Lip Service", await _add_artist(music_mass, "Sum 412"))
    music = music_mass.music
    for controller in (music.artists, music.albums, music.tracks):
        assert await controller.search_library_tolerant("the one") == []
    assert await music.tracks.search_library_tolerant("the one - chocolate") == []
    assert await music.albums.search_library_tolerant("number one") == []
    found_artists = await music.artists.search_library_tolerant("sum forty one")
    assert [artist.name for artist in found_artists] == ["Sum 41"]
    found_tracks = await music.tracks.search_library_tolerant("sum forty one - lip")
    assert [track.name for track in found_tracks] == ["Fat Lip"]


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        # another number, close as the names are
        ("beethoven - symphony no. 5", []),
        ("beethoven - symphony no. five", []),
        ("beethovn - symphony no. 9", ["Symphony No. 9"]),
        # the words of a number at the start of a longer one
        ("beethoven - part 4", []),
        ("beethoven - part 14", ["Part Fourteen"]),
        # the number next to another one, in a literal and in an approximate match
        ("beethoven - concerto number one", ["Concerto Number 1 (2011 Remaster)"]),
        ("beethoven - concrto number one", ["Concerto Number 1 (2011 Remaster)"]),
        ("concrto number one", ["Concerto Number 1 (2011 Remaster)"]),
        # the number of the query is a later number of the title, not the one at its place
        ("beethoven - symphony no. four", []),
        ("beethoven - symphony no. 41", [_SYMPHONY_41]),
        # a number the title writes with a zero, or apart from the next one
        ("beethoven - prelude no. one", ["Prelude No. 01 in C Major"]),
        ("beethoven - piano sonata no. 14 op. 27/2", ["Piano Sonata No. 14, Op. 27 No. 2"]),
    ],
)
async def test_search_number_in_a_title(
    music_mass: MusicAssistant, search_query: str, expected: list[str]
) -> None:
    """A number of the query has to be the number at that place in the title."""
    artist = await _add_artist(music_mass, "Beethoven")
    for name in (
        "Symphony No. 9",
        "Part Fourteen",
        "Concerto Number 1 (2011 Remaster)",
        _SYMPHONY_41,
        "Prelude No. 01 in C Major",
        "Piano Sonata No. 14, Op. 27 No. 2",
    ):
        await _add_track(music_mass, name, artist)
    found = await music_mass.music.tracks.search_library_tolerant(search_query)
    assert [track.name for track in found] == expected


async def test_search_number_of_the_artist_is_not_that_of_the_title(
    music_mass: MusicAssistant,
) -> None:
    """A number in the name of the artist says nothing about the number in the title."""
    artist = await _add_artist(music_mass, "2 Unlimited")
    await _add_track(music_mass, "Track 20", artist)
    assert await music_mass.music.tracks.search_library_tolerant("2 unlimited - track two") == []
    await _add_track(music_mass, "Track 2", artist)
    found = await music_mass.music.tracks.search_library_tolerant("2 unlimited - track two")
    assert [track.name for track in found] == ["Track 2"]


@pytest.mark.parametrize("artist_name", ["U2", "22"])
async def test_search_title_of_short_artist_name(
    music_mass: MusicAssistant, artist_name: str
) -> None:
    """An artist name too short for the trigram index is found when it is the query itself."""
    artist = await _add_artist(music_mass, artist_name)
    tribute_band = await _add_artist(music_mass, f"{artist_name} Tribute Band")
    await _add_track(music_mass, "Vertigo", tribute_band)
    await _add_track(music_mass, "Vertigo", artist)
    found = await music_mass.music.tracks.search_library_tolerant(f"{artist_name} - vertgo")
    assert [track.artists[0].name for track in found] == [artist_name]


@pytest.mark.parametrize(
    ("item_cls", "media_type", "extra_fields"),
    [
        (Playlist, MediaType.PLAYLIST, {"owner": "Test"}),
        (Radio, MediaType.RADIO, {}),
        (Podcast, MediaType.PODCAST, {}),
        (Audiobook, MediaType.AUDIOBOOK, {}),
        (Genre, MediaType.GENRE, {}),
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
        item = await controller.add_item_to_library(
            item_cls(
                item_id="0",
                provider="library",
                name=name,
                provider_mappings=set() if media_type == MediaType.GENRE else {_mapping()},
                **extra_fields,
            )
        )
        if media_type == MediaType.GENRE:
            # only a genre that has media is found
            await controller.add_media_mapping(item.item_id, MediaType.TRACK, 1)
    for search_query in ("zydecoo 99", "zidecoo ninety nine", "zidecoo 99"):
        found = await controller.search_library_tolerant(search_query)
        assert [item.name for item in found] == ["Zydecoo Ninety Nine"]


async def test_fuzzy_search_follows_the_genre_listing(music_mass: MusicAssistant) -> None:
    """A genre that the genre listing leaves out does not take the place of one it shows."""
    genres = [
        await music_mass.music.genres.add_item_to_library(
            Genre(item_id="0", provider="library", name=name, provider_mappings=set())
        )
        for name in ("Zydecoo", "Zydecoo Blues")
    ]
    for genre in genres:
        await music_mass.music.genres.add_media_mapping(genre.item_id, MediaType.TRACK, 1)
    await music_mass.music.genres.remove_item_from_library(genres[0].item_id)
    found = await music_mass.music.genres.search_library_tolerant("zidecoo", limit=1)
    assert [genre.name for genre in found] == ["Zydecoo Blues"]


async def test_search_best_match_first_within_limit(music_mass: MusicAssistant) -> None:
    """The best matches are returned, in that order, when there are more than the limit."""
    for name in ("A Coldplay Tribute Evening", "Coldplay Tribute", "Coldplay", "Cold Chisel"):
        await _add_artist(music_mass, name)
    found = await music_mass.music.artists.search_library_tolerant("colplay")
    assert [artist.name for artist in found] == [
        "Coldplay",
        "Coldplay Tribute",
        "A Coldplay Tribute Evening",
    ]
    found = await music_mass.music.artists.search_library_tolerant("colplay", limit=2)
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
    music_mass_with_cache: MusicAssistant,
    media_type: MediaType,
    search_query: str,
    expected: list[str],
) -> None:
    """A global search with a literal library hit returns only that, no approximate names."""
    music_mass = music_mass_with_cache
    for name, track_name in (
        ("21 Pilots", "Ride"),
        ("Twenty One Pilots", "Rides"),
        ("Pilots United", "Rode"),
        ("21 Pilotz", "Ryde"),
    ):
        await _add_track(music_mass, track_name, await _add_artist(music_mass, name))
    with patch.object(
        base.MediaControllerBase,
        "search_library_tolerant",
        side_effect=AssertionError("tolerant search entered"),
    ):
        found = await music_mass.music.search(search_query, [media_type])
    assert [item.name for item in getattr(found, f"{media_type.value}s")] == expected


async def test_only_the_global_search_is_tolerant(music_mass_with_cache: MusicAssistant) -> None:
    """The global search finds the approximate names, a search of one media type stays literal."""
    music_mass = music_mass_with_cache
    await _add_track(music_mass, "Stressed Out", await _add_artist(music_mass, "Twenty One Pilots"))
    assert await music_mass.music.artists.search("21 pilotz", "library") == []
    found = await music_mass.music.search("twenty one pilotz", [MediaType.ARTIST, MediaType.TRACK])
    assert [artist.name for artist in found.artists] == ["Twenty One Pilots"]


async def test_literal_match_keeps_approximate_names_of_other_media_types_out(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """A request without a media type gets the literal match, not a guess of another type."""
    music_mass = music_mass_with_cache
    await _add_track(music_mass, "Chill Vibe", await _add_artist(music_mass, "DJ"))
    await music_mass.music.playlists.add_item_to_library(
        Playlist(
            item_id="0",
            provider="library",
            name="My Chill Vibes",
            owner="Test",
            provider_mappings={_mapping("builtin_inst")},
        )
    )
    found = await music_mass.music.search("chill vibes", [MediaType.TRACK])
    assert [track.name for track in found.tracks] == ["Chill Vibe"]
    found = await music_mass.music.search("chill vibes")
    assert not found.tracks
    assert [playlist.name for playlist in found.playlists] == ["My Chill Vibes"]
    by_name = await music_mass.music.get_item_by_name("chill vibes")
    assert by_name is not None
    assert by_name.name == "My Chill Vibes"


async def test_track_lookup_by_name_is_not_tolerant(music_mass_with_cache: MusicAssistant) -> None:
    """A track looked up by name is not that title by an artist with a name that comes close."""
    music_mass = music_mass_with_cache
    await _add_track(
        music_mass, "I Can See Clearly Now", await _add_artist(music_mass, "Johnny Cash")
    )
    found = await music_mass.music.search("Johnny Nash - I Can See Clearly Now", [MediaType.TRACK])
    assert [track.name for track in found.tracks] == ["I Can See Clearly Now"]
    get_track_by_name = music_mass.music.get_track_by_name
    assert await get_track_by_name("I Can See Clearly Now", "Johnny Nash") is None
    by_cash = await get_track_by_name("I Can See Clearly Now", "Johnny Cash")
    assert by_cash is not None
    assert by_cash.artists[0].name == "Johnny Cash"


@pytest.mark.parametrize(
    ("search_query", "expected"),
    [
        ("metalica", ["Metallica Visible"]),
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
        found = await music_mass.music.tracks.search_library_tolerant(search_query)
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
        found = await music_mass.music.playlists.search_library_tolerant("mornin coffee")
        assert len(found) == 2
        with (
            patch.object(base, "get_current_user", return_value=SEARCH_USER),
            patch.object(playlists, "get_current_user", return_value=SEARCH_USER),
        ):
            found = await music_mass.music.playlists.search_library_tolerant("mornin coffee")
    assert [playlist.name for playlist in found] == ["Morning Coffee Mix"]


def _candidate(item_id: int, name: str) -> tuple[int, str, str]:
    """Return an item as a candidate for the fuzzy ranking."""
    return (item_id, create_safe_string(name, True, True), name)


def _matches(search_query: str, name: str) -> bool:
    """Return whether the name is a fuzzy match for the search query."""
    return rank_fuzzy_matches(search_query, [_candidate(1, name)]) == [1]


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
