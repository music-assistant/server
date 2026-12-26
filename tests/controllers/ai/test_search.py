"""Tests for AI search."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    RateLimited,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import Album, Artist, Audiobook, ProviderMapping, Track
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.ai.search import (
    SUGGESTION_MEDIA_TYPES,
    build_search_query,
    parse_suggestions,
)
from music_assistant.controllers.music.library_search import is_near_exact_match, sort_search_result
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.helpers.api import APICommandHandler, parse_arguments
from music_assistant.helpers.json import json_dumps

from .common import Clock, create_text_plugin, set_up_controller

if TYPE_CHECKING:
    from collections.abc import Generator

    from music_assistant.mass import MusicAssistant

QUEEN = {"media_type": "track", "name": "Bohemian Rhapsody", "artist": "Queen"}
QUEEN_SUGGESTION = {
    "media_type": MediaType.TRACK,
    "name": "Bohemian Rhapsody",
    "artist": "Queen",
    "search_query": "Queen - Bohemian Rhapsody",
}


def _user(user_id: str, role: UserRole = UserRole.USER) -> User:
    """Create a user."""
    return User(user_id=user_id, username=user_id, role=role)


OUTSIDERS = [_user("guest", UserRole.GUEST), _user("service", UserRole.SERVICE), None]


def _reply(*candidates: Any) -> str:
    """Return the reply of an engine with the given candidates."""
    return json.dumps({"candidates": candidates})


def _parse(*candidates: Any, search_query: str = "typed text") -> list[Any]:
    """Return the suggestions in a reply with the given candidates."""
    return list(parse_suggestions(_reply(*candidates), SUGGESTION_MEDIA_TYPES, search_query))


@pytest.fixture(autouse=True)
def member() -> Generator[None]:
    """Run each test as a member."""
    set_current_user(_user("member"))
    yield
    set_current_user(None)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Return the clock of the AI controller."""
    return Clock(monkeypatch)


async def test_suggestions(mass_minimal: MusicAssistant) -> None:
    """The engine is asked once, with the typed text, and its candidates become searches."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.return_value = _reply(
        QUEEN,
        {"media_type": "artist", "name": "Queen"},
        {"media_type": "radio", "name": "Queen FM"},
    )
    controller = await set_up_controller(mass_minimal, plugin)

    suggestions = await controller.get_search_suggestions(' that "mama" song\nof queen ')

    assert suggestions == [
        QUEEN_SUGGESTION,
        {
            "media_type": MediaType.ARTIST,
            "name": "Queen",
            "artist": None,
            "search_query": "Queen",
        },
        {
            "media_type": MediaType.RADIO,
            "name": "Queen FM",
            "artist": None,
            "search_query": "Queen FM",
        },
    ]
    plugin.ai_query.assert_awaited_once()
    prompt = plugin.ai_query.await_args.args[0]
    assert prompt.endswith('\n\nText: "that \\"mama\\" song\\nof queen"')
    assert "- media_type is one of: track, album, artist, radio, podcast, audiobook.\n" in prompt


async def test_commands_take_and_return_plain_data(mass_minimal: MusicAssistant) -> None:
    """The API commands take the media types as text and return serializable results."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.return_value = _reply(QUEEN)
    controller = await set_up_controller(mass_minimal, plugin)
    handler = APICommandHandler.parse("ai/search/suggestions", controller.get_search_suggestions)

    args = parse_arguments(
        handler.signature,
        handler.type_hints,
        {"search_query": "queen mama song", "media_types": ["track", "playlist"]},
    )
    result = await controller.get_search_suggestions(**args)

    assert "- media_type is one of: track.\n" in plugin.ai_query.await_args.args[0]
    assert json.loads(json_dumps(result)) == [{**QUEEN_SUGGESTION, "media_type": "track"}]


async def test_info(mass_minimal: MusicAssistant) -> None:
    """A member sees which engine is asked and for what, without the engine being called."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)

    info = await controller.get_search_info()

    assert json.loads(json_dumps(info)) == {
        "engine_name": "Plugin A | Alpha",
        "media_types": ["track", "album", "artist", "radio", "podcast", "audiobook"],
    }
    plugin.ai_query.assert_not_awaited()


async def test_no_engine(mass_minimal: MusicAssistant) -> None:
    """Without a default text engine there is no AI search."""
    controller = await set_up_controller(mass_minimal)

    assert await controller.get_search_info() is None
    with pytest.raises(ActionUnavailable) as exc_info:
        await controller.get_search_suggestions("queen mama song")
    assert exc_info.value.translation_key == "no_text_engine"


@pytest.mark.parametrize("user", OUTSIDERS)
async def test_info_is_only_for_members(mass_minimal: MusicAssistant, user: User | None) -> None:
    """A guest, a service account and an unknown caller are told there is no AI search."""
    controller = await set_up_controller(mass_minimal, create_text_plugin("alpha"))
    set_current_user(user)

    assert await controller.get_search_info() is None


@pytest.mark.parametrize("user", OUTSIDERS)
async def test_suggestions_are_only_for_members(
    mass_minimal: MusicAssistant, user: User | None
) -> None:
    """A guest, a service account and an unknown caller are refused before the engine is asked."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    set_current_user(user)

    with pytest.raises(InsufficientPermissions):
        await controller.get_search_suggestions("queen mama song")
    plugin.ai_query.assert_not_awaited()


@pytest.mark.parametrize(
    ("search_query", "media_types"),
    [
        ("", None),
        ("  ab  ", None),
        ("a" * 201, None),
        ("12 34 !?", None),
        ("https://open.spotify.com/track/1", None),
        ("queen mama song", [MediaType.PLAYLIST, MediaType.GENRE]),
        ("queen mama song", []),
    ],
)
async def test_nothing_to_ask(
    mass_minimal: MusicAssistant, search_query: str, media_types: list[MediaType] | None
) -> None:
    """A text that describes no music, or media types AI search can not suggest, ask nothing."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)

    assert await controller.get_search_suggestions(search_query, media_types) == []
    plugin.ai_query.assert_not_awaited()


@pytest.mark.parametrize("search_query", [" abc ", "a" * 200])
async def test_shortest_and_longest_text(mass_minimal: MusicAssistant, search_query: str) -> None:
    """A text of 3 and one of 200 characters are still asked."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)

    await controller.get_search_suggestions(search_query)

    plugin.ai_query.assert_awaited_once()


@pytest.mark.parametrize(
    "reply",
    [
        "I think you mean Queen",
        "",
        f"Sure: {_reply(QUEEN)}",
        json.dumps([QUEEN]),
        json.dumps({"candidates": QUEEN}),
        json.dumps({"results": [QUEEN]}),
        "null",
        _reply(QUEEN) + " " * 4000,
    ],
)
async def test_unusable_reply(mass_minimal: MusicAssistant, reply: str) -> None:
    """A reply in another form than asked for is a failure, after which the user can ask again."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.return_value = reply
    controller = await set_up_controller(mass_minimal, plugin)

    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.get_search_suggestions("queen mama song")
    assert exc_info.value.translation_key == "text_engine_failed"
    assert str(exc_info.value) == "The AI engine could not answer"

    plugin.ai_query.return_value = _reply(QUEEN)
    assert await controller.get_search_suggestions("queen mama song") == [QUEEN_SUGGESTION]


def test_reply_in_a_code_fence() -> None:
    """A model can wrap its reply in a code fence."""
    reply = f"```json\n{_reply(QUEEN)}\n```"

    assert parse_suggestions(reply, SUGGESTION_MEDIA_TYPES, "typed text") == [QUEEN_SUGGESTION]


def test_reply_of_the_maximum_length() -> None:
    """A reply of exactly 4,000 characters is still read."""
    reply = _reply(QUEEN).ljust(4000)

    assert parse_suggestions(reply, SUGGESTION_MEDIA_TYPES, "typed text") == [QUEEN_SUGGESTION]


@pytest.mark.parametrize(
    "candidate",
    [
        "Bohemian Rhapsody",
        {**QUEEN, "media_type": "playlist"},
        {**QUEEN, "media_type": "unknown"},
        {**QUEEN, "media_type": ["track"]},
        {"name": "Bohemian Rhapsody"},
        {**QUEEN, "name": ""},
        {**QUEEN, "name": " \x00\n "},
        {**QUEEN, "name": "a" * 201},
        {**QUEEN, "name": 39},
        {"media_type": "track", "artist": "Queen"},
        {**QUEEN, "artist": "a" * 201},
        {**QUEEN, "artist": ["Queen"]},
        {**QUEEN, "name": "https://open.spotify.com/track/1"},
        {**QUEEN, "artist": "Queen spotify://artist/1"},
    ],
)
def test_unusable_candidate(candidate: Any) -> None:
    """A candidate that breaks a rule is dropped, the others stay."""
    assert _parse(candidate, QUEEN) == [QUEEN_SUGGESTION]


def test_media_type_that_was_not_asked_for() -> None:
    """A candidate of a type the caller did not ask for is dropped."""
    assert parse_suggestions(_reply(QUEEN), [MediaType.ALBUM], "typed text") == []


def test_names_are_cleaned() -> None:
    """Control characters and extra spaces are taken out of the names."""
    candidate = {**QUEEN, "name": " Bohemian \n\x07 Rhap\x00sody ", "artist": "\tQueen "}

    assert _parse(candidate) == [QUEEN_SUGGESTION]


@pytest.mark.parametrize("media_type", ["artist", "radio", "podcast"])
def test_artist_of_a_type_without_artist(media_type: str) -> None:
    """The artist of a type that has none is ignored, whatever it is."""
    for artist in ("Queen", 39):
        suggestions = _parse({"media_type": media_type, "name": "Queen FM", "artist": artist})

        assert [(x["artist"], x["search_query"]) for x in suggestions] == [(None, "Queen FM")]


@pytest.mark.parametrize("candidate", [{**QUEEN, "artist": None}, {**QUEEN, "artist": ""}])
def test_no_artist(candidate: dict[str, Any]) -> None:
    """A track without an artist is searched by its name."""
    assert _parse(candidate) == [
        {**QUEEN_SUGGESTION, "artist": None, "search_query": "Bohemian Rhapsody"}
    ]


def test_at_most_three_without_doubles() -> None:
    """The first three candidates that give another search are kept, in the order of the reply."""
    suggestions = _parse(
        QUEEN,
        {**QUEEN, "name": "BOHEMIAN  rhapsody", "artist": "queen"},
        {**QUEEN, "media_type": "album"},
        {**QUEEN, "artist": "Panic! At The Disco"},
        {**QUEEN, "artist": "Pentatonix"},
        {**QUEEN, "artist": "The Muppets"},
    )

    assert [(x["media_type"], x["artist"]) for x in suggestions] == [
        (MediaType.TRACK, "Queen"),
        (MediaType.TRACK, "Panic! At The Disco"),
        (MediaType.TRACK, "Pentatonix"),
    ]


def test_the_typed_text_is_no_suggestion() -> None:
    """A suggestion to search for what the user typed is dropped."""
    artist = {"media_type": "artist", "name": "Queen"}

    assert _parse(QUEEN, search_query="queen -  BOHEMIAN rhapsody") == []
    assert _parse(artist, QUEEN, search_query=" QUEEN ") == [QUEEN_SUGGESTION]


async def test_search_query_finds_the_item(music_mass: MusicAssistant) -> None:
    """The search text of each type finds its item in the library and puts it first."""

    def details(name: str) -> dict[str, Any]:
        mapping = ProviderMapping(
            item_id=uuid4().hex,
            provider_domain="test",
            provider_instance="test_inst",
            in_library=True,
        )
        return {
            "item_id": "0",
            "provider": "library",
            "name": name,
            "provider_mappings": {mapping},
        }

    music = music_mass.music
    queen = await music.artists.add_item_to_library(Artist(**details("Queen")))
    author = await music.artists.add_item_to_library(Artist(**details("Frank Herbert")))
    track = await music.tracks.add_item_to_library(
        Track(**details("Bohemian Rhapsody"), artists=UniqueList([queen]))
    )
    album = await music.albums.add_item_to_library(
        Album(**details("Jazz"), artists=UniqueList([queen]))
    )
    book = await music.audiobooks.add_item_to_library(
        Audiobook(**details("Dune"), authors=UniqueList([author]))
    )

    for media_type, item, artist_name in (
        (MediaType.TRACK, track, "Queen"),
        (MediaType.ALBUM, album, "Queen"),
        (MediaType.AUDIOBOOK, book, "Frank Herbert"),
    ):
        search_query = build_search_query(media_type, item.name, artist_name)
        result = await music.search_library(search_query, [media_type])
        found = [*result.tracks, *result.albums, *result.audiobooks]
        assert [x.item_id for x in found] == [item.item_id], media_type
        assert is_near_exact_match(found[0], search_query)


def test_search_query_puts_the_artist_first() -> None:
    """The ordinary search ranks the title by the artist before the same title by another."""

    def track(artist_name: str) -> Track:
        mappings = {ProviderMapping(item_id="1", provider_domain="test", provider_instance="test")}
        artist = Artist(
            item_id=artist_name, provider="test", name=artist_name, provider_mappings=mappings
        )
        return Track(
            item_id=artist_name,
            provider="test",
            name="Hurt",
            artists=UniqueList([artist]),
            provider_mappings=mappings,
        )

    search_query = build_search_query(MediaType.TRACK, "Hurt", "Johnny Cash")
    items = sort_search_result(search_query, [track("Nine Inch Nails"), track("Johnny Cash")])

    assert [item.item_id for item in items] == ["Johnny Cash", "Nine Inch Nails"]


async def test_answers_are_kept_for_an_hour(mass_minimal: MusicAssistant, clock: Clock) -> None:
    """The same question is answered without the engine, for every user and without a limit."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.return_value = _reply(QUEEN)
    controller = await set_up_controller(mass_minimal, plugin)
    await controller.get_search_suggestions("queen mama song")
    set_current_user(_user("other"))

    clock.now += 3599
    for _ in range(20):
        assert await controller.get_search_suggestions(" Queen  MAMA song ") == [QUEEN_SUGGESTION]
    plugin.ai_query.assert_awaited_once()

    clock.now += 1
    await controller.get_search_suggestions("queen mama song")
    assert plugin.ai_query.await_count == 2


async def test_an_empty_answer_is_kept_and_an_error_is_not(mass_minimal: MusicAssistant) -> None:
    """Asking again after an empty answer costs no call, asking again after an error does."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for _ in range(2):
        assert await controller.get_search_suggestions("nothing known") == []
    plugin.ai_query.assert_awaited_once()
    # an answer without a usable candidate is an empty one as well
    plugin.ai_query.return_value = _reply({**QUEEN, "media_type": "playlist"})
    for _ in range(2):
        assert await controller.get_search_suggestions("nothing usable") == []
    assert plugin.ai_query.await_count == 2

    plugin.ai_query.side_effect = ValueError
    with pytest.raises(ResourceTemporarilyUnavailable):
        await controller.get_search_suggestions("queen mama song")
    plugin.ai_query.side_effect = None
    plugin.ai_query.return_value = _reply(QUEEN)
    assert await controller.get_search_suggestions("queen mama song") == [QUEEN_SUGGESTION]


async def test_answers_are_kept_per_engine_and_media_types(mass_minimal: MusicAssistant) -> None:
    """Another engine or other media types make another question, their order does not."""
    plugin = create_text_plugin("alpha", "bravo")
    controller = await set_up_controller(mass_minimal, plugin)
    track, album = MediaType.TRACK, MediaType.ALBUM

    await controller.get_search_suggestions("queen mama song")
    await controller.get_search_suggestions("queen mama song", [track, album])
    await controller.get_search_suggestions("queen mama song", [album, track, MediaType.GENRE])
    assert plugin.ai_query.await_count == 2

    mass_minimal.config.set_raw_core_config_value("ai", "text_engine", "plugin_a/bravo")
    await controller.get_search_suggestions("queen mama song")
    assert plugin.ai_query.await_count == 3
    assert plugin.ai_query.await_args.kwargs == {"engine_id": "bravo"}


async def test_the_oldest_answer_makes_room(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """With too many answers the one that was stored first is forgotten, also before its hour."""
    monkeypatch.setattr("music_assistant.controllers.ai.search.MAX_CACHE_ENTRIES", 2)
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    await controller.get_search_suggestions("first")
    clock.now += 1800
    await controller.get_search_suggestions("second")
    # asked again after its hour, the first answer is the newest one
    clock.now += 1800
    await controller.get_search_suggestions("first")
    assert plugin.ai_query.await_count == 3

    # both kept answers are fresh, and the second is the oldest
    await controller.get_search_suggestions("third")
    for search_query in ("first", "third"):
        await controller.get_search_suggestions(search_query)
    assert plugin.ai_query.await_count == 4
    await controller.get_search_suggestions("second")
    assert plugin.ai_query.await_count == 5


async def test_one_request_at_a_time_per_user(mass_minimal: MusicAssistant) -> None:
    """A user who waits for an answer can not ask another question, another user can."""
    plugin = create_text_plugin("alpha")
    asked = asyncio.Event()
    answer = asyncio.Event()

    async def reply_later(*_args: str, **_kwargs: str) -> str:
        asked.set()
        await answer.wait()
        return _reply(QUEEN)

    plugin.ai_query.side_effect = reply_later
    controller = await set_up_controller(mass_minimal, plugin)
    first = asyncio.create_task(controller.get_search_suggestions("first question"))
    await asked.wait()

    with pytest.raises(ResourceBusyError) as exc_info:
        await controller.get_search_suggestions("second question")
    assert exc_info.value.translation_key == "text_engine_busy"
    assert plugin.ai_query.await_count == 1

    answer.set()
    set_current_user(_user("other"))
    await controller.get_search_suggestions("second question")
    set_current_user(_user("member"))
    assert await first == [QUEEN_SUGGESTION]
    await controller.get_search_suggestions("third question")


async def test_calls_per_minute_per_user(mass_minimal: MusicAssistant, clock: Clock) -> None:
    """A user gets six calls in any minute, which leaves room for another user."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for number in range(6):
        await controller.get_search_suggestions(f"question {number}")

    clock.now += 59
    with pytest.raises(ResourceBusyError):
        await controller.get_search_suggestions("question 6")
    assert plugin.ai_query.await_count == 6

    set_current_user(_user("other"))
    await controller.get_search_suggestions("question 6")

    set_current_user(_user("member"))
    clock.now += 1
    await controller.get_search_suggestions("question 7")
    assert plugin.ai_query.await_count == 8


async def test_a_refused_call_does_not_count_for_the_user(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """A request that the engine never saw leaves the calls of the user as they were."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    # an engine that asks for a wait is left alone from its first error
    plugin.ai_query.side_effect = RateLimited("slow down")
    with pytest.raises(ResourceTemporarilyUnavailable):
        await controller.get_search_suggestions("question")
    plugin.ai_query.side_effect = None

    clock.now += 59
    for _ in range(10):
        with pytest.raises(ResourceBusyError):
            await controller.get_search_suggestions("question")

    clock.now += 1
    for number in range(6):
        await controller.get_search_suggestions(f"question {number}")
    assert plugin.ai_query.await_count == 7


async def test_nothing_personal_is_logged(
    mass_minimal: MusicAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The typed text and the reply stay out of the log, whether the engine answers or fails."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    # not in the calls themselves, as the traceback of an error shows those lines
    text = "SECRET-TEXT"
    plugin.ai_query.return_value = _reply({**QUEEN, "name": "SECRET-REPLY"})
    await controller.get_search_suggestions(f"{text} 1")
    plugin.ai_query.return_value = "SECRET-REPLY is no JSON"
    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.get_search_suggestions(text)
    # a caller may log the error with its traceback
    controller.logger.error("Failed", exc_info=exc_info.value)
    plugin.ai_query.side_effect = ValueError("SECRET-REPLY")
    with pytest.raises(ResourceTemporarilyUnavailable):
        await controller.get_search_suggestions(text)

    assert plugin.ai_query.await_count == 3
    assert "The AI engine plugin_a/alpha failed" in caplog.text
    assert "SECRET" not in caplog.text
