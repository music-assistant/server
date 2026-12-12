"""Test Audible Provider."""

import asyncio
import json
from copy import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import audible
import httpx
import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.errors import ProviderUnavailableError, RateLimited, RetriesExhausted
from music_assistant_models.media_items import Audiobook, PodcastEpisode, ProviderMapping
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import DB_TABLE_MEDIA_PROGRESS
from music_assistant.mass import MusicAssistant
from music_assistant.providers.audible import Audibleprovider
from music_assistant.providers.audible.audible_helper import (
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
    mass.cache.set = AsyncMock()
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
    return AudibleHelper(
        mass=mass_mock,
        client=audible_client_mock,
        provider_domain="audible",
        provider_instance="audible_test",
        provider=MagicMock(),
    )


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


async def test_batch_progress_uses_shared_parser_and_stops_on_failure(
    helper: AudibleHelper,
) -> None:
    """Keep good responses, ignore foreign ASINs, and defer batches after rate limiting."""
    timestamp = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    mixed_sample = {
        "asin_last_position_heard_annots": [
            {
                "asin": "B000",
                "last_position_heard": {"position_ms": "120000"},
                "last_updated": str(int(timestamp.timestamp() * 1000)),
            },
            {
                "asin": "B000",
                "last_position_heard": {"position_ms": 1000},
                "last_updated": (timestamp - timedelta(hours=1)).isoformat(),
            },
            {
                "asin": "B001",
                "last_position_heard": {"position_ms": "invalid"},
                "last_updated": timestamp.isoformat(),
            },
            {
                "asin": "foreign",
                "last_position_heard": {"position_ms": 300000},
                "last_updated": timestamp.isoformat(),
            },
        ]
    }
    with (
        patch.object(
            helper, "_request", AsyncMock(side_effect=[mixed_sample, RateLimited("Limit")])
        ) as request,
        patch(
            "music_assistant.providers.audible.audible_helper.report_current_task_failure"
        ) as failure,
    ):
        positions = await helper.get_library_last_positions([f"B{i:03}" for i in range(51)])
    assert positions == {"B000": (120000, timestamp)}
    assert request.await_count == 2
    failure.assert_called_once_with("Audible listening progress import incomplete: RateLimited")
    assert request.await_args_list[0].kwargs["asins"].split(",") == [f"B{i:03}" for i in range(25)]

    with patch.object(helper, "_call_api", AsyncMock(return_value=mixed_sample)):
        assert await helper.get_audible_resume_position("B000") == (False, 120000, timestamp)


async def test_failed_progress_fetch_reaches_the_scheduled_task(helper: AudibleHelper) -> None:
    """A rejected first request is a failed import, even when there are no positions yet."""
    error = _status_error(audible.exceptions.Unauthorized, 401)
    with (
        patch.object(helper, "_request", AsyncMock(side_effect=error)) as request,
        pytest.raises(audible.exceptions.Unauthorized),
    ):
        await helper.get_library_last_positions([f"B{i:03}" for i in range(50)])
    request.assert_awaited_once()


@pytest.fixture
def imported_book(provider: Audibleprovider, mass_mock: AsyncMock) -> Audiobook:
    """Provide one shared library entry and independent MA users."""
    owner = User(user_id="listener", username="listener", role=UserRole.USER)
    provider.auth_file = "listener-registration.json"
    mass_mock.webserver.auth.get_user.return_value = owner
    mass_mock.webserver.auth.list_users.return_value = [owner]
    mass_mock.music.database.get_row.return_value = None
    mass_mock.player_queues.all = MagicMock(return_value=())
    book = Audiobook(
        item_id="1",
        provider="library",
        name="The Test Audiobook",
        duration=3600,
        provider_mappings={
            ProviderMapping(
                item_id="B000",
                provider_domain="audible",
                provider_instance=provider.instance_id,
                in_library=True,
            ),
            ProviderMapping(
                item_id="B001",
                provider_domain="audible",
                provider_instance=provider.instance_id,
                in_library=False,
            ),
            ProviderMapping(
                item_id="B000",
                provider_domain="audible",
                provider_instance="other-audible",
                in_library=True,
            ),
        },
    )
    mass_mock.music.audiobooks.library_items.return_value = [book]
    return book


async def test_import_persists_checkpoint_and_ignores_echoes(
    provider: Audibleprovider, mass_mock: AsyncMock, imported_book: Audiobook
) -> None:
    """Write the actual timestamp once and keep the checkpoint across provider instances."""
    recorded_at = datetime.now(UTC) - timedelta(minutes=10)
    positions = cast("AsyncMock", provider.helper.get_library_last_positions)
    positions.return_value = {"B000": (120000, recorded_at)}
    mass_mock.cache.get.return_value = {}
    with patch("music_assistant.providers.audible.source_owner", return_value="listener"):
        await provider._sync_listening_progress()
        positions.assert_awaited_once_with(["B000"])
        mass_mock.music.mark_item_played.assert_awaited_once_with(
            imported_book,
            fully_played=False,
            seconds_played=120,
            userid="listener",
            provider_instance_id=provider.instance_id,
            progress_timestamp=int(recorded_at.timestamp()),
            user_initiated=False,
        )
        args, kwargs = mass_mock.cache.set.await_args
        assert args == (
            "audible_progress:listener",
            {"1:B000": [int(recorded_at.timestamp()), 120]},
        )
        assert kwargs["persistent"] is True
        assert kwargs["expiration"] > timedelta(days=180).total_seconds()
        assert kwargs["provider"] == provider.instance_id
        assert kwargs["checksum"] == provider.auth_file
        mass_mock.cache.get.return_value = args[1]
        positions.return_value = {"B000": (120000, recorded_at + timedelta(minutes=1))}
        await provider._sync_listening_progress()
    assert mass_mock.music.mark_item_played.await_count == 1


async def test_import_updates_real_playlog_and_preserves_playback_speed(
    provider: Audibleprovider, music_mass: MusicAssistant, imported_book: Audiobook
) -> None:
    """Keep local progress and speed, then accept the next genuinely newer Audible position."""
    provider.mass = music_mass
    listener = User(user_id="listener", username="listener", role=UserRole.USER)
    auth = music_mass.webserver.auth
    recorded_at = datetime.now(UTC) - timedelta(minutes=5)
    earlier = recorded_at - timedelta(minutes=1)
    later = recorded_at + timedelta(minutes=1)
    await music_mass.cache.setup(await music_mass.config.get_core_config(music_mass.cache.domain))
    with (
        patch.object(auth, "get_user", AsyncMock(return_value=listener)),
        patch.object(
            music_mass, "player_queues", MagicMock(all=MagicMock(return_value=())), create=True
        ),
    ):
        await music_mass.music.mark_item_played(
            imported_book,
            fully_played=False,
            seconds_played=300,
            playback_speed=1.5,
            userid=listener.user_id,
            progress_timestamp=int(recorded_at.timestamp()),
        )
        key = {
            "provider": "library",
            "item_id": imported_book.item_id,
            "media_type": MediaType.AUDIOBOOK.value,
            "userid": listener.user_id,
        }
        await provider._import_listening_progress(
            listener.user_id, {"B000": imported_book}, {"B000": (120000, earlier)}
        )
        row = await music_mass.music.database.get_row(DB_TABLE_MEDIA_PROGRESS, key)
        assert row is not None
        assert row["seconds_played"] == 300

        await provider._import_listening_progress(
            listener.user_id, {"B000": imported_book}, {"B000": (450000, later)}
        )
        row = await music_mass.music.database.get_row(DB_TABLE_MEDIA_PROGRESS, key)
        assert row is not None
        assert row["seconds_played"] == 450
        assert row["timestamp"] == int(later.timestamp())
        assert row["playback_speed"] == 1.5

        await music_mass.cache.clear()
        await music_mass.cache.close()
        await music_mass.cache.setup(
            await music_mass.config.get_core_config(music_mass.cache.domain)
        )
        assert await music_mass.cache.get(
            "audible_progress:listener", provider=provider.instance_id, checksum=provider.auth_file
        ) == {"1:B000": [int(later.timestamp()), 450]}


@pytest.mark.parametrize("row_is_newer", [True, False])
async def test_import_respects_existing_progress_on_provider_identity(
    provider: Audibleprovider, mass_mock: AsyncMock, imported_book: Audiobook, row_is_newer: bool
) -> None:
    """Keep newer positions and update an older provider row in place."""
    recorded_at = datetime.now(UTC) - timedelta(minutes=10)
    timestamp = int(recorded_at.timestamp())
    row_timestamp = timestamp + (60 if row_is_newer else -60)

    async def get_row(table: str, lookup: dict[str, str]) -> dict[str, int] | None:
        assert table == "media_progress"
        assert lookup["userid"] == "listener"
        if lookup["provider"] == provider.instance_id and lookup["item_id"] == "B000":
            return {"timestamp": row_timestamp}
        return None

    mass_mock.music.database.get_row.side_effect = get_row
    assert await provider._report_imported_position(imported_book, "listener", 3550, timestamp)
    if row_is_newer:
        mass_mock.music.mark_item_played.assert_not_awaited()
    else:
        args, kwargs = mass_mock.music.mark_item_played.await_args
        assert (args[0].provider, args[0].item_id) == (provider.instance_id, "B000")
        assert args[0].uri == f"{provider.instance_id}://audiobook/B000"
        assert kwargs["fully_played"] is True
        assert "playback_speed" not in kwargs


async def test_playback_after_importing_a_finished_audible_book(
    provider: Audibleprovider, music_mass: MusicAssistant
) -> None:
    """Replaying a finished import starts at the beginning; a new earlier position resumes."""
    provider.mass = music_mass
    asin = "B000"
    book = await music_mass.music.audiobooks.add_item_to_library(
        Audiobook(
            item_id=asin,
            provider=provider.instance_id,
            name="Book",
            duration=3600,
            provider_mappings={
                ProviderMapping(
                    item_id=asin, provider_domain="audible", provider_instance=provider.instance_id
                )
            },
        )
    )
    listener = User(user_id="listener", username="listener", role=UserRole.USER)
    recorded_at = (datetime.now(UTC) - timedelta(minutes=5)).replace(microsecond=357000)
    resume = cast("AsyncMock", provider.helper.get_audible_resume_position)
    with (
        patch.object(music_mass.webserver.auth, "get_user", AsyncMock(return_value=listener)),
        patch.object(music_mass, "player_queues", MagicMock(all=lambda: ()), create=True),
        patch("music_assistant.controllers.music.controller.exact_provider", return_value=provider),
    ):
        resume.return_value = (False, 3590000, recorded_at)
        assert await music_mass.music.get_resume_position(book, userid=listener.user_id) == (
            False,
            3590000,
        )
        await provider._report_imported_position(
            book, listener.user_id, 3590, int(recorded_at.timestamp())
        )
        assert await music_mass.music.get_resume_position(book, userid=listener.user_id) == (
            True,
            3590000,
        )
        resume.return_value = (False, 120000, recorded_at + timedelta(minutes=1))
        assert await music_mass.music.get_resume_position(book, userid=listener.user_id) == (
            False,
            120000,
        )


async def test_import_defers_book_while_cast_is_playing(
    provider: Audibleprovider, mass_mock: AsyncMock, imported_book: Audiobook
) -> None:
    """Defer a playing book so the same position can be considered on the next poll."""
    queue = PlayerQueue(
        queue_id="cast",
        active=True,
        display_name="Cast",
        available=True,
        items=1,
        current_item=QueueItem("cast", "book", imported_book.name, 3600, media_item=imported_book),
        state=PlaybackState.PLAYING,
    )
    mass_mock.player_queues.all.return_value = (queue,)
    positions = cast("AsyncMock", provider.helper.get_library_last_positions)
    positions.return_value = {"B000": (120000, datetime.now(UTC) - timedelta(minutes=2))}
    mass_mock.cache.get.return_value = {}
    with patch("music_assistant.providers.audible.source_owner", return_value="listener"):
        await provider._sync_listening_progress()
        mass_mock.music.mark_item_played.assert_not_awaited()
        mass_mock.cache.set.assert_not_awaited()
        queue.state = PlaybackState.IDLE
        await provider._sync_listening_progress()
    mass_mock.music.mark_item_played.assert_awaited_once()


async def test_two_audible_accounts_keep_the_newer_report(
    provider: Audibleprovider, mass_mock: AsyncMock, imported_book: Audiobook
) -> None:
    """Serialize competing updates to the same book and listener."""
    other_provider = copy(provider)
    other_provider.config = copy(provider.config)
    other_provider.config.instance_id = "other-audible"
    other_provider.auth_file = "other-registration.json"
    other_provider.helper = MagicMock(spec=AudibleHelper)
    recorded_at = datetime.now(UTC) - timedelta(minutes=5)
    positions = cast("AsyncMock", provider.helper.get_library_last_positions)
    positions.return_value = {"B000": (180000, recorded_at)}
    other_positions = cast("AsyncMock", other_provider.helper.get_library_last_positions)
    other_positions.return_value = {"B000": (120000, recorded_at - timedelta(minutes=1))}
    mass_mock.cache.get.return_value = {}
    first_write_started = asyncio.Event()
    finish_first_write = asyncio.Event()

    async def write_progress(book: Audiobook, **kwargs: Any) -> None:
        assert book == imported_book
        first_write_started.set()
        await finish_first_write.wait()
        mass_mock.music.database.get_row.return_value = {"timestamp": kwargs["progress_timestamp"]}

    mass_mock.music.mark_item_played.side_effect = write_progress
    with patch("music_assistant.providers.audible.source_owner", return_value="listener"):
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(provider._sync_listening_progress())
            await first_write_started.wait()
            tasks.create_task(other_provider._sync_listening_progress())
            await asyncio.sleep(0)
            finish_first_write.set()
    mass_mock.music.mark_item_played.assert_awaited_once()
    assert mass_mock.music.mark_item_played.await_args.kwargs["seconds_played"] == 180


@pytest.mark.parametrize("extra_listener", [False, True])
async def test_shared_import_uses_only_unambiguous_listener(
    provider: Audibleprovider, mass_mock: AsyncMock, imported_book: Audiobook, extra_listener: bool
) -> None:
    """Avoid sharing a listener's progress across an entire household."""
    assert imported_book.provider == "library"
    users = mass_mock.webserver.auth.list_users.return_value
    users.append(User(user_id="ha", username="ha", role=UserRole.SERVICE))
    if extra_listener:
        users.append(User(user_id="other", username="other", role=UserRole.USER))
    positions = cast("AsyncMock", provider.helper.get_library_last_positions)
    positions.return_value = {}
    with (
        patch("music_assistant.providers.audible.source_owner", return_value=None),
        patch("music_assistant.providers.audible.visible_music_sources", return_value=None),
    ):
        await provider._sync_listening_progress()
    assert positions.await_count == int(not extra_listener)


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


async def test_pagination_browse_helpers(helper: AudibleHelper) -> None:
    """Test browse helpers (like get_authors) use pagination."""
    # Mock _call_api to return items across pages
    # Page 1 must be full (50 items) to trigger next page
    page1_items = [
        {
            "asin": f"1_{i}",
            "content_delivery_type": "SinglePartBook",
            "authors": [{"asin": f"A1_{i}", "name": f"Author 1_{i}"}],
        }
        for i in range(50)
    ]
    page2_items = [
        {
            "asin": "2_1",
            "content_delivery_type": "SinglePartBook",
            "authors": [{"asin": "A2_1", "name": "Author 2_1"}],
        },
    ]

    async def side_effect(_: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("page") == 1:
            return {"items": page1_items}
        if kwargs.get("page") == 2:
            return {"items": page2_items}
        return {"items": []}

    with patch.object(helper, "_call_api", side_effect=side_effect):
        authors = await helper.get_authors()

        # 50 authors from page 1 + 1 from page 2 = 51
        assert len(authors) == 51
        assert authors["A1_0"] == "Author 1_0"
        assert authors["A2_1"] == "Author 2_1"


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


def _status_error(
    error: type[audible.exceptions.StatusError], status: int, headers: dict[str, str] | None = None
) -> audible.exceptions.StatusError:
    """Return the error the Audible client raises for the given HTTP status."""
    request = httpx.Request("GET", "https://api.audible.com/1.0/library")
    return error(httpx.Response(status, headers=headers, request=request), {"message": "refused"})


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
    provider.helper.get_audiobooks_by_author = AsyncMock(return_value=[])  # type: ignore[method-assign]
    provider.helper.get_audiobooks_by_genre = AsyncMock(return_value=[])  # type: ignore[method-assign]

    # Test Author with special chars
    await provider.browse("audible://authors/Author%20Name")
    provider.helper.get_audiobooks_by_author.assert_called_with("Author Name")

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
