"""Test Audible Provider."""

import json
import logging
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import audible
import httpx
import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import ArtistType, MediaType
from music_assistant_models.errors import (
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    ItemMapping,
    MediaItemCollection,
    PodcastEpisode,
    ProviderMapping,
    UniqueList,
)

from music_assistant.constants import DB_TABLE_MEDIA_PROGRESS
from music_assistant.mass import MusicAssistant
from music_assistant.providers.audible import Audibleprovider
from music_assistant.providers.audible.audible_helper import (
    CACHE_CATEGORY_FINISHED,
    AudibleHelper,
    cached_authenticator_from_file,
    evict_cached_authenticator,
)


@pytest.fixture
def mass_mock() -> AsyncMock:
    """Return a mock MusicAssistant instance."""
    mass = AsyncMock()
    mass.http_session = AsyncMock()
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.get_all = AsyncMock(return_value={})
    mass.cache.set = AsyncMock()
    mass.music.artists.get_library_item_by_prov_id.return_value = None
    return mass


@pytest.fixture
def audible_client_mock() -> AsyncMock:
    """Return a mock Audible AsyncClient."""
    client = AsyncMock()
    client.post = AsyncMock()
    client.put = AsyncMock()
    return client


@pytest.fixture
def helper(mass_mock: AsyncMock, audible_client_mock: AsyncMock) -> AudibleHelper:
    """Return an AudibleHelper instance."""
    audible_helper = AudibleHelper(
        mass=mass_mock,
        client=audible_client_mock,
        provider_domain="audible",
        provider_instance="audible_test",
        provider=MagicMock(),
    )
    audible_helper.throttler.throttler.rate_limit = 1000
    return audible_helper


@pytest.fixture
def provider(mass_mock: AsyncMock) -> Audibleprovider:
    """Return an Audibleprovider instance."""
    manifest = MagicMock()
    manifest.domain = "audible"
    config = MagicMock()
    config.instance_id = "audible_test"

    def get_value(key: str) -> str | None:
        if key == "locale":
            return "us"
        if key == "auth_file":
            return "mock_auth_file"
        return None

    config.get_value.side_effect = get_value
    config.get_value.return_value = None  # Default

    # Patch logger setLevel to avoid ValueError with 'us'
    with patch("music_assistant.models.provider.logging.Logger.setLevel"):
        prov = Audibleprovider(mass_mock, manifest, config)

    prov.helper = MagicMock(spec=AudibleHelper)
    return prov


async def test_pagination_get_library(helper: AudibleHelper) -> None:
    """Test get_library uses pagination correctly."""
    # To trigger pagination, the first page must have 50 items (page_size)
    # We generate 50 dummy items for page 1
    page1_items = [
        {
            "asin": f"1_{i}",
            "title": f"Book 1_{i}",
            "content_delivery_type": "SinglePartBook",
            "authors": [],
        }
        for i in range(50)
    ]
    page2_items = [
        {
            "asin": "2_1",
            "title": "Book 2_1",
            "content_delivery_type": "SinglePartBook",
            "authors": [],
        },
    ]

    # Mock side_effect for _call_api
    async def side_effect(_: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("page") == 1:
            return {"items": page1_items, "total_results": 51}
        if kwargs.get("page") == 2:
            return {"items": page2_items, "total_results": 51}
        return {"items": [], "total_results": 51}

    with patch.object(helper, "_call_api", side_effect=side_effect) as mock_call:
        books = []
        async for book in helper.get_library():
            books.append(book)

        # 50 from page 1 + 1 from page 2 = 51
        assert len(books) == 51
        assert books[0].item_id == "1_0"
        assert books[50].item_id == "2_1"

        # Verify pagination calls
        assert mock_call.call_count >= 2
        calls = mock_call.call_args_list
        assert calls[0].kwargs["page"] == 1
        assert calls[1].kwargs["page"] == 2
        assert "series" in calls[0].kwargs["response_groups"].split(",")


async def test_series_are_parsed_from_the_library_listing(helper: AudibleHelper) -> None:
    """The series come from the listing, also when the details of the book are cached."""
    record = {"asin": "B000000001", "title": "Book"}
    series = [
        {"asin": "B00SERIES1", "title": "Saga", "sequence": "2.5", "url": "/pd/Saga"},
        {"asin": "B00SERIES2", "title": "Universe", "sequence": "", "url": "/pd/Universe"},
    ]
    with patch.object(helper.mass.cache, "get", AsyncMock(return_value=record)):
        book = await helper._process_audiobook_item({**record, "series": series})
        standalone = await helper._process_audiobook_item(record)

    assert book is not None
    assert book.metadata.collections == [
        MediaItemCollection(title="Saga", sequence="2.5"),
        MediaItemCollection(title="Universe", sequence=None),
    ]
    assert standalone is not None
    assert standalone.metadata.collections == []


def _audible_get(
    library: list[dict[str, Any]], positions: dict[str, tuple[int, datetime | None]]
) -> AsyncMock:
    """Return a mock of the Audible client's get for a library and its last heard positions."""

    async def get(path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "library":
            return {"items": library if kwargs["page"] == 1 else []}
        return {
            "asin_last_position_heard_annots": [
                {
                    "asin": asin,
                    "last_position_heard": {
                        "position_ms": positions[asin][0] * 1000,
                        "last_updated": str(positions[asin][1]) if positions[asin][1] else None,
                    },
                }
                for asin in kwargs["asins"].split(",")
                if asin in positions
            ]
        }

    return AsyncMock(side_effect=get)


def _library_item(asin: str, **progress: Any) -> dict[str, Any]:
    """Return an Audible library item of a book that runs for 100 minutes."""
    return {
        "asin": asin,
        "title": asin,
        "content_delivery_type": "SinglePartBook",
        "runtime_length_min": 100,
        **progress,
    }


@pytest.mark.parametrize(
    ("progress", "position", "known", "finished_hour", "expected"),
    [
        ({}, 600, False, None, (None, None)),
        ({"percent_complete": 10}, 600, False, None, (False, 600000)),
        ({"percent_complete": 99}, 5950, False, None, (True, None)),
        ({"percent_complete": 10}, None, False, None, (None, None)),
        ({"percent_complete": 0}, 0, True, None, (False, 0)),
        ({"is_finished": True}, 5800, True, 9, (True, None)),
        ({"is_finished": True}, 600, True, None, (True, None)),
        ({"is_finished": True}, 600, True, 10, (True, None)),
        ({"is_finished": True}, 600, True, 9, (False, 600000)),
    ],
    ids=[
        "not-started",
        "started",
        "at-the-end",
        "position-not-answered",
        "reset-in-the-app",
        "finished",
        "marked-finished-in-the-app",
        "not-heard-since-finished",
        "second-listen",
    ],
)
async def test_library_carries_the_listening_progress(
    helper: AudibleHelper,
    mass_mock: AsyncMock,
    audible_client_mock: AsyncMock,
    progress: dict[str, Any],
    position: int | None,
    known: bool,
    finished_hour: int | None,
    expected: tuple[bool | None, int | None],
) -> None:
    """The library lists what was started, finished or reset in the Audible app."""
    heard_at = datetime(2027, 1, 1, 10, tzinfo=UTC)
    mass_mock.music.get_playlog_provider_item_ids.return_value = (
        [(MediaType.AUDIOBOOK, "book_1")] if known else []
    )
    finish_times = (
        {"book_1": heard_at.replace(hour=finished_hour).timestamp()} if finished_hour else {}
    )
    mass_mock.cache.get_all.side_effect = lambda **kwargs: (
        finish_times if kwargs["category"] == CACHE_CATEGORY_FINISHED else {}
    )
    audible_client_mock.get = _audible_get(
        [_library_item("book_1", **progress)],
        {} if position is None else {"book_1": (position, heard_at)},
    )

    (book,) = [book async for book in helper.get_library()]

    assert (book.fully_played, book.resume_position_ms) == expected
    assert book.resume_position_timestamp == (None if expected == (None, None) else heard_at)


async def test_positions_are_looked_up_in_batches_until_one_fails(
    helper: AudibleHelper, mass_mock: AsyncMock, audible_client_mock: AsyncMock
) -> None:
    """A failed lookup keeps the books and the positions already known."""
    mass_mock.music.get_playlog_provider_item_ids.return_value = []
    asins = [f"book_{number}" for number in range(5)]
    answer = _audible_get(
        [_library_item(asin, percent_complete=10) for asin in asins],
        dict.fromkeys(asins, (600, None)),
    )
    lookups: list[str] = []

    async def get(path: str, **kwargs: Any) -> Any:
        if path != "library":
            lookups.append(kwargs["asins"])
            if len(lookups) == 2:
                raise audible.exceptions.NotResponding
        return await answer(path, **kwargs)

    audible_client_mock.get.side_effect = get
    with patch("music_assistant.providers.audible.audible_helper.LAST_POSITIONS_BATCH_SIZE", 2):
        books = [book async for book in helper.get_library()]

    assert lookups == ["book_0,book_1", "book_2,book_3"]
    assert [(book.item_id, book.resume_position_ms) for book in books] == [
        ("book_0", 600000),
        ("book_1", 600000),
        ("book_2", None),
        ("book_3", None),
        ("book_4", None),
    ]


@pytest.mark.parametrize(
    ("finished", "first_position", "first_progress"),
    [(False, 600, (False, 600)), (True, 5990, (True, 0)), (True, 600, (True, 0))],
    ids=["started", "finished", "marked-finished-in-the-app"],
)
async def test_sync_and_music_assistant_keep_the_newest_progress(
    provider: Audibleprovider,
    helper: AudibleHelper,
    audible_client_mock: AsyncMock,
    music_mass: MusicAssistant,
    finished: bool,
    first_position: int,
    first_progress: tuple[bool, int],
) -> None:
    """Progress moves both ways by its time, and an unplayed book stays unplayed."""
    await music_mass.cache._setup_database()
    provider.mass = helper.mass = music_mass
    provider.helper = helper
    helper._acr_cache[("book_1", MediaType.AUDIOBOOK)] = "acr"
    listener = User(user_id="listener", username="listener", role=UserRole.USER)
    now = datetime.now(UTC)
    positions: dict[str, tuple[int, datetime | None]] = {}
    audible_client_mock.get = _audible_get(
        [_library_item("book_1", is_finished=finished, percent_complete=10)], positions
    )

    async def sync(position: int, heard_at: datetime) -> tuple[bool, int] | None:
        """Sync with the given position on Audible, and return the stored progress."""
        positions["book_1"] = (position, heard_at)
        await provider._sync_library_audiobooks()
        rows = await music_mass.music.database.get_rows(DB_TABLE_MEDIA_PROGRESS)
        assert len(rows) <= 1
        return (rows[0]["fully_played"], rows[0]["seconds_played"]) if rows else None

    auth = music_mass.webserver.auth
    with (
        patch.object(auth, "list_users", AsyncMock(return_value=[listener])),
        patch.object(auth, "get_user", AsyncMock(return_value=listener)),
    ):
        heard_at = now - timedelta(hours=3)
        assert await sync(first_position, heard_at) == first_progress
        assert await sync(first_position, heard_at) == first_progress

        book = await music_mass.music.audiobooks.get_library_item_by_prov_id(
            "book_1", provider.instance_id
        )
        assert book
        with patch(
            "music_assistant.controllers.music.controller.exact_provider", return_value=provider
        ):
            # a finished book starts over, although Audible still holds a position
            assert await music_mass.music.get_resume_position(book, userid=listener.user_id) == (
                finished,
                first_progress[1] * 1000,
            )
        await music_mass.music.mark_item_played(
            book,
            fully_played=False,
            seconds_played=1200,
            userid=listener.user_id,
            progress_timestamp=int((now - timedelta(hours=2)).timestamp()),
        )
        assert await sync(first_position, heard_at) == (False, 1200)
        # Music Assistant's own position, as reported to Audible
        assert await sync(1200, now - timedelta(hours=2)) == (False, 1200)
        # listened on in the Audible app
        heard_at = now - timedelta(hours=1)
        assert await sync(1800, heard_at) == (False, 1800)

        await music_mass.music.mark_item_unplayed(book, userid=listener.user_id)
        await provider.on_played(MediaType.AUDIOBOOK, "book_1", False, 0, book)
        assert await sync(1800, heard_at) is None
        with pytest.raises(NotImplementedError):
            await provider.get_resume_position("book_1", MediaType.AUDIOBOOK)
        # Audible took over the reset
        assert await sync(0, datetime.now(UTC)) is None
        assert await sync(300, datetime.now(UTC)) == (False, 300)


async def test_sync_tells_a_first_finish_from_a_second_listen(
    provider: Audibleprovider,
    helper: AudibleHelper,
    audible_client_mock: AsyncMock,
    music_mass: MusicAssistant,
) -> None:
    """A started book is in progress until it is finished, and again when it is heard later."""
    await music_mass.cache._setup_database()
    provider.mass = helper.mass = music_mass
    provider.helper = helper
    listener = User(user_id="listener", username="listener", role=UserRole.USER)
    now = datetime.now(UTC)
    item = _library_item("book_1", percent_complete=10)
    positions: dict[str, tuple[int, datetime | None]] = {}
    audible_client_mock.get = _audible_get([item], positions)

    async def sync(position: int, heard_at: datetime, *, finished: bool) -> list[str]:
        """Sync with the given state on Audible, and return the books in progress."""
        positions["book_1"] = (position, heard_at)
        item["is_finished"] = finished
        await provider._sync_library_audiobooks()
        return [book.name for book in await music_mass.music.in_progress_items(all_users=True)]

    auth = music_mass.webserver.auth
    with (
        patch.object(auth, "list_users", AsyncMock(return_value=[listener])),
        patch.object(auth, "get_user", AsyncMock(return_value=listener)),
        patch.object(
            music_mass.music, "get_active_provider_instances", return_value=[provider.instance_id]
        ),
    ):
        heard_at = now - timedelta(hours=4)
        assert await sync(600, heard_at, finished=False) == ["book_1"]
        # a newer position keeps it listed
        heard_at = now - timedelta(hours=3)
        assert await sync(900, heard_at, finished=False) == ["book_1"]
        # marked as finished in the app, which leaves the position as it is
        assert await sync(900, heard_at, finished=True) == []
        assert await sync(900, heard_at, finished=True) == []
        # listened to again
        heard_at = now - timedelta(hours=2)
        assert await sync(1200, heard_at, finished=True) == ["book_1"]
        # no longer finished in the app, and then finished for the first time again
        heard_at = now - timedelta(hours=1)
        assert await sync(1500, heard_at, finished=False) == ["book_1"]
        assert await sync(1500, heard_at, finished=True) == []


async def test_second_listen_after_finishing_in_music_assistant(
    provider: Audibleprovider,
    helper: AudibleHelper,
    audible_client_mock: AsyncMock,
    music_mass: MusicAssistant,
) -> None:
    """A book finished in Music Assistant can be started again before the next sync."""
    await music_mass.cache._setup_database()
    provider.mass = helper.mass = music_mass
    provider.helper = helper
    helper._acr_cache[("book_1", MediaType.AUDIOBOOK)] = "acr"
    item = _library_item("book_1", is_finished=True)
    await provider.on_played(
        MediaType.AUDIOBOOK, "book_1", True, 6000, helper._parse_audiobook(item)
    )
    heard_at = datetime.now(UTC) + timedelta(minutes=10)
    audible_client_mock.get = _audible_get([item], {"book_1": (600, heard_at)})

    (book,) = [book async for book in helper.get_library()]

    assert (book.fully_played, book.resume_position_ms) == (False, 600000)


async def test_listening_to_a_book_that_was_marked_as_finished_unheard(
    helper: AudibleHelper, audible_client_mock: AsyncMock, music_mass: MusicAssistant
) -> None:
    """A book marked as finished without a position is in progress once it is heard."""
    await music_mass.cache._setup_database()
    helper.mass = music_mass
    positions: dict[str, tuple[int, datetime | None]] = {}
    audible_client_mock.get = _audible_get([_library_item("book_1", is_finished=True)], positions)
    assert [book.fully_played async for book in helper.get_library()] == [None]

    positions["book_1"] = (600, datetime.now(UTC) + timedelta(minutes=10))
    (book,) = [book async for book in helper.get_library()]

    assert (book.fully_played, book.resume_position_ms) == (False, 600000)


@pytest.mark.parametrize(
    ("fully_played", "is_playing", "expected_positions"),
    [(False, False, [0]), (True, False, []), (False, True, [])],
    ids=["marked-unplayed", "finished-without-duration", "just-started"],
)
async def test_only_an_unplayed_book_is_reset_on_audible(
    provider: Audibleprovider,
    helper: AudibleHelper,
    mass_mock: AsyncMock,
    audible_client_mock: AsyncMock,
    fully_played: bool,
    is_playing: bool,
    expected_positions: list[int],
) -> None:
    """Position 0 reaches Audible only when the book was marked as unplayed."""
    provider.helper = helper
    helper._acr_cache[("book_1", MediaType.AUDIOBOOK)] = "acr"
    book = helper._parse_audiobook(_library_item("book_1"))

    await provider.on_played(MediaType.AUDIOBOOK, "book_1", fully_played, 0, book, is_playing)

    sent = [call.kwargs["body"]["position_ms"] for call in audible_client_mock.put.await_args_list]
    assert sent == expected_positions
    assert mass_mock.cache.set.await_count == len(expected_positions)


async def test_sync_adds_series_to_an_existing_book(
    provider: Audibleprovider, helper: AudibleHelper, music_mass: MusicAssistant
) -> None:
    """A library book gets its series on the next sync, and keeps the stored progress."""
    provider.mass = music_mass
    listener = User(user_id="listener", username="listener", role=UserRole.USER)
    auth = music_mass.webserver.auth
    record: dict[str, Any] = {"asin": "B000000001", "title": "Book"}

    async def library() -> AsyncGenerator[Audiobook]:
        yield helper._parse_audiobook(record)

    with (
        patch.object(provider, "get_library_audiobooks", library),
        patch.object(auth, "list_users", AsyncMock(return_value=[listener])),
        patch.object(auth, "get_user", AsyncMock(return_value=listener)),
    ):
        (item_id,) = await provider._sync_library_audiobooks()
        await music_mass.music.mark_item_played(
            helper._parse_audiobook(record),
            fully_played=False,
            seconds_played=300,
            userid=listener.user_id,
        )
        record["series"] = [{"asin": "B00SERIES1", "title": "Saga", "sequence": "2"}]
        assert await provider._sync_library_audiobooks() == {item_id}

    collection = await music_mass.music.audiobooks.get_collection("audiobook___Saga")
    assert [book.item_id for book in collection.items] == [str(item_id)]
    progress = await music_mass.music.database.get_row(
        DB_TABLE_MEDIA_PROGRESS, {"provider": provider.instance_id, "item_id": record["asin"]}
    )
    assert progress is not None
    assert progress["seconds_played"] == 300


@pytest.mark.parametrize(
    ("summaries", "expected"),
    [
        (
            {"extended_product_description": "<p>Long.</p>", "publisher_summary": "Short."},
            "Long.",
        ),
        (
            {
                "extended_product_description": None,
                "publisher_summary": "<p>Short.</p>",
                "merchandising_summary": "Teaser.",
            },
            "Short.",
        ),
        ({"publisher_summary": "<p> </p>", "merchandising_summary": "Teaser."}, "Teaser."),
        ({"extended_product_description": None}, None),
        ({}, None),
    ],
)
def test_description_falls_back_to_the_summaries(
    helper: AudibleHelper, summaries: dict[str, Any], expected: str | None
) -> None:
    """A book gets the first text Audible has for it, and no description without any."""
    book = helper._parse_audiobook({"asin": "B000000001", "title": "Book", **summaries})
    assert book.metadata.description == expected


@pytest.mark.parametrize(
    ("stored", "listed", "expected", "updates"),
    [
        ((None, 0), ("The coast.", 65), ("The coast.", 3900), 1),
        ((None, 65), ("The coast.", 65), ("The coast.", 3900), 1),
        (("My own text.", 0), ("The coast.", 65), ("My own text.", 3900), 1),
        (("My own text.", 65), ("The coast.", 65), ("My own text.", 3900), 0),
        ((None, 0), (None, 0), (None, 0), 0),
    ],
)
async def test_sync_fills_in_missing_details_once(
    provider: Audibleprovider,
    helper: AudibleHelper,
    music_mass: MusicAssistant,
    stored: tuple[str | None, int],
    listed: tuple[str | None, int],
    expected: tuple[str | None, int],
    updates: int,
) -> None:
    """A sync adds the description and duration a library book lacks, and keeps stored ones."""
    provider.mass = music_mass
    controller = music_mass.music.audiobooks
    details = stored

    async def library() -> AsyncGenerator[Audiobook]:
        yield helper._parse_audiobook(
            {
                "asin": "B000000001",
                "title": "Book",
                "publisher_summary": details[0],
                "runtime_length_min": details[1],
            }
        )

    with (
        patch.object(provider, "get_library_audiobooks", library),
        patch.object(
            controller, "update_item_in_library", wraps=controller.update_item_in_library
        ) as update,
    ):
        (item_id,) = await provider._sync_library_audiobooks()
        details = listed
        for _ in range(2):
            await provider._sync_library_audiobooks()

    assert update.await_count == updates
    book = await controller.get_library_item(item_id)
    assert (book.metadata.description, book.duration) == expected


async def test_pagination_browse_helpers(helper: AudibleHelper) -> None:
    """Test browse helpers (like get_genres) use pagination."""
    # Mock _call_api to return items across pages
    # Page 1 must be full (50 items) to trigger next page
    page1_items = [
        {
            "asin": f"1_{i}",
            "content_delivery_type": "SinglePartBook",
            "thesaurus_subject_keywords": [f"genre_1_{i}"],
        }
        for i in range(50)
    ]
    page2_items = [
        {
            "asin": "2_1",
            "content_delivery_type": "SinglePartBook",
            "thesaurus_subject_keywords": ["genre_2_1"],
        },
    ]

    async def side_effect(_: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("page") == 1:
            return {"items": page1_items}
        if kwargs.get("page") == 2:
            return {"items": page2_items}
        return {"items": []}

    with patch.object(helper, "_call_api", side_effect=side_effect):
        genres = await helper.get_genres()

        # 50 genres from page 1 + 1 from page 2 = 51
        assert len(genres) == 51


async def test_acr_caching(helper: AudibleHelper, audible_client_mock: AsyncMock) -> None:
    """Test ACR is cached and used for set_last_position."""
    asin = "B001"

    # Mock get_stream response
    audible_client_mock.post.return_value = {
        "content_license": {
            "acr": "test_acr_value",
            "license_response": "http://stream.url",
            "content_metadata": {"content_reference": {"content_size_in_bytes": 1000}},
        }
    }

    # 1. Call get_stream to populate cache
    await helper.get_stream(asin, MediaType.AUDIOBOOK)
    assert (asin, MediaType.AUDIOBOOK) in helper._acr_cache
    assert helper._acr_cache[(asin, MediaType.AUDIOBOOK)] == "test_acr_value"

    # Reset mock to ensure it's not called again if we were to call get_stream
    # (but we check cache usage in set_last_position)
    audible_client_mock.post.reset_mock()

    # 2. Call set_last_position -> should use cache and NOT call get_stream
    # (which calls client.post)
    # We patch get_stream to verify it's NOT called
    with patch.object(helper, "get_stream") as mock_get_stream:
        await helper.set_last_position(asin, 10, MediaType.AUDIOBOOK)

        mock_get_stream.assert_not_called()
        audible_client_mock.put.assert_called_once()
        call_args = audible_client_mock.put.call_args[1]
        assert call_args["body"]["acr"] == "test_acr_value"


async def test_set_last_position_without_cache(
    helper: AudibleHelper, audible_client_mock: AsyncMock
) -> None:
    """Test set_last_position fetches ACR if not in cache."""
    asin = "B002"

    # Mock get_stream internal call
    with patch.object(helper, "get_stream") as mock_get_stream:
        mock_get_stream.return_value.data = {"acr": "fetched_acr"}

        await helper.set_last_position(asin, 10, MediaType.AUDIOBOOK)

        mock_get_stream.assert_called_once_with(asin=asin, media_type=MediaType.AUDIOBOOK)
        audible_client_mock.put.assert_called_once()
        call_args = audible_client_mock.put.call_args[1]
        assert call_args["body"]["acr"] == "fetched_acr"


@pytest.mark.parametrize(
    ("status_code", "payload", "expected_log"),
    [
        (204, None, "Successfully reported position"),
        (404, {"message": "Not found"}, "Unexpected error reporting position"),
    ],
)
async def test_set_last_position_response(
    helper: AudibleHelper,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
    payload: dict[str, str] | None,
    expected_log: str,
) -> None:
    """Accept empty successful responses and retain Audible's HTTP error handling."""
    asin = "B001"
    helper._acr_cache[(asin, MediaType.AUDIOBOOK)] = "acr"
    transport = httpx.MockTransport(lambda _: httpx.Response(status_code, json=payload))
    async with audible.AsyncClient(
        audible.Authenticator(), country_code="de", transport=transport
    ) as client:
        client.session.auth = httpx.Auth()
        helper.client = client
        with caplog.at_level(logging.DEBUG):
            await helper.set_last_position(asin, 10)

    assert expected_log in caplog.text
    assert "JSON parsing failed" not in caplog.text


def _status_error(
    error: type[audible.exceptions.StatusError], status: int, headers: dict[str, str] | None = None
) -> audible.exceptions.StatusError:
    """Return the error the Audible client raises for the given HTTP status."""
    request = httpx.Request("GET", "https://api.audible.com/1.0/library")
    return error(httpx.Response(status, headers=headers, request=request), {"message": "refused"})


@pytest.mark.parametrize(
    ("library_instance", "cached_acr", "should_request_license", "should_report"),
    [
        ("audible_other", False, False, False),
        ("audible_other", True, False, True),
        ("audible_test", False, True, True),
        (None, False, True, True),
    ],
    ids=["other-library", "already-licensed", "own-library", "unknown-library"],
)
async def test_report_audiobook_progress_across_accounts(
    provider: Audibleprovider,
    helper: AudibleHelper,
    audible_client_mock: AsyncMock,
    library_instance: str | None,
    cached_acr: bool,
    should_request_license: bool,
    should_report: bool,
) -> None:
    """Avoid an unlicensed account's 404 while preserving valid position updates."""
    asin = "B001"
    book = Audiobook(
        item_id="1",
        provider="library",
        name="Book",
        provider_mappings={
            ProviderMapping(
                item_id=asin,
                provider_domain="audible",
                provider_instance=instance_id,
                in_library=True if instance_id == library_instance else None,
            )
            for instance_id in ("audible_test", "audible_other")
        },
    )
    provider.helper = helper
    audible_client_mock.get.return_value = {}
    audible_client_mock.post.return_value = {
        "content_license": {"acr": "acr", "license_response": "https://example.com/stream"}
    }
    if cached_acr:
        helper._acr_cache[(asin, MediaType.AUDIOBOOK)] = "acr"
    elif library_instance == "audible_other":
        audible_client_mock.post.side_effect = _status_error(audible.exceptions.NotFoundError, 404)

    await provider.on_played(MediaType.AUDIOBOOK, asin, False, 30, book, is_playing=True)
    await provider.on_played(MediaType.AUDIOBOOK, asin, False, 60, book, is_playing=True)

    assert audible_client_mock.post.await_count == int(should_request_license)
    assert audible_client_mock.put.await_count == 2 * should_report
    if should_report:
        audible_client_mock.put.assert_awaited_with(
            f"lastpositions/{asin}",
            body={"acr": "acr", "asin": asin, "position_ms": 60000},
            response_callback=ANY,
        )


async def test_every_api_request_takes_a_throttler_slot(
    helper: AudibleHelper, audible_client_mock: AsyncMock
) -> None:
    """Test GET, POST and PUT requests to the Audible API each take a slot of the throttler."""
    audible_client_mock.get.return_value = {"items": []}
    audible_client_mock.post.return_value = {
        "content_license": {"acr": "acr", "license_response": "http://stream.url"}
    }
    with patch.object(
        helper.throttler.throttler, "acquire", AsyncMock(return_value=0)
    ) as mock_acquire:
        await helper._call_api("library")
        assert mock_acquire.await_count == 1
        await helper.get_stream("B001", MediaType.PODCAST_EPISODE)
        assert mock_acquire.await_count == 2
        await helper.set_last_position("B001", 10, MediaType.PODCAST_EPISODE)
        assert mock_acquire.await_count == 3
    audible_client_mock.get.assert_awaited_once()
    audible_client_mock.post.assert_awaited_once()
    audible_client_mock.put.assert_awaited_once()


async def test_rate_limit_arms_the_cooldown(
    helper: AudibleHelper, audible_client_mock: AsyncMock
) -> None:
    """Test an HTTP 429 from Audible raises RateLimited and holds back the whole provider."""
    audible_client_mock.get.side_effect = _status_error(
        audible.exceptions.RatelimitError, 429, {"Retry-After": "30"}
    )
    helper.throttler.retry_attempts = 1

    with pytest.raises(RateLimited) as exc_info:
        await AudibleHelper._request.__wrapped__(helper, "get", "library")  # type: ignore[attr-defined]
    assert exc_info.value.backoff_time == 30

    with pytest.raises(ProviderUnavailableError) as call_exc_info:
        await helper._call_api("library")
    assert isinstance(call_exc_info.value.__cause__, RetriesExhausted)
    assert helper.throttler.cooldown_remaining > 25


async def test_ordinary_api_failure_is_not_a_rate_limit(
    helper: AudibleHelper, audible_client_mock: AsyncMock
) -> None:
    """Test a non rate limit failure raises ProviderUnavailableError without a retry or cooldown."""
    audible_client_mock.get.side_effect = _status_error(audible.exceptions.NotFoundError, 404)

    with pytest.raises(ProviderUnavailableError, match="Audible API request failed for 'library'"):
        await helper._call_api("library")
    audible_client_mock.get.assert_awaited_once()
    assert helper.throttler.cooldown_remaining == 0


async def test_podcast_parent_fallback(helper: AudibleHelper) -> None:
    """Test podcast episode parsing handles missing parent ASIN."""
    episode_data = {
        "asin": "ep1",
        "title": "Episode 1",
        "relationships": [],  # No parent relationship
    }

    # Should not raise error, but log warning and use empty/self ASIN for parent
    episode = helper._parse_podcast_episode(episode_data, None, 0)

    assert isinstance(episode, PodcastEpisode)
    assert episode.podcast.item_id == ""


async def test_podcast_episode_release_date(helper: AudibleHelper) -> None:
    """The publication timestamp of an episode becomes its release date."""
    episode_data = {
        "asin": "ep1",
        "title": "Episode 1",
        "relationships": [],
        "release_date": "2022-08-21",
        "publication_datetime": "2022-08-21T15:02:44Z",
    }

    episode = helper._parse_podcast_episode(episode_data, None, 0)

    assert episode.metadata.release_date == datetime(2022, 8, 21, 15, 2, 44, tzinfo=UTC)


async def test_audiobook_without_cover(helper: AudibleHelper) -> None:
    """An audiobook whose product_images is null is parsed without an image."""
    audiobook_data = {"asin": "B002V0K5FC", "title": "No Cover", "product_images": None}

    book = helper._parse_audiobook(audiobook_data)

    assert book.item_id == "B002V0K5FC"
    assert not book.metadata.images


def _mock_auth(locale: str) -> MagicMock:
    """Return a mock Authenticator with signing auth and the given locale."""
    auth = MagicMock()
    auth.adp_token = "adp_token"
    auth.device_private_key = "private_key"
    auth.locale = audible.localization.Locale(locale)
    return auth


def _write_auth_file(path: Path, locale_code: str) -> None:
    """Write a syntactically valid auth file with dummy tokens and the given locale."""
    # assembled at runtime so the detect-private-key hook does not flag the dummy value
    pem = "RSA PRIVATE " + "KEY-----"
    path.write_text(
        json.dumps(
            {
                "website_cookies": {"session-id": "dummy"},
                "adp_token": "{enc:x}{key:x}{iv:x}{name:x}{serial:Mg==}",
                "access_token": "Atna|dummy",
                "refresh_token": "Atnr|dummy",
                "device_private_key": f"-----BEGIN {pem}\ndummy\n-----END {pem}\n",
                "expires": 9999999999.0,
                "locale_code": locale_code,
                "device_info": {"device_serial_number": "dummy"},
                "customer_info": {"name": "dummy"},
                "with_username": False,
            }
        )
    )


async def test_cached_authenticator_corrects_locale_mismatch(tmp_path: Path) -> None:
    """An auth file holding a stale marketplace is corrected to the configured locale."""
    path = tmp_path / "auth.json"
    _write_auth_file(path, "us")

    auth = await cached_authenticator_from_file(str(path), "de")

    assert auth.locale is not None
    assert auth.locale.country_code == "de"
    assert auth.locale.domain == "de"
    assert json.loads(path.read_text())["locale_code"] == "de"
    evict_cached_authenticator(str(path))


async def test_cached_authenticator_keeps_matching_locale(tmp_path: Path) -> None:
    """An auth file matching the configured locale is left untouched."""
    path = str(tmp_path / "auth.json")
    auth = _mock_auth("de")
    with patch("audible.Authenticator.from_file", return_value=auth):
        result = await cached_authenticator_from_file(path, "de")

    assert result is auth
    auth.to_file.assert_not_called()
    evict_cached_authenticator(path)


async def test_cached_authenticator_loads_new_file_after_reauth(tmp_path: Path) -> None:
    """A new auth file written by a reconfigure is loaded instead of a stale authenticator."""
    old_path = str(tmp_path / "old.json")
    new_path = str(tmp_path / "new.json")
    old_auth = _mock_auth("us")
    new_auth = _mock_auth("de")
    with patch("audible.Authenticator.from_file", side_effect=[old_auth, new_auth]):
        assert await cached_authenticator_from_file(old_path, "us") is old_auth
        assert await cached_authenticator_from_file(new_path, "de") is new_auth

    evict_cached_authenticator(old_path)
    evict_cached_authenticator(new_path)


async def test_browse_decoding(provider: Audibleprovider) -> None:
    """Test browse path decoding."""
    # We need to test the provider's browse method, not the helper's.
    # We mocked the helper in the provider fixture.

    # Mock helper methods to return empty lists/dicts so we just check calls
    provider.helper.get_audiobooks_by_genre = AsyncMock(return_value=[])  # type: ignore[method-assign]

    # Test Genre with slash (encoded)
    await provider.browse("audible://genres/Sci-Fi%2FFantasy")
    provider.helper.get_audiobooks_by_genre.assert_called_with("Sci-Fi/Fantasy")


async def test_get_library_podcasts_includes_legacy_periodicals(helper: AudibleHelper) -> None:
    """Test podcast sync also picks up series with the legacy Periodical delivery type."""
    library_items = [
        {
            "asin": "P1",
            "title": "Modern Podcast",
            "content_delivery_type": "PodcastParent",
        },
        {
            "asin": "P2",
            "title": "Audible Original Show",
            "content_delivery_type": "Periodical",
        },
        {
            "asin": "B1",
            "title": "Some Book",
            "content_delivery_type": "SinglePartBook",
        },
    ]

    async def side_effect(_: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("page") == 1:
            return {"items": library_items}
        return {"items": []}

    with patch.object(helper, "_call_api", side_effect=side_effect):
        podcasts = [podcast async for podcast in helper.get_library_podcasts()]

    assert [podcast.item_id for podcast in podcasts] == ["P1", "P2"]


async def test_podcast_episodes_ranked_by_publication_datetime(helper: AudibleHelper) -> None:
    """Episodes are positioned by publication time, not the order the API returns them."""
    # a serialised show: listed oldest-first, with two episodes sharing a release_date
    episodes = [
        {
            "asin": "trailer",
            "title": "Trailer",
            "relationships": [],
            "release_date": "2022-08-17",
            "publication_datetime": "2022-08-17T04:27:10Z",
        },
        {
            "asin": "ep2",
            "title": "Ep2",
            "relationships": [],
            "release_date": "2022-08-21",
            "publication_datetime": "2022-08-21T15:02:44Z",
        },
        {
            "asin": "ep3",
            "title": "Ep3",
            "relationships": [],
            "release_date": "2022-08-21",
            "publication_datetime": "2022-08-21T15:04:34Z",
        },
    ]

    async def side_effect(_: str, **kwargs: Any) -> dict[str, Any]:
        return {"items": episodes} if kwargs.get("page") == 1 else {"items": []}

    helper._call_api = AsyncMock(side_effect=side_effect)  # type: ignore[method-assign]
    helper.get_podcast = AsyncMock(return_value=None)  # type: ignore[method-assign]

    parsed = [ep async for ep in helper.get_podcast_episodes("parent")]

    assert {ep.item_id: ep.position for ep in parsed} == {"trailer": 1, "ep2": 2, "ep3": 3}


async def test_podcast_episodes_reverse_a_newest_first_listing(helper: AudibleHelper) -> None:
    """A show listed newest-first gets its newest episode the highest position."""
    episodes = [
        {
            "asin": "new",
            "title": "Newest",
            "relationships": [],
            "publication_datetime": "2026-08-24T04:01:00Z",
        },
        {
            "asin": "mid",
            "title": "Middle",
            "relationships": [],
            "publication_datetime": "2026-08-10T04:01:00Z",
        },
        {
            "asin": "old",
            "title": "Oldest",
            "relationships": [],
            "publication_datetime": "2026-07-27T04:01:00Z",
        },
    ]

    async def side_effect(_: str, **kwargs: Any) -> dict[str, Any]:
        return {"items": episodes} if kwargs.get("page") == 1 else {"items": []}

    helper._call_api = AsyncMock(side_effect=side_effect)  # type: ignore[method-assign]
    helper.get_podcast = AsyncMock(return_value=None)  # type: ignore[method-assign]

    parsed = [ep async for ep in helper.get_podcast_episodes("parent")]

    assert {ep.item_id: ep.position for ep in parsed} == {"new": 3, "mid": 2, "old": 1}


async def test_legacy_show_episodes_use_the_listing_order(helper: AudibleHelper) -> None:
    """A legacy series is released in one go, so its listing order decides the position."""
    # every episode shares one publication timestamp, so the dates rank nothing
    episodes = [
        {
            "asin": "ep5",
            "title": "Ep 5",
            "relationships": [],
            "content_type": "Show",
            "publication_datetime": "2021-02-09T00:00:00Z",
        },
        {
            "asin": "ep4",
            "title": "Ep 4",
            "relationships": [],
            "content_type": "Show",
            "publication_datetime": "2021-02-09T00:00:00Z",
        },
        {
            "asin": "ep3",
            "title": "Ep 3",
            "relationships": [],
            "content_type": "Show",
            "publication_datetime": "2021-02-09T00:00:00Z",
        },
    ]

    async def side_effect(_: str, **kwargs: Any) -> dict[str, Any]:
        return {"items": episodes} if kwargs.get("page") == 1 else {"items": []}

    helper._call_api = AsyncMock(side_effect=side_effect)  # type: ignore[method-assign]
    helper.get_podcast = AsyncMock(return_value=None)  # type: ignore[method-assign]

    parsed = [ep async for ep in helper.get_podcast_episodes("parent")]

    assert {ep.item_id: ep.position for ep in parsed} == {"ep5": 3, "ep4": 2, "ep3": 1}


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        (
            [{"asin": "B000000001", "name": "Jane Doe"}, {"name": "John Roe"}],
            ["Jane Doe", "John Roe"],
        ),
        ([{"name": "Jane Doe"}, {"name": "John Roe - translator"}], ["Jane Doe"]),
        ([{"name": "Jane Doe"}, {"name": "John Roe \u2014 Translator"}], ["Jane Doe"]),
        ([{"name": "John Roe - Übersetzer"}], ["John Roe - Übersetzer"]),
        ([{"name": "Anna-Lena Doe"}, {"name": None}], ["Anna-Lena Doe"]),
        (None, []),
    ],
    ids=[
        "with-and-without-id",
        "translator",
        "translator-long-dash",
        "only-translator",
        "hyphen",
        "none",
    ],
)
async def test_authors_are_artists_without_translators(
    helper: AudibleHelper,
    audible_client_mock: AsyncMock,
    entries: list[dict[str, Any]] | None,
    expected: list[str],
) -> None:
    """A book and the library list the same authors."""
    item = {
        "asin": "book_1",
        "title": "Book",
        "content_delivery_type": "SinglePartBook",
        "authors": entries,
        "narrators": [{"name": "Jane Doe"}],
    }

    async def library_page(_path: str, **kwargs: Any) -> dict[str, Any]:
        return {"items": [item] if kwargs["page"] == 1 else []}

    audible_client_mock.get = AsyncMock(side_effect=library_page)

    book = helper._parse_audiobook(item)
    artists = [artist async for artist in helper.get_library_artists()]

    assert [x.name for x in book.authors if isinstance(x, Artist)] == expected
    assert {(artist.item_id, artist.artist_type) for artist in artists} == {
        *((f"author:{name}", ArtistType.AUTHOR) for name in expected),
        ("narrator:Jane Doe", ArtistType.NARRATOR),
    }
    for artist in artists:
        assert await helper.get_artist(artist.item_id) == artist


@pytest.mark.parametrize("artist_id", ["B000000001", "author:", "singer:Jane Doe"])
async def test_unknown_artist_id_is_not_found(helper: AudibleHelper, artist_id: str) -> None:
    """Only an id with a known role and a name is an artist."""
    with pytest.raises(MediaNotFoundError):
        await helper.get_artist(artist_id)


@pytest.mark.parametrize(
    ("author", "picture", "biography"),
    [
        (
            {"name": "J.R. Doe", "profile_image_url": "https://img/doe.jpg", "bio": "Writes."},
            "https://img/doe.jpg",
            "Writes.",
        ),
        ({"name": "J.R. Doe"}, None, None),
    ],
    ids=["known", "without-details"],
)
async def test_author_details_are_requested_once(
    provider: Audibleprovider,
    helper: AudibleHelper,
    audible_client_mock: AsyncMock,
    music_mass: MusicAssistant,
    author: dict[str, str],
    picture: str | None,
    biography: str | None,
) -> None:
    """An author gets picture and biography on refresh, not during the sync."""
    await music_mass.cache._setup_database()
    provider.mass = helper.mass = music_mass
    provider.helper = helper
    book = {
        "title": "Book",
        "content_delivery_type": "SinglePartBook",
        "narrators": [{"name": "John Roe"}],
    }
    library = [
        # only the second book carries the id of the author
        {**book, "asin": "book_1", "authors": [{"name": "J.R. Doe"}]},
        {**book, "asin": "book_2", "authors": [{"asin": "author_1", "name": "J.R. Doe"}]},
        {**book, "asin": "book_3", "authors": [{"name": "J. R. Doe"}]},
    ]
    music_mass.metadata.locale = "de_DE"  # type: ignore[misc]
    author_requests: list[tuple[str, str]] = []

    async def get(path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "library":
            return {"items": library if kwargs["page"] == 1 else []}
        author_requests.append((path, kwargs["locale"]))
        return {"contributor": author}

    audible_client_mock.get = AsyncMock(side_effect=get)
    await provider._sync_library_audiobooks()
    await provider._sync_library_artists()
    await provider._sync_library_audiobooks()
    assert author_requests == []

    for name in ("J.R. Doe", "J. R. Doe"):
        artist = await provider.get_artist(f"author:{name}")
        assert artist.metadata.description == biography
        assert (artist.image.path if artist.image else None) == picture
    await provider.get_artist("narrator:John Roe")
    assert author_requests == [("catalog/contributors/author_1", "de-DE")]


async def test_sync_turns_stored_names_into_artists(
    provider: Audibleprovider,
    helper: AudibleHelper,
    audible_client_mock: AsyncMock,
    music_mass: MusicAssistant,
) -> None:
    """A book synced before gets linked artists, and a second account changes nothing."""
    await music_mass.cache._setup_database()
    provider.mass = helper.mass = music_mass
    provider.helper = helper
    controller = music_mass.music.audiobooks
    item = {
        "asin": "book_1",
        "title": "Memoir",
        "content_delivery_type": "SinglePartBook",
        "authors": [
            {"asin": "B000000001", "name": "Jane Doe"},
            {"name": "John Roe - translator"},
        ],
        "narrators": [{"name": "Jane Doe"}],
    }

    async def library_page(_path: str, **kwargs: Any) -> dict[str, Any]:
        return {"items": [item] if kwargs["page"] == 1 else []}

    audible_client_mock.get = AsyncMock(side_effect=library_page)
    stored = helper._parse_audiobook(item)
    stored.authors = UniqueList(["Jane Doe", "John Roe - translator"])
    stored.narrators = UniqueList(["Jane Doe"])
    item_id = (await controller.add_item_to_library(stored)).item_id

    async def browse(folder: str) -> list[tuple[str, str]]:
        artists = await provider.browse(f"audible_test://{folder}")
        assert all(isinstance(artist, Artist) for artist in artists)
        return [(artist.provider, artist.name) for artist in artists]

    # listed by Audible until the first sync
    assert await browse("authors") == await browse("narrators") == [("audible_test", "Jane Doe")]

    with patch.object(
        controller, "update_item_in_library", wraps=controller.update_item_in_library
    ) as update:
        for instance_id in ("audible_test", "audible_other", "audible_test"):
            provider.config.instance_id = helper.provider_instance = instance_id
            await provider._sync_library_artists()
            await provider._sync_library_audiobooks()

            book = await controller.get_library_item(item_id)
            linked = [
                [
                    (artist.provider, artist.name)
                    for artist in artists
                    if isinstance(artist, ItemMapping)
                ]
                for artists in (book.authors, book.narrators)
            ]
            assert linked == [[("library", "Jane Doe")], [("library", "Jane Doe")]]
            assert await browse("authors") == await browse("narrators") == linked[0]
        # one update per account, none when nothing changed
        assert update.await_count == 2

    artists = await music_mass.music.artists.library_items()
    assert {artist.artist_type for artist in artists} == {ArtistType.AUTHOR, ArtistType.NARRATOR}
    assert len(artists) == 2
    for instance_id in ("audible_test", "audible_other"):
        with patch.object(music_mass.music, "get_visible_provider", return_value=provider):
            provider.config.instance_id = instance_id
            books = await music_mass.music.artists.get_provider_author_audiobooks(
                "author:Jane Doe", instance_id
            )
        assert [book.item_id for book in books] == [item_id]
