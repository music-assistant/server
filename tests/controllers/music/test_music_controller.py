"""Tests for the music controller."""

import sqlite3
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ConfigActionResult, ProviderAccess
from music_assistant_models.enums import MediaType, ProviderSharing, ProviderType
from music_assistant_models.errors import (
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    Artist,
    Radio,
    SearchResults,
    SoundEffect,
    Track,
    UniqueList,
)

from music_assistant.constants import VACUUM_MIN_RECLAIM_RATIO
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.constants import CONF_RESET_DB
from music_assistant.controllers.music.database import MusicDatabaseSetupMixin
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.helpers.database import DatabaseConnection
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access


@pytest.fixture
async def music(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicController]:
    """Return a music controller attached to the minimal mass instance."""
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    yield controller
    # close the db connection so its worker thread does not outlive the test
    if controller._database:
        await controller._database.close()


async def test_setup_fails_clearly_without_fts5_support(music: MusicController) -> None:
    """Missing FTS5 trigram support surfaces as a clear error instead of a raw SQL error."""
    orig_execute = DatabaseConnection.execute

    async def fake_execute(
        self: DatabaseConnection, query: str, values: dict[str, Any] | None = None
    ) -> Any:
        if "USING fts5" in query:
            raise sqlite3.OperationalError("no such tokenizer: trigram")
        return await orig_execute(self, query, values)

    with (
        patch.object(DatabaseConnection, "execute", fake_execute),
        pytest.raises(MusicAssistantError, match=r"SQLite 3\.34"),
    ):
        await music._setup_database()


async def test_setup_skips_vacuum_when_little_reclaimable(music: MusicController) -> None:
    """Test that the library db startup vacuum is skipped when little can be reclaimed."""
    with (
        patch.object(
            DatabaseConnection,
            "get_reclaimable_ratio",
            AsyncMock(return_value=VACUUM_MIN_RECLAIM_RATIO / 2),
        ),
        patch.object(DatabaseConnection, "vacuum", AsyncMock()) as mock_vacuum,
    ):
        await music._setup_database()
    mock_vacuum.assert_not_called()


async def test_setup_runs_vacuum_when_reclaimable(music: MusicController) -> None:
    """Test that the library db startup vacuum runs when enough space can be reclaimed."""
    with (
        patch.object(
            DatabaseConnection,
            "get_reclaimable_ratio",
            AsyncMock(return_value=VACUUM_MIN_RECLAIM_RATIO + 0.1),
        ),
        patch.object(DatabaseConnection, "vacuum", AsyncMock()) as mock_vacuum,
    ):
        await music._setup_database()
    mock_vacuum.assert_awaited_once_with()


async def test_reset_db_action_reports_its_outcome(music: MusicController) -> None:
    """The reset-database action reports its outcome instead of re-rendering the config form."""
    with (
        patch.object(music, "_reset_database", AsyncMock()) as mock_reset,
        patch.object(music.mass.cache, "clear", AsyncMock()) as mock_clear,
        patch.object(music, "start_sync", AsyncMock()) as mock_sync,
    ):
        result = await music.handle_config_action(CONF_RESET_DB)

    mock_reset.assert_awaited_once()
    mock_clear.assert_awaited_once()
    mock_sync.assert_awaited_once()
    assert isinstance(result, ConfigActionResult)
    assert result.translation_key == f"{CONF_RESET_DB}.result"
    assert result.open_url is None


@pytest.mark.parametrize(("role", "synced"), [(UserRole.ADMIN, True), (UserRole.USER, False)])
async def test_sync_of_a_source_not_shared_with_the_user(
    music: MusicController, role: UserRole, synced: bool
) -> None:
    """An admin can sync a music source of another user; a member can not."""
    sources = [
        MagicMock(spec=MusicProvider, type=ProviderType.MUSIC, instance_id=instance_id)
        for instance_id in ("spotify--own", "spotify--other")
    ]
    set_music_source_access(
        music.mass,
        {
            "spotify--own": ProviderAccess(owner="user-a", sharing=ProviderSharing.PRIVATE),
            "spotify--other": ProviderAccess(owner="user-b", sharing=ProviderSharing.PRIVATE),
        },
    )
    music.mass.tasks = MagicMock()
    set_current_user(User(user_id="user-a", username="user-a", role=role))
    try:
        with (
            patch.object(
                type(music.mass), "providers", new_callable=PropertyMock, return_value=sources
            ),
            patch.object(music, "library_supported", return_value=True),
            patch.object(music, "_schedule_provider_mediatype_sync", AsyncMock()),
            patch.object(
                music.mass.config, "get_provider_config_value", AsyncMock(return_value=True)
            ),
        ):
            tasks = await music.start_sync([MediaType.TRACK], ["spotify--other"])
    finally:
        set_current_user(None)

    assert bool(tasks) is synced


async def test_reset_db_action_is_destructive(music: MusicController) -> None:
    """The reset-database action is flagged destructive so clients ask for confirmation."""
    entries = await music.get_config_entries()

    reset_entry = next(entry for entry in entries if entry.key == CONF_RESET_DB)
    assert reset_entry.destructive is True


def test_database_setup_mixin_applied() -> None:
    """The database setup/migration logic is provided to the controller via the mixin."""
    assert issubclass(MusicController, MusicDatabaseSetupMixin)
    # the schema/migration entrypoints resolve on the controller
    assert hasattr(MusicController, "_setup_database")
    assert hasattr(MusicController, "_reset_database")
    assert hasattr(MusicController, "_cleanup_database")


async def test_cleanup_database_runs_on_empty_library(music: MusicController) -> None:
    """Database maintenance/cleanup completes without error on a freshly created library."""
    await music._setup_database()
    # should be a no-op on an empty database, but must run end-to-end against a real connection
    await music._cleanup_database()


async def test_missing_library_artist_lookup_on_empty_library(music: MusicController) -> None:
    """A background lookup for a stale library artist completes without an exception."""
    await music._setup_database()

    with pytest.raises(MediaNotFoundError):
        await music.artists.get_library_item("27")

    task = music.mass.create_task(
        music.get_library_item_by_prov_id(MediaType.ARTIST, "27", "library")
    )

    assert await task is None


def _sound_effect() -> SoundEffect:
    """Return a minimal SoundEffect item."""
    return SoundEffect(
        item_id="rain.mp3",
        provider="filesystem_local--test",
        name="rain",
        provider_mappings=set(),
    )


async def test_get_track_by_name_matches_requested_version() -> None:
    """An explicitly requested track version selects the search result with that version."""
    controller = MusicController.__new__(MusicController)
    studio, live = (
        Track(
            item_id=item_id,
            provider="test",
            name="Some Song",
            version=version,
            provider_mappings=set(),
        )
        for item_id, version in (("1", ""), ("2", "Live"))
    )
    controller.mass = MagicMock()
    controller.mass.music.search = AsyncMock(return_value=SearchResults(tracks=[studio, live]))

    assert await controller.get_track_by_name("Some Song", track_version="Live") is live


async def test_get_track_by_name_library_only_never_asks_a_provider() -> None:
    """A library only lookup restricts every search, also those of its fallbacks, to the library."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    controller.mass.music.search = AsyncMock(return_value=SearchResults())

    assert (
        await controller.get_track_by_name("Some Song | Extra", "Artist", library_only=True) is None
    )
    searches = controller.mass.music.search.await_args_list
    assert len(searches) == 2
    assert all(search.kwargs["providers"] == ["library"] for search in searches)


async def test_get_track_by_name_matches_a_combined_artist_credit() -> None:
    """A station crediting two artists as one name finds the track that lists them apart."""
    controller = MusicController.__new__(MusicController)
    track = Track(
        item_id="1",
        provider="test",
        name="Staring At The Sun",
        provider_mappings=set(),
        artists=UniqueList(
            [
                Artist(item_id="a", provider="test", name="FISHER", provider_mappings=set()),
                Artist(item_id="b", provider="test", name="LAUREL", provider_mappings=set()),
            ]
        ),
    )
    controller.mass = MagicMock()
    controller.mass.music.search = AsyncMock(return_value=SearchResults(tracks=[track]))

    assert await controller.get_track_by_name("Staring At The Sun", "FISHER & LAUREL") is track
    assert await controller.get_track_by_name("Staring At The Sun", "FISHER feat. LAUREL") is track
    assert await controller.get_track_by_name("Staring At The Sun", "Someone Else") is None


async def test_get_track_by_name_matches_a_featured_credit_on_the_primary_artist() -> None:
    """A provider that lists only the primary artist matches the station's featured credit."""
    controller = MusicController.__new__(MusicController)
    track = Track(
        item_id="1",
        provider="test",
        name="This Is What You Came For",
        provider_mappings=set(),
        artists=UniqueList(
            [Artist(item_id="a", provider="test", name="Calvin Harris", provider_mappings=set())]
        ),
    )
    controller.mass = MagicMock()
    controller.mass.music.search = AsyncMock(return_value=SearchResults(tracks=[track]))

    assert (
        await controller.get_track_by_name(
            "This Is What You Came For", "Calvin Harris feat. Rihanna"
        )
        is track
    )
    # the artist the track does not name is still part of the credit
    assert await controller.get_track_by_name("This Is What You Came For", "Rihanna") is None


async def test_get_track_by_name_does_not_match_part_of_a_band_name() -> None:
    """A credit naming part of a band does not resolve that band's track."""
    controller = MusicController.__new__(MusicController)
    track = Track(
        item_id="1",
        provider="test",
        name="The Cave",
        provider_mappings=set(),
        artists=UniqueList(
            [Artist(item_id="a", provider="test", name="Mumford & Sons", provider_mappings=set())]
        ),
    )
    controller.mass = MagicMock()
    controller.mass.music.search = AsyncMock(return_value=SearchResults(tracks=[track]))

    assert await controller.get_track_by_name("The Cave", "Mumford") is None


async def test_add_to_favorites_rejects_sound_effect() -> None:
    """add_item_to_favorites raises UnsupportedFeaturedException for SOUND_EFFECT."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    with pytest.raises(UnsupportedFeaturedException, match="can not be favorites"):
        await controller.add_item_to_favorites(_sound_effect())


async def test_add_to_library_rejects_sound_effect() -> None:
    """add_item_to_library raises UnsupportedFeaturedException for SOUND_EFFECT."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    controller.get_item = AsyncMock(return_value=_sound_effect())  # type: ignore[method-assign]
    with pytest.raises(UnsupportedFeaturedException, match="can not be library items"):
        await controller.add_item_to_library(_sound_effect())


async def test_add_to_favorites_rejects_podcast_episode() -> None:
    """An episode is refused as a favorite, as it is never stored in the library."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    controller.get_item = AsyncMock()  # type: ignore[method-assign]
    episode = MagicMock(media_type=MediaType.PODCAST_EPISODE)
    with pytest.raises(
        UnsupportedFeaturedException, match="podcast_episode items can not be favorites"
    ) as err:
        await controller.add_item_to_favorites(episode)
    assert err.value.translation_key == "item_type_not_favorite"
    controller.get_item.assert_not_awaited()


async def test_add_to_library_rejects_podcast_episode() -> None:
    """An episode is refused as a library item, without asking its provider for it."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    episode = MagicMock(media_type=MediaType.PODCAST_EPISODE)
    controller.get_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=ProviderUnavailableError("offline")
    )
    with pytest.raises(
        UnsupportedFeaturedException, match="podcast_episode items can not be library items"
    ) as err:
        await controller.add_item_to_library(episode)
    assert err.value.translation_key == "item_type_not_library_item"
    controller.get_item.assert_not_awaited()


async def test_add_to_favorites_rejects_podcast_episode_uri() -> None:
    """An episode given by its uri is refused before anything is looked up."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    controller.get_item_by_uri = AsyncMock()  # type: ignore[method-assign]
    with pytest.raises(UnsupportedFeaturedException, match="can not be favorites") as err:
        await controller.add_item_to_favorites("itunes_podcasts://podcast_episode/episode-1")
    assert err.value.translation_key == "item_type_not_favorite"
    controller.get_item_by_uri.assert_not_awaited()


async def test_add_to_favorites_rejects_stale_sound_effect_uri() -> None:
    """A stale sound-effect URI (provider unloaded) raises the honest error."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    with pytest.raises(UnsupportedFeaturedException, match="can not be favorites"):
        await controller.add_item_to_favorites("stale_provider://sound_effect/rain.mp3")


async def test_add_to_library_rejects_stale_sound_effect_uri() -> None:
    """A stale sound-effect URI (provider unloaded) raises the honest error."""
    controller = MusicController.__new__(MusicController)
    controller.mass = MagicMock()
    with pytest.raises(UnsupportedFeaturedException, match="can not be library items"):
        await controller.add_item_to_library("stale_provider://sound_effect/rain.mp3")


async def test_get_item_passes_sound_effect_type_to_builtin_provider() -> None:
    """Builtin instance URIs keep the parsed SOUND_EFFECT media type."""
    controller = MusicController.__new__(MusicController)
    sound_effect = _sound_effect()
    builtin_provider = MagicMock()
    builtin_provider.domain = "builtin"
    builtin_provider.parse_item = AsyncMock(return_value=sound_effect)
    controller.mass = MagicMock()
    controller.mass.get_provider.side_effect = lambda provider_id: (
        builtin_provider if provider_id in {"builtin", "builtin_1"} else None
    )

    result = await controller.get_item(
        MediaType.SOUND_EFFECT,
        "http://example.com/intro.mp3",
        "builtin_1",
    )

    assert result is sound_effect
    builtin_provider.parse_item.assert_awaited_once_with(
        "http://example.com/intro.mp3",
        requested_media_type=MediaType.SOUND_EFFECT,
    )


async def test_get_item_builtin_radio_keeps_user_supplied_details() -> None:
    """A builtin radio URI resolves through get_radio so it stays a radio station."""
    controller = MusicController.__new__(MusicController)
    radio = Radio(
        item_id="http://stream.example.com",
        provider="builtin",
        name="My Station",
        provider_mappings=set(),
    )
    builtin_provider = MagicMock()
    builtin_provider.domain = "builtin"
    builtin_provider.parse_item = AsyncMock()
    builtin_provider.get_radio = AsyncMock(return_value=radio)
    controller.mass = MagicMock()
    controller.mass.get_provider.side_effect = lambda provider_id: (
        builtin_provider if provider_id in {"builtin", "builtin_1"} else None
    )

    result = await controller.get_item(
        MediaType.RADIO,
        "http://stream.example.com",
        "builtin_1",
    )

    assert result is radio
    builtin_provider.get_radio.assert_awaited_once_with("http://stream.example.com")
    builtin_provider.parse_item.assert_not_awaited()


async def test_get_item_builtin_track_keeps_user_supplied_details() -> None:
    """A builtin track URI resolves through get_track so it stays a track."""
    controller = MusicController.__new__(MusicController)
    track = Track(
        item_id="http://media.example.com/song.mp3",
        provider="builtin",
        name="My Song",
        provider_mappings=set(),
    )
    builtin_provider = MagicMock()
    builtin_provider.domain = "builtin"
    builtin_provider.parse_item = AsyncMock()
    builtin_provider.get_track = AsyncMock(return_value=track)
    controller.mass = MagicMock()
    controller.mass.get_provider.side_effect = lambda provider_id: (
        builtin_provider if provider_id in {"builtin", "builtin_1"} else None
    )

    result = await controller.get_item(
        MediaType.TRACK,
        "http://media.example.com/song.mp3",
        "builtin_1",
    )

    assert result is track
    builtin_provider.get_track.assert_awaited_once_with("http://media.example.com/song.mp3")
    builtin_provider.parse_item.assert_not_awaited()


async def test_get_item_builtin_unknown_type_still_parses_url() -> None:
    """A plain URL of unknown media type is probed by the builtin provider."""
    controller = MusicController.__new__(MusicController)
    radio = Radio(
        item_id="http://stream.example.com",
        provider="builtin",
        name="My Station",
        provider_mappings=set(),
    )
    builtin_provider = MagicMock()
    builtin_provider.domain = "builtin"
    builtin_provider.parse_item = AsyncMock(return_value=radio)
    builtin_provider.get_radio = AsyncMock()
    controller.mass = MagicMock()
    controller.mass.get_provider.side_effect = lambda provider_id: (
        builtin_provider if provider_id in {"builtin", "builtin_1"} else None
    )

    result = await controller.get_item(
        MediaType.UNKNOWN,
        "http://stream.example.com",
        "builtin_1",
    )

    assert result is radio
    builtin_provider.parse_item.assert_awaited_once_with(
        "http://stream.example.com",
        requested_media_type=MediaType.UNKNOWN,
    )
    builtin_provider.get_radio.assert_not_awaited()


async def test_get_item_builtin_playlist_instance_uses_playlist_controller() -> None:
    """Builtin instance playlists should still resolve through the playlist controller."""
    controller = MusicController.__new__(MusicController)
    builtin_provider = MagicMock()
    builtin_provider.domain = "builtin"
    builtin_provider.parse_item = AsyncMock()
    playlist_controller = MagicMock()
    playlist_item = MagicMock()
    playlist_controller.get = AsyncMock(return_value=playlist_item)
    controller.mass = MagicMock()
    controller.mass.get_provider.side_effect = lambda provider_id: (
        builtin_provider if provider_id in {"builtin", "builtin_1"} else None
    )
    controller.get_controller = MagicMock(return_value=playlist_controller)  # type: ignore[method-assign]

    result = await controller.get_item(
        MediaType.PLAYLIST,
        "playlist_123",
        "builtin_1",
    )

    assert result is playlist_item
    builtin_provider.parse_item.assert_not_awaited()
    controller.get_controller.assert_called_once_with(MediaType.PLAYLIST)
    playlist_controller.get.assert_awaited_once_with(
        item_id="playlist_123",
        provider_instance_id_or_domain="builtin_1",
        allow_update_metadata=True,
    )
