"""Test Tidal Provider integration."""

import json
from collections.abc import AsyncGenerator, Generator
from datetime import datetime
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from music_assistant_models.enums import ExternalID, MediaType, ProviderFeature
from music_assistant_models.errors import LoginFailed, MediaNotFoundError, ProviderUnavailableError
from music_assistant_models.media_items import Album, Artist, Playlist, Track

from music_assistant.controllers.music.constants import (
    CACHE_CATEGORY_LISTINGS,
    CACHE_CATEGORY_SEARCH_RESULTS,
)
from music_assistant.mass import MusicAssistant
from music_assistant.providers.tidal.constants import (
    CACHE_CATEGORY_COLLECTION_ORIGINAL_ID,
    CACHE_CATEGORY_ISRC_MAP,
    CONF_DOLBY_ATMOS,
    CONF_DOLBY_ATMOS_APPLIED,
    TRACK_REDIRECT_EXPIRATION,
)
from music_assistant.providers.tidal.provider import SUPPORTED_FEATURES, TidalProvider
from tests.common import use_real_create_task, wait_for_cache_writes


@pytest.fixture
def mass_mock() -> Mock:
    """Return a mock MusicAssistant instance."""
    mass = Mock()
    mass.http_session = AsyncMock()
    mass.metadata.locale = "en_US"
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    mass.cache.delete = AsyncMock()
    use_real_create_task(mass)
    return mass


@pytest.fixture
def manifest_mock() -> Mock:
    """Return a mock provider manifest."""
    manifest = Mock()
    manifest.domain = "tidal"
    return manifest


@pytest.fixture
def config_mock() -> Mock:
    """Return a mock provider config."""
    config = Mock()
    config.name = "Tidal Test"
    config.instance_id = "tidal_test"
    config.enabled = True
    config.get_value.side_effect = lambda key: {
        "auth_token": "mock_access_token",
        "refresh_token": "mock_refresh_token",
        "expiry_time": 1234567890,
        "user_id": "12345",
        "log_level": "INFO",
    }.get(key, "INFO" if "log" in key else None)
    return config


@pytest.fixture
def provider(mass_mock: Mock, manifest_mock: Mock, config_mock: Mock) -> TidalProvider:
    """Return a TidalProvider instance."""
    return TidalProvider(mass_mock, manifest_mock, config_mock)


@pytest.fixture
async def cached_provider(provider: TidalProvider, mass_minimal: MusicAssistant) -> TidalProvider:
    """Return the TidalProvider, backed by a real cache."""
    await mass_minimal.cache._setup_database()
    provider.mass = mass_minimal
    return provider


@pytest.fixture
def startable_provider(cached_provider: TidalProvider) -> Generator[TidalProvider]:
    """Return the TidalProvider with a real config store, signing in without asking Tidal."""
    cached_provider.mass.music = Mock(domain="music")
    cached_provider.mass.streams = Mock()
    cached_provider.mass.streams.audio_analysis.delete_supplied_loudness = AsyncMock()
    cached_provider.config.setup_data = {}
    session = {"userId": "12345", "sessionId": "session_123"}
    with (
        patch.object(cached_provider.auth, "initialize", AsyncMock(return_value=True)),
        patch.object(cached_provider.auth, "update_user_info", AsyncMock()),
        patch.object(cached_provider.api, "get", AsyncMock(return_value=session)),
    ):
        yield cached_provider


async def test_provider_initialization(
    mass_mock: Mock, manifest_mock: Mock, config_mock: Mock
) -> None:
    """Test provider initialization creates all managers."""
    provider = TidalProvider(mass_mock, manifest_mock, config_mock)

    assert provider.auth is not None
    assert provider.api is not None
    assert provider.library is not None
    assert provider.media is not None
    assert provider.playlists is not None
    assert provider.recommendations_manager is not None
    assert provider.streaming is not None


_SETUP_VALUES = {
    "auth_token": "mock_access_token",
    "refresh_token": "mock_refresh_token",
    "expiry_time": 1234567890,
    "user_id": "12345",
}


async def test_dolby_atmos_is_off_by_default(provider: TidalProvider) -> None:
    """Dolby Atmos is an option of the provider that the user has to turn on."""
    entries = {entry.key: entry for entry in await provider.get_config_entries()}

    assert entries[CONF_DOLBY_ATMOS].default_value is False
    assert provider.dolby_atmos_enabled is False


@pytest.mark.parametrize(
    ("record", "enabled", "cleaned"),
    [
        pytest.param({}, False, False, id="first start, off"),
        pytest.param({}, True, True, id="first start, on"),
        pytest.param({CONF_DOLBY_ATMOS_APPLIED: False}, False, False, id="stays off"),
        pytest.param({CONF_DOLBY_ATMOS_APPLIED: True}, True, False, id="stays on"),
        pytest.param({CONF_DOLBY_ATMOS_APPLIED: False}, True, True, id="turned on"),
        pytest.param({CONF_DOLBY_ATMOS_APPLIED: True}, False, True, id="turned off"),
        pytest.param({CONF_DOLBY_ATMOS_APPLIED: None}, False, True, id="off, after a failure"),
        pytest.param({CONF_DOLBY_ATMOS_APPLIED: None}, True, True, id="on, after a failure"),
    ],
)
async def test_start_drops_what_another_dolby_atmos_setting_left(
    startable_provider: TidalProvider, record: dict[str, bool | None], enabled: bool, cleaned: bool
) -> None:
    """A start with another setting than the last one drops what depends on it, once."""
    mass, instance_id = startable_provider.mass, startable_provider.instance_id
    delete_loudness = cast("AsyncMock", mass.streams.audio_analysis.delete_supplied_loudness)
    depends = [
        ("get_album.1", instance_id, 0),
        ("query", instance_id, CACHE_CATEGORY_SEARCH_RESULTS),
        ("query", "music", CACHE_CATEGORY_SEARCH_RESULTS),
        ("artist_albums", f"{instance_id}://artist/1", CACHE_CATEGORY_LISTINGS),
        ("artist_albums", "library://artist/1", CACHE_CATEGORY_LISTINGS),
        ("versions", "other_provider://album/1", CACHE_CATEGORY_LISTINGS),
    ]
    keeps = [
        ("get_album.1", "other_provider", 0),
        ("previous_library_ids", instance_id, 1),
        ("stale_id", instance_id, CACHE_CATEGORY_ISRC_MAP),
        ("live_id", instance_id, CACHE_CATEGORY_COLLECTION_ORIGINAL_ID),
    ]
    for key, provider, category in depends + keeps:
        await mass.cache.set(key, "value", provider=provider, category=category)

    async def _left(entries: list[tuple[str, str, int]]) -> list[tuple[str, str, int]]:
        return [
            (key, provider, category)
            for key, provider, category in entries
            if await mass.cache.get(key, provider=provider, category=category) is not None
        ]

    _set_dolby_atmos(startable_provider, enabled, record)
    with patch.object(
        startable_provider, "_update_setup_data", wraps=startable_provider._update_setup_data
    ) as update_setup_data:
        await startable_provider.handle_async_init()
        # the same setting again: a next start has nothing left to do
        await startable_provider.handle_async_init()

    assert startable_provider.dolby_atmos_enabled is enabled
    assert await _left(depends) == ([] if cleaned else depends)
    assert await _left(keeps) == keeps
    assert delete_loudness.await_args_list == ([call("tidal")] if cleaned else [])
    assert update_setup_data.call_args_list == (
        [call(CONF_DOLBY_ATMOS_APPLIED, enabled)] if cleaned else []
    )


@pytest.mark.parametrize("next_enabled", [False, True])
async def test_start_goes_on_when_the_dolby_atmos_cleanup_fails(
    startable_provider: TidalProvider, caplog: pytest.LogCaptureFixture, next_enabled: bool
) -> None:
    """A failed clean-up does not stop the provider, and the next start does it again."""
    delete_loudness = cast(
        "AsyncMock", startable_provider.mass.streams.audio_analysis.delete_supplied_loudness
    )
    delete_loudness.side_effect = ProviderUnavailableError("no analysis database")
    _set_dolby_atmos(startable_provider, True, {})

    await startable_provider.handle_async_init()

    assert startable_provider.dolby_atmos_enabled is True
    assert "no analysis database" in caplog.text
    assert startable_provider.get_setup_value(CONF_DOLBY_ATMOS_APPLIED, False) is None
    # also when the setting is back at what it was before the failure
    delete_loudness.reset_mock(side_effect=True)
    cast("Mock", startable_provider.config).get_value.side_effect = {
        CONF_DOLBY_ATMOS: next_enabled
    }.get
    await startable_provider.handle_async_init()
    await startable_provider.handle_async_init()
    delete_loudness.assert_awaited_once_with("tidal")


async def test_handle_async_init_success(provider: TidalProvider) -> None:
    """Test successful async initialization."""
    with (
        patch.object(
            provider,
            "get_setup_value",
            side_effect=lambda key, default=None: _SETUP_VALUES.get(key, default),
        ),
        patch.object(provider.auth, "initialize", new_callable=AsyncMock) as mock_init,
        patch.object(provider.api, "get", new_callable=AsyncMock) as mock_get,
        patch.object(provider, "get_user", new_callable=AsyncMock) as mock_get_user,
        patch.object(provider.auth, "update_user_info", new_callable=AsyncMock),
    ):
        mock_init.return_value = True
        mock_get.return_value = {"userId": "12345", "sessionId": "session_123"}
        mock_get_user.return_value = {"id": "12345", "username": "testuser"}

        await provider.handle_async_init()

        mock_init.assert_called_once()
        mock_get.assert_called_with("sessions")


async def test_handle_async_init_migrates_iso_expiry(provider: TidalProvider) -> None:
    """Test a legacy ISO-string expiry_time is converted to a timestamp and persisted."""
    values = dict(_SETUP_VALUES)
    values["expiry_time"] = "2026-01-01T12:00:00+00:00"

    with (
        patch.object(
            provider,
            "get_setup_value",
            side_effect=lambda key, default=None: values.get(key, default),
        ),
        patch.object(provider, "_update_setup_data") as mock_update,
        patch.object(provider.auth, "initialize", new_callable=AsyncMock) as mock_init,
        patch.object(provider.api, "get", new_callable=AsyncMock) as mock_get,
        patch.object(provider, "get_user", new_callable=AsyncMock) as mock_get_user,
        patch.object(provider.auth, "update_user_info", new_callable=AsyncMock),
    ):
        mock_init.return_value = True
        mock_get.return_value = {"userId": "12345", "sessionId": "session_123"}
        mock_get_user.return_value = {"id": "12345"}

        await provider.handle_async_init()

    expected_ts = datetime.fromisoformat("2026-01-01T12:00:00+00:00").timestamp()
    mock_update.assert_called_once_with("expiry_time", expected_ts)
    auth_blob = json.loads(mock_init.call_args[0][0])
    assert auth_blob["expires_at"] == expected_ts


async def test_handle_async_init_missing_auth() -> None:
    """Test async initialization fails with missing auth."""
    mass = Mock()
    mass.http_session = AsyncMock()
    mass.metadata.locale = "en_US"

    manifest = Mock()
    manifest.domain = "tidal"

    config = Mock()
    config.name = "Tidal Test"
    config.instance_id = "tidal_test"
    config.enabled = True
    config.get_value.side_effect = lambda key: "INFO" if "log" in key else None  # Missing auth data

    provider = TidalProvider(mass, manifest, config)

    with (
        patch.object(provider, "get_setup_value", return_value=None),
        pytest.raises(LoginFailed, match="Missing authentication data"),
    ):
        await provider.handle_async_init()


async def test_handle_async_init_auth_failed(provider: TidalProvider) -> None:
    """Test async initialization fails when auth initialize fails."""
    with (
        patch.object(
            provider,
            "get_setup_value",
            side_effect=lambda key, default=None: _SETUP_VALUES.get(key, default),
        ),
        patch.object(provider.auth, "initialize", new_callable=AsyncMock) as mock_init,
    ):
        mock_init.return_value = False

        with pytest.raises(LoginFailed, match="Failed to authenticate with Tidal"):
            await provider.handle_async_init()


async def test_search_delegates_to_media(provider: TidalProvider) -> None:
    """Test search delegates to media manager."""
    with patch.object(provider.media, "search", new_callable=AsyncMock) as mock_search:
        mock_search.return_value = Mock()

        await provider.search("test query", [MediaType.ARTIST], limit=10)

        mock_search.assert_called_with("test query", [MediaType.ARTIST], 10)


async def test_get_similar_tracks_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_similar_tracks delegates to media manager."""
    with patch.object(provider.media, "get_similar_tracks", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = []

        result = await provider.get_similar_tracks("123", limit=30)

        mock_get.assert_called_with("123", 30)
        assert result == []


async def test_get_artist_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_artist delegates to media manager."""
    with patch.object(provider.media, "get_artist", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = Mock(spec=Artist)

        result = await provider.get_artist("123")

        mock_get.assert_called_with("123")
        assert result is not None


async def test_get_album_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_album delegates to media manager."""
    with patch.object(provider.media, "get_album", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = Mock(spec=Album)

        result = await provider.get_album("123")

        mock_get.assert_called_with("123")
        assert result is not None


async def test_get_track_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_track delegates to media manager."""
    with patch.object(provider.media, "get_track", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = Mock(spec=Track)

        result = await provider.get_track("123")

        mock_get.assert_called_with("123")
        assert result is not None


async def test_get_track_by_external_id_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_track_by_external_id delegates to media manager."""
    with patch.object(
        provider.media, "get_track_by_external_id", new_callable=AsyncMock
    ) as mock_get:
        mock_get.return_value = Mock(spec=Track)

        result = await provider.get_track_by_external_id("US1234567890", ExternalID.ISRC)

        mock_get.assert_called_with("US1234567890", ExternalID.ISRC)
        assert result is not None


async def test_get_album_by_external_id_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_album_by_external_id delegates to media manager."""
    with patch.object(
        provider.media, "get_album_by_external_id", new_callable=AsyncMock
    ) as mock_get:
        mock_get.return_value = Mock(spec=Album)

        result = await provider.get_album_by_external_id("00602547852748", ExternalID.BARCODE)

        mock_get.assert_called_with("00602547852748", ExternalID.BARCODE)
        assert result is not None


async def test_get_track_by_external_id_not_found_is_cached(cached_provider: TidalProvider) -> None:
    """Test a track Tidal does not have is looked up once, then answered from the cache."""
    with patch.object(
        cached_provider.media, "get_track_by_external_id", new_callable=AsyncMock
    ) as mock_get:
        mock_get.return_value = None
        lookup = cached_provider.get_track_by_external_id

        assert await lookup("US1234567890", ExternalID.ISRC) is None
        await wait_for_cache_writes(cached_provider.mass)
        assert await lookup("US1234567890", ExternalID.ISRC) is None

        mock_get.assert_awaited_once()


async def test_get_album_by_external_id_not_found_is_cached(cached_provider: TidalProvider) -> None:
    """Test an album Tidal does not have is looked up once, then answered from the cache."""
    with patch.object(
        cached_provider.media, "get_album_by_external_id", new_callable=AsyncMock
    ) as mock_get:
        mock_get.return_value = None
        lookup = cached_provider.get_album_by_external_id

        assert await lookup("00602547852748", ExternalID.BARCODE) is None
        await wait_for_cache_writes(cached_provider.mass)
        assert await lookup("00602547852748", ExternalID.BARCODE) is None

        mock_get.assert_awaited_once()


def test_supported_features_include_external_id_lookups() -> None:
    """Test the track/album external-id lookup features are advertised."""
    assert ProviderFeature.TRACK_BY_EXTERNAL_ID in SUPPORTED_FEATURES
    assert ProviderFeature.ALBUM_BY_EXTERNAL_ID in SUPPORTED_FEATURES


async def test_get_playlist_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_playlist delegates to media manager."""
    with patch.object(provider.media, "get_playlist", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = Mock(spec=Playlist)

        result = await provider.get_playlist("123")

        mock_get.assert_called_with("123")
        assert result is not None


async def test_get_album_tracks_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_album_tracks delegates to media manager."""
    with patch.object(provider.media, "get_album_tracks", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = []

        result = await provider.get_album_tracks("123")

        mock_get.assert_called_with("123")
        assert result == []


async def test_get_artist_albums_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_artist_albums delegates to media manager."""
    with patch.object(provider.media, "get_artist_albums", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = []

        result = await provider.get_artist_albums("123")

        mock_get.assert_called_with("123")
        assert result == []


async def test_get_artist_tracks_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_artist_tracks delegates to media manager."""
    with patch.object(provider.media, "get_artist_tracks", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = []

        result = await provider.get_artist_tracks("123")

        mock_get.assert_called_with("123")
        assert result == []


async def test_get_artist_toptracks_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_artist_toptracks delegates to media manager."""
    with patch.object(provider.media, "get_artist_toptracks", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = []

        await provider.get_artist_toptracks("123")

        mock_get.assert_called_with("123")


async def test_get_playlist_tracks_delegates_to_media(provider: TidalProvider) -> None:
    """Test get_playlist_tracks delegates to media manager."""
    with patch.object(provider.media, "get_playlist_tracks", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = []

        await provider.get_playlist_tracks("123", page=2)

        mock_get.assert_called_with("123", 2)


async def test_get_playlist_tracks_serves_a_playlist_from_the_cache(
    cached_provider: TidalProvider,
) -> None:
    """Test the tracks of a regular playlist are fetched once, then answered from the cache."""
    track = Track(item_id="1", provider="tidal_test", name="Song", provider_mappings=set())
    with patch.object(
        cached_provider.media, "get_playlist_tracks", new_callable=AsyncMock
    ) as mock_get:
        mock_get.return_value = [track]

        assert await cached_provider.get_playlist_tracks("123") == [track]
        await wait_for_cache_writes(cached_provider.mass)

        assert await cached_provider.get_playlist_tracks("123") == [track]
        mock_get.assert_awaited_once()


async def test_get_playlist_tracks_reads_a_mix_from_its_feed(
    cached_provider: TidalProvider,
) -> None:
    """Test a mix is not kept in the playlist tracks cache, so its replaced tracks show at once."""
    old_track = Track(item_id="1", provider="tidal_test", name="Old", provider_mappings=set())
    new_track = Track(item_id="2", provider="tidal_test", name="New", provider_mappings=set())
    with patch.object(
        cached_provider.media, "get_playlist_tracks", new_callable=AsyncMock
    ) as mock_get:
        mock_get.side_effect = [[old_track], [new_track]]

        assert await cached_provider.get_playlist_tracks("mix_abc") == [old_track]
        await wait_for_cache_writes(cached_provider.mass)

        assert await cached_provider.get_playlist_tracks("mix_abc") == [new_track]
        assert mock_get.await_count == 2


async def test_forget_playlist_tracks_drops_the_cached_tracks(
    cached_provider: TidalProvider,
) -> None:
    """Test the cached tracks of a playlist are fetched anew once Music Assistant changed it."""
    with patch.object(
        cached_provider.media, "get_playlist_tracks", new_callable=AsyncMock
    ) as mock_get:
        mock_get.return_value = []

        await cached_provider.get_playlist_tracks("123", page=0)
        await wait_for_cache_writes(cached_provider.mass)
        await cached_provider.forget_playlist_tracks("123")
        await cached_provider.get_playlist_tracks("123", page=0)

        assert mock_get.await_count == 2


async def test_get_stream_details_delegates_to_streaming(provider: TidalProvider) -> None:
    """Test get_stream_details delegates to streaming manager."""
    with patch.object(provider.streaming, "get_stream_details", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = Mock()

        result = await provider.get_stream_details("123")

        mock_get.assert_called_with("123")
        assert result is not None


async def test_get_item_mapping(provider: TidalProvider) -> None:
    """Test get_item_mapping creates correct ItemMapping."""
    mapping = provider.get_item_mapping(MediaType.ARTIST, "123", "Test Artist")

    assert mapping.media_type == MediaType.ARTIST
    assert mapping.item_id == "123"
    assert mapping.provider == provider.instance_id
    assert mapping.name == "Test Artist"


async def test_get_library_artists_delegates_to_library(provider: TidalProvider) -> None:
    """Test get_library_artists delegates to library manager."""

    async def mock_generator() -> AsyncGenerator[Any]:
        yield Mock(spec=Artist)
        yield Mock(spec=Artist)

    with patch.object(provider.library, "get_artists", return_value=mock_generator()):
        artists = []
        async for artist in provider.get_library_artists():
            artists.append(artist)

        assert len(artists) == 2


async def test_get_library_albums_delegates_to_library(provider: TidalProvider) -> None:
    """Test get_library_albums delegates to library manager."""

    async def mock_generator() -> AsyncGenerator[Any]:
        yield Mock(spec=Album)

    with patch.object(provider.library, "get_albums", return_value=mock_generator()):
        albums = []
        async for album in provider.get_library_albums():
            albums.append(album)

        assert len(albums) == 1


async def test_get_library_tracks_delegates_to_library(provider: TidalProvider) -> None:
    """Test get_library_tracks delegates to library manager."""

    async def mock_generator() -> AsyncGenerator[Any]:
        yield Mock(spec=Track)
        yield Mock(spec=Track)
        yield Mock(spec=Track)

    with patch.object(provider.library, "get_tracks", return_value=mock_generator()):
        tracks = []
        async for track in provider.get_library_tracks():
            tracks.append(track)

        assert len(tracks) == 3


async def test_get_library_playlists_delegates_to_library(provider: TidalProvider) -> None:
    """Test get_library_playlists delegates to library manager."""

    async def mock_generator() -> AsyncGenerator[Any]:
        yield Mock(spec=Playlist)

    with patch.object(provider.library, "get_playlists", return_value=mock_generator()):
        playlists = []
        async for playlist in provider.get_library_playlists():
            playlists.append(playlist)

        assert len(playlists) == 1


async def test_library_add_delegates_to_library(provider: TidalProvider) -> None:
    """Test library_add delegates to library manager."""
    with patch.object(provider.library, "add_item", new_callable=AsyncMock) as mock_add:
        mock_add.return_value = True
        item = Mock()

        result = await provider.library_add(item)

        assert result is True
        mock_add.assert_called_with(item)


async def test_library_remove_delegates_to_library(provider: TidalProvider) -> None:
    """Test library_remove delegates to library manager."""
    with patch.object(provider.library, "remove_item", new_callable=AsyncMock) as mock_remove:
        mock_remove.return_value = True

        result = await provider.library_remove("123", MediaType.TRACK)

        assert result is True
        mock_remove.assert_called_with("123", MediaType.TRACK)


async def test_create_playlist_delegates_to_playlists(provider: TidalProvider) -> None:
    """Test create_playlist delegates to playlist manager."""
    with patch.object(provider.playlists, "create", new_callable=AsyncMock) as mock_create:
        mock_create.return_value = Mock(spec=Playlist)

        await provider.create_playlist("New Playlist", media_types={MediaType.TRACK})

        mock_create.assert_called_with("New Playlist")


async def test_add_playlist_tracks_delegates_to_playlists(provider: TidalProvider) -> None:
    """Test add_playlist_tracks delegates to playlist manager."""
    with patch.object(provider.playlists, "add_tracks", new_callable=AsyncMock) as mock_add:
        await provider.add_playlist_tracks("123", ["track1", "track2"])

        mock_add.assert_called_with("123", ["track1", "track2"])


async def test_remove_playlist_tracks_delegates_to_playlists(provider: TidalProvider) -> None:
    """Test remove_playlist_tracks delegates to playlist manager."""
    with patch.object(provider.playlists, "remove_tracks", new_callable=AsyncMock) as mock_remove:
        await provider.remove_playlist_tracks("123", (1, 2, 3))

        mock_remove.assert_called_with("123", (1, 2, 3))


async def test_move_playlist_track_delegates_to_playlists(provider: TidalProvider) -> None:
    """Test move_playlist_track delegates to playlist manager."""
    with patch.object(provider.playlists, "move_track", new_callable=AsyncMock) as mock_move:
        await provider.move_playlist_track("123", 2, 5)

        mock_move.assert_called_with("123", 2, 5)


async def test_move_playlist_tracks_delegates_to_playlists(provider: TidalProvider) -> None:
    """Test move_playlist_tracks delegates to playlist manager."""
    with patch.object(provider.playlists, "move_tracks", new_callable=AsyncMock) as mock_move:
        await provider.move_playlist_tracks("123", [2, 3], 5)

        mock_move.assert_called_with("123", [2, 3], 5)


def test_supported_features_include_playlist_tracks_move() -> None:
    """Test reordering playlist tracks is advertised."""
    assert ProviderFeature.PLAYLIST_TRACKS_MOVE in SUPPORTED_FEATURES


async def test_get_user(provider: TidalProvider) -> None:
    """Test get_user fetches user data."""
    with patch.object(provider.api, "get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"id": "123", "username": "testuser"}

        user = await provider.get_user("123")

        assert user["id"] == "123"
        mock_get.assert_called_with("users/123")


async def test_redirect_cached_id_hit(provider: TidalProvider, mass_mock: Mock) -> None:
    """Test redirect_cached_id returns the cached live id on a cache hit."""
    mass_mock.cache.get = AsyncMock(return_value="live_456")

    result = await provider.redirect_cached_id("stale_123")

    assert result == "live_456"
    mass_mock.cache.get.assert_called_with(
        "stale_123",
        provider=provider.instance_id,
        category=CACHE_CATEGORY_ISRC_MAP,
    )


async def test_redirect_cached_id_miss(provider: TidalProvider, mass_mock: Mock) -> None:
    """Test redirect_cached_id returns the original id on a cache miss."""
    mass_mock.cache.get = AsyncMock(return_value=None)

    result = await provider.redirect_cached_id("stale_123")

    assert result == "stale_123"


async def test_get_collection_original_id(provider: TidalProvider, mass_mock: Mock) -> None:
    """Test the original collection id of a replaced track is read from its own cache category."""
    mass_mock.cache.get = AsyncMock(return_value="stale_123")

    assert await provider.get_collection_original_id("live_456") == "stale_123"
    mass_mock.cache.get.assert_called_with(
        "live_456", provider=provider.instance_id, category=CACHE_CATEGORY_COLLECTION_ORIGINAL_ID
    )

    mass_mock.cache.get = AsyncMock(return_value=None)
    assert await provider.get_collection_original_id("live_456") is None


async def test_note_replaced_track_schedules_healing(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test a REPLACED projection is turned into a cached redirect and a mapping heal."""
    item = {
        "id": "live_456",
        "type": "tracks",
        "meta": {
            "replacement": {"status": "REPLACED", "original": {"id": "stale_123", "type": "tracks"}}
        },
    }

    mass_mock.create_task = Mock(side_effect=lambda coro, **_kw: coro.close())

    with patch.object(provider, "_apply_replacement", new_callable=AsyncMock) as apply_mock:
        provider.note_replaced_track(item)

    mass_mock.create_task.assert_called_once()
    apply_mock.assert_called_once_with("stale_123", "live_456")


async def test_apply_replacement_caches_and_heals(provider: TidalProvider, mass_mock: Mock) -> None:
    """Test _apply_replacement stores the redirect and heals an existing library mapping."""
    lib_track = Mock()
    lib_track.item_id = 42
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=lib_track)

    with patch.object(provider, "_heal_track_mapping", new_callable=AsyncMock) as heal_mock:
        await provider._apply_replacement("stale_123", "live_456")

    assert mass_mock.cache.set.call_args_list == [
        call(
            key="stale_123",
            data="live_456",
            provider=provider.instance_id,
            category=CACHE_CATEGORY_ISRC_MAP,
            persistent=True,
            expiration=TRACK_REDIRECT_EXPIRATION,
        ),
        call(
            key="live_456",
            data="stale_123",
            provider=provider.instance_id,
            category=CACHE_CATEGORY_COLLECTION_ORIGINAL_ID,
            persistent=True,
            expiration=TRACK_REDIRECT_EXPIRATION,
        ),
    ]
    heal_mock.assert_called_once_with(42, "stale_123", "live_456")


async def test_apply_replacement_without_library_track(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test _apply_replacement still caches the redirect when no library track exists."""
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=None)

    with patch.object(provider, "_heal_track_mapping", new_callable=AsyncMock) as heal_mock:
        await provider._apply_replacement("stale_123", "live_456")

    assert mass_mock.cache.set.call_count == 2
    heal_mock.assert_not_called()


@pytest.mark.parametrize(
    "meta",
    [
        {},
        {"replacement": {"status": "ORIGINAL"}},
        {"replacement": {"status": "NOT_REPLACED", "original": {"id": "live_456"}}},
        {"replacement": {"status": "REPLACED", "original": {"id": "live_456"}}},
    ],
    ids=["no-meta", "original", "not-replaced", "replaced-with-same-id"],
)
async def test_note_replaced_track_ignores_non_replacements(
    provider: TidalProvider, mass_mock: Mock, meta: dict[str, Any]
) -> None:
    """Test nothing is scheduled unless the id actually changed."""
    provider.note_replaced_track({"id": "live_456", "type": "tracks", "meta": meta})

    mass_mock.create_task.assert_not_called()


async def test_resolve_live_track_id_cache_hit_different(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test resolve_live_track_id returns the cached id when it is still live."""
    mass_mock.cache.get = AsyncMock(return_value="live_456")

    # The liveness check must bypass the cached provider wrapper, so it is
    # served by the media manager directly; the wrapper must not be touched.
    with (
        patch.object(provider.media, "get_track", new_callable=AsyncMock),
        patch.object(provider, "get_track", new_callable=AsyncMock) as mock_cached,
    ):
        result = await provider.resolve_live_track_id("stale_123")

    assert result == "live_456"
    mock_cached.assert_not_called()


async def test_resolve_live_track_id_cache_hit_dead_reresolves(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test a dead cached id is dropped and re-resolved from the ISRC (double churn)."""
    mass_mock.cache.get = AsyncMock(return_value="dead_456")
    mass_mock.cache.delete = AsyncMock()
    mass_mock.cache.set = AsyncMock()
    lib_track = Mock()
    lib_track.item_id = 1
    lib_track.external_ids = [(ExternalID.ISRC, "US1234567890")]
    lib_track.provider_mappings = []
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=lib_track)
    mass_mock.create_task = Mock(side_effect=lambda coro, **_kw: coro.close())

    with (
        patch.object(
            provider.media,
            "get_track",
            new_callable=AsyncMock,
            side_effect=MediaNotFoundError("gone"),
        ),
        patch.object(provider, "get_track", new_callable=AsyncMock) as mock_cached,
        patch.object(provider.media, "get_track_id_by_isrc", new_callable=AsyncMock) as mock_get,
        patch.object(provider, "_heal_track_mapping", new_callable=AsyncMock),
    ):
        mock_get.return_value = "new_789"

        result = await provider.resolve_live_track_id("stale_123")

    assert result == "new_789"
    mass_mock.cache.delete.assert_called_once()
    # the liveness check must not consult the cached wrapper, which would keep
    # serving a stale track for a dead id
    mock_cached.assert_not_called()


async def test_resolve_live_track_id_cache_hit_same(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test resolve_live_track_id returns None when the cached id equals the input."""
    mass_mock.cache.get = AsyncMock(return_value="123")

    result = await provider.resolve_live_track_id("123")

    assert result is None


async def test_resolve_live_track_id_no_library_item(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test resolve_live_track_id returns None when there is no library item."""
    mass_mock.cache.get = AsyncMock(return_value=None)
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=None)

    result = await provider.resolve_live_track_id("123")

    assert result is None


async def test_resolve_live_track_id_no_isrc(provider: TidalProvider, mass_mock: Mock) -> None:
    """Test resolve_live_track_id returns None when the library item has no ISRC."""
    mass_mock.cache.get = AsyncMock(return_value=None)
    lib_track = Mock()
    lib_track.external_ids = [(ExternalID.BARCODE, "some-id")]
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=lib_track)

    result = await provider.resolve_live_track_id("123")

    assert result is None


async def test_resolve_live_track_id_isrc_lookup_empty(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test resolve_live_track_id returns None when the ISRC lookup returns no data."""
    mass_mock.cache.get = AsyncMock(return_value=None)
    lib_track = Mock()
    lib_track.external_ids = [(ExternalID.ISRC, "US1234567890")]
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=lib_track)

    with patch.object(provider.media, "get_track_id_by_isrc", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = None

        result = await provider.resolve_live_track_id("123")

    assert result is None


async def test_resolve_live_track_id_not_stale(provider: TidalProvider, mass_mock: Mock) -> None:
    """Test resolve_live_track_id returns None when the resolved id equals the input."""
    mass_mock.cache.get = AsyncMock(return_value=None)
    lib_track = Mock()
    lib_track.external_ids = [(ExternalID.ISRC, "US1234567890")]
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=lib_track)

    with patch.object(provider.media, "get_track_id_by_isrc", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = "123"

        result = await provider.resolve_live_track_id("123")

    assert result is None


async def test_resolve_live_track_id_stale_caches_and_schedules_heal(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test resolve_live_track_id returns the live id, caches it, and schedules a heal."""
    mass_mock.cache.get = AsyncMock(return_value=None)
    mass_mock.cache.set = AsyncMock()

    lib_track = Mock()
    lib_track.item_id = 1
    lib_track.external_ids = [(ExternalID.ISRC, "US1234567890")]
    lib_track.provider_mappings = []
    mass_mock.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=lib_track)

    # Discard the scheduled coroutine (avoid "never awaited" warnings) while
    # still recording the call for assertions.
    mass_mock.create_task = Mock(side_effect=lambda coro, **_kw: coro.close())

    with (
        patch.object(provider.media, "get_track_id_by_isrc", new_callable=AsyncMock) as mock_get,
        patch.object(provider, "_heal_track_mapping", new_callable=AsyncMock) as mock_heal,
    ):
        mock_get.return_value = "NEW"

        result = await provider.resolve_live_track_id("123")

    assert result == "NEW"
    mass_mock.cache.set.assert_called_once_with(
        key="123",
        data="NEW",
        provider=provider.instance_id,
        category=CACHE_CATEGORY_ISRC_MAP,
        persistent=True,
        expiration=TRACK_REDIRECT_EXPIRATION,
    )
    mass_mock.create_task.assert_called_once()
    mock_heal.assert_called_once_with(1, "123", "NEW")


async def test_heal_track_mapping_adds_before_removing(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test _heal_track_mapping adds the new mapping before removing the stale one."""
    call_order: list[str] = []

    async def _fake_add(*_args: Any, **_kwargs: Any) -> None:
        call_order.append("add")

    async def _fake_remove(*_args: Any, **_kwargs: Any) -> None:
        call_order.append("remove")

    new_mapping = Mock()
    new_mapping.provider_instance = provider.instance_id

    live_track = Mock()
    live_track.provider_mappings = [new_mapping]

    mass_mock.music.tracks.get_library_item = AsyncMock(return_value=Mock(provider_mappings=[]))
    mass_mock.music.tracks.add_provider_mappings = AsyncMock(side_effect=_fake_add)
    mass_mock.music.tracks.remove_provider_mapping = AsyncMock(side_effect=_fake_remove)

    with patch.object(provider, "get_track", new_callable=AsyncMock) as mock_get_track:
        mock_get_track.return_value = live_track

        await provider._heal_track_mapping(1, "stale_123", "NEW")

    assert call_order == ["add", "remove"]
    mass_mock.music.tracks.add_provider_mappings.assert_called_once_with(1, [new_mapping])
    mass_mock.music.tracks.remove_provider_mapping.assert_called_once_with(
        1, provider.instance_id, "stale_123"
    )


async def test_heal_track_mapping_no_matching_mapping_does_nothing(
    provider: TidalProvider, mass_mock: Mock
) -> None:
    """Test _heal_track_mapping does nothing when the live track has no matching mapping."""
    other_mapping = Mock()
    other_mapping.provider_instance = "some_other_instance"

    live_track = Mock()
    live_track.provider_mappings = [other_mapping]

    mass_mock.music.tracks.add_provider_mappings = AsyncMock()
    mass_mock.music.tracks.remove_provider_mapping = AsyncMock()

    with patch.object(provider, "get_track", new_callable=AsyncMock) as mock_get_track:
        mock_get_track.return_value = live_track

        await provider._heal_track_mapping(1, "stale_123", "NEW")

    mass_mock.music.tracks.add_provider_mappings.assert_not_called()
    mass_mock.music.tracks.remove_provider_mapping.assert_not_called()


async def test_heal_track_mapping_swallows_errors(provider: TidalProvider) -> None:
    """Test _heal_track_mapping swallows expected errors without raising."""
    with patch.object(provider, "get_track", new_callable=AsyncMock) as mock_get_track:
        mock_get_track.side_effect = MediaNotFoundError("Track not found")

        # Should not raise.
        await provider._heal_track_mapping(1, "stale_123", "NEW")


@pytest.fixture
def track_mock() -> Mock:
    """Return a mock track with a duration, for on_played tests."""
    track = Mock(spec=Track)
    track.duration = 200
    return track


def _capture_create_task(provider: TidalProvider) -> list[Any]:
    """Replace mass.create_task with one that captures the coroutine instead of running it."""
    captured: list[Any] = []
    provider.mass.create_task = captured.append  # type: ignore[method-assign,assignment]
    return captured


async def test_on_played_ignores_non_track_media_type(provider: TidalProvider) -> None:
    """Test on_played schedules nothing for a non-TRACK media type."""
    captured = _capture_create_task(provider)

    await provider.on_played(
        media_type=MediaType.ALBUM,
        prov_item_id="123",
        fully_played=True,
        position=200,
        media_item=Mock(spec=Album),
        is_playing=False,
    )

    assert captured == []


async def test_on_played_ignores_progress_pings(provider: TidalProvider, track_mock: Mock) -> None:
    """Test on_played schedules nothing for the periodic is_playing=True progress pings."""
    captured = _capture_create_task(provider)

    await provider.on_played(
        media_type=MediaType.TRACK,
        prov_item_id="123",
        fully_played=False,
        position=30,
        media_item=track_mock,
        is_playing=True,
    )

    assert captured == []


async def test_on_played_ignores_non_track_media_item(provider: TidalProvider) -> None:
    """Test the isinstance guard: a non-Track media_item is never reported."""
    captured = _capture_create_task(provider)

    await provider.on_played(
        media_type=MediaType.TRACK,
        prov_item_id="123",
        fully_played=True,
        position=200,
        media_item=Mock(spec=Album),
        is_playing=False,
    )

    assert captured == []


async def test_on_played_schedules_report_for_terminal_calls(
    provider: TidalProvider, track_mock: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a terminal TRACK call schedules report_played with matching positional args."""
    report_played_mock = AsyncMock()
    monkeypatch.setattr(provider.play_reporting, "report_played", report_played_mock)
    captured = _capture_create_task(provider)

    await provider.on_played(
        media_type=MediaType.TRACK,
        prov_item_id="123",
        fully_played=True,
        position=195,
        media_item=track_mock,
        is_playing=False,
    )

    assert len(captured) == 1
    await captured[0]
    report_played_mock.assert_awaited_once_with("123", 200, 195, True)


async def test_on_played_schedules_report_for_stop_or_skip_too(
    provider: TidalProvider, track_mock: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a stop/skip still reaches report_played, which decides itself whether to send."""
    report_played_mock = AsyncMock()
    monkeypatch.setattr(provider.play_reporting, "report_played", report_played_mock)
    captured = _capture_create_task(provider)

    await provider.on_played(
        media_type=MediaType.TRACK,
        prov_item_id="123",
        fully_played=False,
        position=30,
        media_item=track_mock,
        is_playing=False,
    )

    assert len(captured) == 1
    await captured[0]
    report_played_mock.assert_awaited_once_with("123", 200, 30, False)


def _set_dolby_atmos(
    provider: TidalProvider, enabled: bool, record: dict[str, bool | None]
) -> None:
    """Set the Dolby Atmos setting of a provider and what its last start recorded of it."""
    cast("Mock", provider.config).get_value.side_effect = {CONF_DOLBY_ATMOS: enabled}.get
    provider.mass.config.set(
        f"providers/{provider.instance_id}",
        {"instance_id": provider.instance_id, "setup_data": {**_SETUP_VALUES, **record}},
    )
