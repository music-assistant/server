"""Test Qobuz provider parse methods."""

from copy import deepcopy
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp import client_exceptions
from music_assistant_models.enums import (
    AlbumType,
    ExternalID,
    ImageType,
    MediaType,
    ProviderFeature,
)
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import Album, Artist, Playlist, Track

from music_assistant.constants import VARIOUS_ARTISTS_MBID, VARIOUS_ARTISTS_NAME
from music_assistant.mass import MusicAssistant
from music_assistant.providers.qobuz import SUPPORTED_FEATURES, VARIOUS_ARTISTS_ID, QobuzProvider
from tests.common import wait_for_cache_writes

# ---------------------------------------------------------------------------
# Module-level fixture data — API response shapes.
# These are treated as read-only constants. Every test that mutates data
# must use deepcopy() before modifying.
# TRACK_OBJ inlines its album dict to avoid a shared mutable reference.
# ---------------------------------------------------------------------------
ARTIST_OBJ: dict[str, Any] = {
    "id": 123456,
    "name": "Test Artist",
    "image": {"large": "https://static.qobuz.com/images/artist/large.jpg"},
    "biography": {"content": "A test biography"},
}

ALBUM_OBJ: dict[str, Any] = {
    "id": 789012,
    "title": "Test Album",
    "version": "",
    "artist": {"id": 123456, "name": "Test Artist"},
    "streamable": True,
    "displayable": True,
    "maximum_sampling_rate": 96,
    "maximum_bit_depth": 24,
    "upc": "1234567890123",
    "genre": {"name": "Rock"},
    "label": {"name": "Test Label"},
    "image": {"large": "https://static.qobuz.com/images/album/large.jpg"},
    "released_at": 1625097600,  # Jul 1 2021 UTC — yields year 2021 in any timezone
    "copyright": "(c) Test",
    "product_type": "album",
}

TRACK_OBJ: dict[str, Any] = {
    "id": 345678,
    "title": "Test Track",
    "version": "",
    "duration": 240,
    "streamable": True,
    "displayable": True,
    "maximum_sampling_rate": 96,
    "maximum_bit_depth": 24,
    "isrc": "USRC17607839",
    "performer": {"id": 123456, "name": "Test Artist"},
    "performers": "Test Artist, MainArtist - Someone Else, Producer",
    "media_number": 1,
    "track_number": 3,
    "album": {
        "id": 789012,
        "title": "Test Album",
        "version": "",
        "artist": {"id": 123456, "name": "Test Artist"},
        "streamable": True,
        "displayable": True,
        "maximum_sampling_rate": 96,
        "maximum_bit_depth": 24,
        "upc": "1234567890123",
        "genre": {"name": "Rock"},
        "label": {"name": "Test Label"},
        "image": {"large": "https://static.qobuz.com/images/album/large.jpg"},
        "released_at": 1625097600,
        "copyright": "(c) Test",
        "product_type": "album",
    },
    "copyright": "(c) Test",
}

PLAYLIST_OBJ: dict[str, Any] = {
    "id": 111222,
    "name": "Test Playlist",
    "owner": {"id": 123, "name": "Test User"},
    "is_collaborative": False,
    "images300": ["https://static.qobuz.com/images/playlist/300.jpg"],
}

# Releases as artist/get lists them for an artist: with their size, but without a type
LISTED_RELEASE_OBJ: dict[str, Any] = {
    "version": None,
    "artist": {"id": 1454496, "name": "Khruangbin"},
    "streamable": True,
    "displayable": True,
    "maximum_sampling_rate": 44.1,
    "maximum_bit_depth": 16,
    "media_count": 1,
}
LISTED_SINGLE_OBJ: dict[str, Any] = {
    **LISTED_RELEASE_OBJ,
    "id": "d1wck8cs8pbqc",
    "title": "White Gloves",
    "tracks_count": 1,
    "duration": 218,
}
LISTED_EP_OBJ: dict[str, Any] = {
    **LISTED_RELEASE_OBJ,
    "id": "weh7s8nxhp3pa",
    "title": "Texas Sun",
    "tracks_count": 4,
    "duration": 1255,
}
LISTED_ALBUM_OBJ: dict[str, Any] = {
    **LISTED_RELEASE_OBJ,
    "id": "ungp9hxxttvqb",
    "title": "The Universe Smiles Upon You",
    "tracks_count": 10,
    "duration": 2380,
}
LISTED_LONG_TRACK_OBJ: dict[str, Any] = {
    **LISTED_RELEASE_OBJ,
    "id": "h4ckpbwcp3rjb",
    "title": "Late Night Tales: Khruangbin ",
    "version": "Continuous Mix",
    "tracks_count": 1,
    "duration": 4066,
}

VARIOUS_ARTISTS_OBJ: dict[str, Any] = {
    "id": VARIOUS_ARTISTS_ID,
    "name": "Various Artists",
    "image": {"large": "https://static.qobuz.com/images/various/large.jpg"},
}


@pytest.fixture
def mock_provider() -> QobuzProvider:
    """Create a real QobuzProvider with mocked dependencies."""
    mass = Mock()
    mass.metadata.locale = "en_US"
    manifest = Mock()
    manifest.domain = "qobuz"
    config = Mock()
    config.instance_id = "qobuz_test"
    config.name = "Qobuz Test"
    config.enabled = True
    config.get_value.side_effect = lambda key, default=None: {
        "quality": "27",
        "log_level": "GLOBAL",
    }.get(key, default)
    provider = QobuzProvider(mass, manifest, config, SUPPORTED_FEATURES)
    provider._user_auth_info = {"user": {"id": 123}}
    return provider


@pytest.fixture
async def cached_provider(
    mock_provider: QobuzProvider, mass_minimal: MusicAssistant
) -> QobuzProvider:
    """Return the QobuzProvider, backed by a real cache."""
    await mass_minimal.cache._setup_database()
    mock_provider.mass = mass_minimal
    return mock_provider


class TestParseArtist:
    """Test _parse_artist method."""

    def test_parse_artist_basic(self, mock_provider: QobuzProvider) -> None:
        """Test parsing a basic artist object including biography and image."""
        result = mock_provider._parse_artist(deepcopy(ARTIST_OBJ))

        assert isinstance(result, Artist)
        assert result.item_id == "123456"
        assert result.name == "Test Artist"
        assert result.provider == "qobuz_test"
        assert len(result.provider_mappings) == 1
        mapping = next(iter(result.provider_mappings))
        assert mapping.item_id == "123456"
        assert mapping.provider_instance == "qobuz_test"
        # biography
        assert result.metadata.description == "A test biography"
        # image
        assert result.metadata.images is not None
        assert len(result.metadata.images) == 1
        assert result.metadata.images[0].type == ImageType.THUMB
        assert result.metadata.images[0].path == "https://static.qobuz.com/images/artist/large.jpg"

    def test_parse_various_artists(self, mock_provider: QobuzProvider) -> None:
        """Test parsing 'Various Artists' artist object - should set special MBID."""
        result = mock_provider._parse_artist(deepcopy(VARIOUS_ARTISTS_OBJ))

        assert result.item_id == VARIOUS_ARTISTS_ID
        assert result.name == VARIOUS_ARTISTS_NAME
        assert result.mbid == VARIOUS_ARTISTS_MBID

    def test_parse_artist_minimal(self, mock_provider: QobuzProvider) -> None:
        """Test parsing artist with minimal fields."""
        minimal_artist = {
            "id": 999,
            "name": "Minimal Artist",
        }
        result = mock_provider._parse_artist(minimal_artist)

        assert result.item_id == "999"
        assert result.name == "Minimal Artist"
        assert result.metadata.description is None
        assert result.metadata.images is None or len(result.metadata.images) == 0

    def test_parse_artist_strips_name(self, mock_provider: QobuzProvider) -> None:
        """Test surrounding spaces in the artist name are removed."""
        result = mock_provider._parse_artist({"id": 999, "name": "Oasis "})

        assert result.name == "Oasis"

    def test_parse_artist_missing_optional_image(self, mock_provider: QobuzProvider) -> None:
        """Test parsing artist without image."""
        artist_no_img = {
            "id": 555,
            "name": "No Image Artist",
            "biography": {"content": "Some bio"},
        }
        result = mock_provider._parse_artist(artist_no_img)

        assert result.name == "No Image Artist"
        assert result.metadata.images is None or len(result.metadata.images) == 0

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("A review. &copy Test Writer /TiVo", "A review. © Test Writer /TiVo"),
            ("A review of R&B music.", "A review of R&B music."),
            (None, None),
        ],
    )
    def test_parse_artist_biography_entities(
        self, mock_provider: QobuzProvider, raw: str | None, expected: str | None
    ) -> None:
        """Test HTML entities in the artist biography are decoded."""
        artist_obj = {**deepcopy(ARTIST_OBJ), "biography": {"content": raw, "language": "en"}}

        result = mock_provider._parse_artist(artist_obj)

        assert result.metadata.description == expected
        assert result.metadata.description_language == "en"


class TestParseAlbum:
    """Test _parse_album method."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("A review. &copy Test Writer /TiVo", "A review. © Test Writer /TiVo"),
            ("A review of R&B music.", "A review of R&B music."),
        ],
    )
    async def test_parse_album_description_entities(
        self, mock_provider: QobuzProvider, raw: str, expected: str
    ) -> None:
        """Test HTML entities in the album description are decoded."""
        album_obj = {**deepcopy(ALBUM_OBJ), "description": raw}

        result = await mock_provider._parse_album(album_obj)

        assert result.metadata.description == expected

    async def test_parse_album_basic(self, mock_provider: QobuzProvider) -> None:
        """Test parsing a basic album object including metadata fields."""
        result = await mock_provider._parse_album(deepcopy(ALBUM_OBJ))

        assert isinstance(result, Album)
        assert result.item_id == "789012"
        assert result.name == "Test Album"
        assert result.version == ""
        assert result.provider == "qobuz_test"
        assert result.year == 2021
        assert len(result.provider_mappings) == 1
        mapping = next(iter(result.provider_mappings))
        assert mapping.available is True
        # artist
        assert len(result.artists) == 1
        assert result.artists[0].name == "Test Artist"
        # UPC
        external_ids = list(result.external_ids)
        assert any(ext_id[1] == "1234567890123" for ext_id in external_ids)
        # genre
        assert result.metadata.genres is not None
        assert "Rock" in result.metadata.genres
        # label
        assert result.metadata.label == "Test Label"
        # image
        assert result.metadata.images is not None
        assert len(result.metadata.images) == 1
        assert result.metadata.images[0].path == "https://static.qobuz.com/images/album/large.jpg"
        # copyright
        assert result.metadata.copyright == "(c) Test"
        # album type
        assert result.album_type == AlbumType.ALBUM

    async def test_parse_album_sample_rate_is_int(self, mock_provider: QobuzProvider) -> None:
        """Test a 44.1 kHz album gets an integer sample rate."""
        album_obj = deepcopy(ALBUM_OBJ)
        album_obj["maximum_sampling_rate"] = 44.1

        result = await mock_provider._parse_album(album_obj)

        sample_rate = next(iter(result.provider_mappings)).audio_format.sample_rate
        assert type(sample_rate) is int
        assert sample_rate == 44100

    @pytest.mark.parametrize(
        ("product_type", "expected"),
        [
            ("album", AlbumType.ALBUM),
            ("single", AlbumType.SINGLE),
            ("compilation", AlbumType.COMPILATION),
        ],
    )
    async def test_parse_album_type(
        self, mock_provider: QobuzProvider, product_type: str, expected: AlbumType
    ) -> None:
        """Test parsing album with different product_type values."""
        album = deepcopy(ALBUM_OBJ)
        album["product_type"] = product_type

        result = await mock_provider._parse_album(album)

        assert result.album_type == expected

    async def test_parse_album_missing_upc(self, mock_provider: QobuzProvider) -> None:
        """Test parsing album without UPC doesn't raise KeyError."""
        album_no_upc = deepcopy(ALBUM_OBJ)
        del album_no_upc["upc"]

        result = await mock_provider._parse_album(album_no_upc)

        assert isinstance(result, Album)
        assert result.item_id == "789012"

    async def test_parse_album_minimal(self, mock_provider: QobuzProvider) -> None:
        """Test parsing album with minimal fields."""
        minimal_album = {
            "id": 1,
            "title": "Minimal Album",
            "version": "",
            "artist": {"id": 1, "name": "Artist"},
            "streamable": True,
            "displayable": True,
            "maximum_sampling_rate": 96,
            "maximum_bit_depth": 24,
        }
        result = await mock_provider._parse_album(minimal_album)

        assert result.item_id == "1"
        assert result.name == "Minimal Album"
        assert result.year is None
        assert result.metadata.genres is None or len(result.metadata.genres) == 0

    async def test_parse_album_explicit_flag(self, mock_provider: QobuzProvider) -> None:
        """Test parsing album with parental_warning sets explicit flag."""
        album = deepcopy(ALBUM_OBJ)
        album["parental_warning"] = True

        result = await mock_provider._parse_album(album)

        assert result.metadata.explicit is True

    async def test_parse_album_placeholder_image_filtered(
        self, mock_provider: QobuzProvider
    ) -> None:
        """Test that Qobuz placeholder image hash is filtered out."""
        album = deepcopy(ALBUM_OBJ)
        album["image"] = {
            "large": "https://static.qobuz.com/images/2a96cbd8b46e442fc41c2b86b821562f/large.jpg"
        }

        result = await mock_provider._parse_album(album)

        # Placeholder image should be filtered — no images on album itself
        # (may still get artist image via fallback, but the placeholder URL should not appear)
        for img in result.metadata.images or []:
            assert "2a96cbd8b46e442fc41c2b86b821562f" not in img.path


class TestParseTrack:
    """Test _parse_track method."""

    async def test_parse_track_basic(self, mock_provider: QobuzProvider) -> None:
        """Test parsing a basic track object with all standard fields."""
        result = await mock_provider._parse_track(deepcopy(TRACK_OBJ))

        assert isinstance(result, Track)
        assert result.item_id == "345678"
        assert result.name == "Test Track"
        assert result.duration == 240
        assert result.provider == "qobuz_test"
        assert result.track_number == 3
        assert result.disc_number == 1
        # performer artist
        assert len(result.artists) == 1
        assert result.artists[0].name == "Test Artist"
        # ISRC
        external_ids = list(result.external_ids)
        assert any(ext_id[1] == "USRC17607839" for ext_id in external_ids)
        # album
        assert result.album is not None
        assert result.album.name == "Test Album"
        # copyright
        assert result.metadata.copyright == "(c) Test"
        # performers metadata
        assert result.metadata.performers is not None
        assert len(result.metadata.performers) > 0
        # image
        assert result.metadata.images is not None
        assert len(result.metadata.images) == 1

    async def test_parse_track_sample_rate_is_int(self, mock_provider: QobuzProvider) -> None:
        """Test a 44.1 kHz track gets an integer sample rate, as playlist files store it."""
        track_obj = deepcopy(TRACK_OBJ)
        track_obj["maximum_sampling_rate"] = 44.1

        result = await mock_provider._parse_track(track_obj)

        sample_rate = next(iter(result.provider_mappings)).audio_format.sample_rate
        assert type(sample_rate) is int
        assert sample_rate == 44100

    async def test_parse_track_performer_various_artists(
        self, mock_provider: QobuzProvider
    ) -> None:
        """Test parsing track with Various Artists performer is filtered."""
        track_with_various = deepcopy(TRACK_OBJ)
        track_with_various["performer"] = {
            "id": int(VARIOUS_ARTISTS_ID),
            "name": "Various Artists",
        }
        result = await mock_provider._parse_track(track_with_various)

        # Should not add Various Artists from performer
        assert len(result.artists) == 1
        assert result.artists[0].name == "Test Artist"

    async def test_parse_track_album_artist_various_artists(
        self, mock_provider: QobuzProvider
    ) -> None:
        """Test parsing track with Various Artists from album.artist is filtered."""
        track_with_various = deepcopy(TRACK_OBJ)
        track_with_various["performer"] = None
        album_copy = deepcopy(ALBUM_OBJ)
        album_copy["artist"] = {
            "id": int(VARIOUS_ARTISTS_ID),
            "name": "Various Artists",
        }
        track_with_various["album"] = album_copy

        result = await mock_provider._parse_track(track_with_various)

        # Should not add Various Artists from album.artist
        assert all(artist.name != "Various Artists" for artist in result.artists)
        # Guard against vacuous truth on empty list
        assert len(result.artists) > 0

    async def test_parse_track_minimal(self, mock_provider: QobuzProvider) -> None:
        """Test parsing track with minimal fields."""
        minimal_track = {
            "id": 1,
            "title": "Minimal Track",
            "version": "",
            "duration": 180,
            "streamable": True,
            "displayable": True,
            "maximum_sampling_rate": 96,
            "maximum_bit_depth": 24,
            "performers": "Unknown Artist, MainArtist",
        }
        result = await mock_provider._parse_track(minimal_track)

        assert result.item_id == "1"
        assert result.name == "Minimal Track"
        assert result.duration == 180

    async def test_parse_track_missing_performer_key(self, mock_provider: QobuzProvider) -> None:
        """Test parsing track without performer key."""
        track_no_performer = deepcopy(TRACK_OBJ)
        del track_no_performer["performer"]

        result = await mock_provider._parse_track(track_no_performer)

        assert isinstance(result, Track)
        assert result.item_id == "345678"

    async def test_parse_track_no_artists_uses_performers_string(
        self, mock_provider: QobuzProvider
    ) -> None:
        """Test parsing track falls back to performers string when no artist found."""
        track_no_artist = {
            "id": 2,
            "title": "Track with Performers String",
            "version": "",
            "duration": 200,
            "streamable": True,
            "displayable": True,
            "maximum_sampling_rate": 96,
            "maximum_bit_depth": 24,
            "performers": "Unknown Artist, MainArtist - Someone Else, Producer",
            "album": {
                "id": 1,
                "title": "Album",
                "version": "",
                "artist": {"id": 145383, "name": "Various Artists"},
                "streamable": True,
                "displayable": True,
                "maximum_sampling_rate": 96,
                "maximum_bit_depth": 24,
            },
        }
        result = await mock_provider._parse_track(track_no_artist)

        # Should add only artists with "artist" in their role, not producers
        assert len(result.artists) == 1
        assert result.artists[0].name == "Unknown Artist"
        assert result.artists[0].provider == "qobuz_test"

    async def test_parse_track_missing_performers_key(self, mock_provider: QobuzProvider) -> None:
        """
        Test parsing track with no performer, no album artist, and no performers key.

        The performers-string fallback gracefully handles missing key
        via .get("performers", "").
        """
        track = {
            "id": 99,
            "title": "No Performers Track",
            "version": "",
            "duration": 100,
            "streamable": True,
            "displayable": True,
            "maximum_sampling_rate": 96,
            "maximum_bit_depth": 24,
            # no "performer", no "performers", album artist is Various Artists
            "album": {
                "id": 1,
                "title": "VA Album",
                "version": "",
                "artist": {"id": 145383, "name": "Various Artists"},
                "streamable": True,
                "displayable": True,
                "maximum_sampling_rate": 96,
                "maximum_bit_depth": 24,
            },
        }
        result = await mock_provider._parse_track(track)

        assert isinstance(result, Track)
        assert len(result.artists) == 0

    async def test_parse_track_hyphenated_performer(self, mock_provider: QobuzProvider) -> None:
        """Test a hyphenated performer name is kept whole."""
        track = deepcopy(TRACK_OBJ)
        track["performers"] = "Jean-Yves Thibaudet, Piano - Test Artist, MainArtist"

        result = await mock_provider._parse_track(track)

        assert result.metadata.performers == {
            "Jean-Yves Thibaudet, Piano",
            "Test Artist, MainArtist",
        }

    async def test_parse_track_explicit_flag(self, mock_provider: QobuzProvider) -> None:
        """Test parsing track with parental_warning sets explicit flag."""
        track = deepcopy(TRACK_OBJ)
        track["parental_warning"] = True

        result = await mock_provider._parse_track(track)

        assert result.metadata.explicit is True


class TestParsePlaylist:
    """Test _parse_playlist method."""

    def test_parse_playlist_basic(self, mock_provider: QobuzProvider) -> None:
        """Test parsing a basic playlist object."""
        result = mock_provider._parse_playlist(deepcopy(PLAYLIST_OBJ))

        assert isinstance(result, Playlist)
        assert result.item_id == "111222"
        assert result.name == "Test Playlist"
        assert result.owner == "Test User"
        assert result.provider == "qobuz_test"

    @pytest.mark.parametrize(
        ("owner_id", "is_collaborative", "expected_editable"),
        [
            (123, False, True),  # user-owned
            (999, True, True),  # collaborative
            (999, False, False),  # not owned, not collaborative
        ],
    )
    def test_parse_playlist_editable(
        self,
        mock_provider: QobuzProvider,
        owner_id: int,
        is_collaborative: bool,
        expected_editable: bool,
    ) -> None:
        """Test playlist editability based on ownership and collaboration."""
        playlist = deepcopy(PLAYLIST_OBJ)
        owner = cast("dict[str, Any]", playlist["owner"])
        owner["id"] = owner_id
        playlist["is_collaborative"] = is_collaborative

        result = mock_provider._parse_playlist(playlist)

        assert result.is_editable is expected_editable

    def test_parse_playlist_with_image(self, mock_provider: QobuzProvider) -> None:
        """Test parsing playlist with image."""
        result = mock_provider._parse_playlist(deepcopy(PLAYLIST_OBJ))

        assert result.metadata.images is not None
        assert len(result.metadata.images) == 1
        assert result.metadata.images[0].path == "https://static.qobuz.com/images/playlist/300.jpg"

    def test_parse_playlist_minimal(self, mock_provider: QobuzProvider) -> None:
        """Test parsing playlist with minimal fields."""
        minimal_playlist = {
            "id": 1,
            "name": "Minimal Playlist",
            "owner": {"id": 123, "name": "Owner"},
            "is_collaborative": False,
        }
        result = mock_provider._parse_playlist(minimal_playlist)

        assert result.item_id == "1"
        assert result.name == "Minimal Playlist"
        assert result.metadata.images is None or len(result.metadata.images) == 0

    def test_parse_playlist_missing_auth_info(self, mock_provider: QobuzProvider) -> None:
        """Test parsing playlist without auth info raises error."""
        mock_provider._user_auth_info = None

        with pytest.raises(LoginFailed):
            mock_provider._parse_playlist(deepcopy(PLAYLIST_OBJ))


class TestExternalIDLookup:
    """Test external identifier lookup methods."""

    async def test_track_by_isrc(self, mock_provider: QobuzProvider) -> None:
        """A matching search result is hydrated into a full track."""
        search = AsyncMock(
            return_value={"tracks": {"items": [{"id": 345678, "isrc": "US-RC1-76-07839"}]}}
        )
        track = await mock_provider._parse_track(deepcopy(TRACK_OBJ))
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_track = AsyncMock(return_value=track)  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_track_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, "us-rc1-76-07839", ExternalID.ISRC)

        assert result is track
        search.assert_awaited_once_with(
            "catalog/search", query="USRC17607839", type="tracks", limit=25
        )
        mock_provider.get_track.assert_awaited_once_with("345678")

    async def test_track_by_isrc_skips_stale_candidate(self, mock_provider: QobuzProvider) -> None:
        """A disappeared candidate does not prevent a later match from succeeding."""
        search = AsyncMock(
            return_value={
                "tracks": {
                    "items": [
                        {"id": 111111, "isrc": "USRC17607839"},
                        {"id": 345678, "isrc": "USRC17607839"},
                    ]
                }
            }
        )
        track = await mock_provider._parse_track(deepcopy(TRACK_OBJ))
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_track = AsyncMock(  # type: ignore[method-assign]
            side_effect=[MediaNotFoundError("stale candidate"), track]
        )

        lookup: Any = QobuzProvider.get_track_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, "USRC17607839", ExternalID.ISRC)

        assert result is track
        mock_provider.get_track.assert_has_awaits([call("111111"), call("345678")])

    @pytest.mark.parametrize(
        "error",
        [
            RateLimited("rate limited", backoff_time=1),
            ResourceTemporarilyUnavailable("temporarily unavailable"),
            RetriesExhausted("retries exhausted"),
            client_exceptions.ClientError("connection failed"),
            TimeoutError("request timed out"),
            InvalidDataError("invalid response"),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_track_by_isrc_maps_temporary_errors(
        self, mock_provider: QobuzProvider, error: BaseException
    ) -> None:
        """Temporary Qobuz lookup failures are surfaced as provider unavailability."""
        mock_provider._get_data = AsyncMock(side_effect=error)  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_track_by_external_id.__wrapped__  # type: ignore[attr-defined]
        with pytest.raises(ProviderUnavailableError) as exc_info:
            await lookup(mock_provider, "USRC17607839", ExternalID.ISRC)

        assert exc_info.value.__cause__ is error

    async def test_track_by_isrc_rejects_wrong_search_match(
        self, mock_provider: QobuzProvider
    ) -> None:
        """A search result with another ISRC is not accepted."""
        search = AsyncMock(
            return_value={"tracks": {"items": [{"id": 345678, "isrc": "GBUM71029604"}]}}
        )
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_track = AsyncMock()  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_track_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, "USRC17607839", ExternalID.ISRC)

        assert result is None
        mock_provider.get_track.assert_not_awaited()

    async def test_track_by_isrc_rejects_wrong_hydrated_track(
        self, mock_provider: QobuzProvider
    ) -> None:
        """A hydrated track with another ISRC is not accepted."""
        search = AsyncMock(
            return_value={"tracks": {"items": [{"id": 345678, "isrc": "USRC17607839"}]}}
        )
        wrong_track = await mock_provider._parse_track(
            {**deepcopy(TRACK_OBJ), "isrc": "GBUM71029604"}
        )
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_track = AsyncMock(return_value=wrong_track)  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_track_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, "USRC17607839", ExternalID.ISRC)

        assert result is None

    async def test_track_by_isrc_not_found_is_cached(self, cached_provider: QobuzProvider) -> None:
        """An ISRC Qobuz does not have is searched for once, then answered from the cache."""
        search = AsyncMock(return_value={"tracks": {"items": []}})
        cached_provider._get_data = search  # type: ignore[method-assign]
        lookup = cached_provider.get_track_by_external_id

        assert await lookup("USRC17607839", ExternalID.ISRC) is None
        await wait_for_cache_writes(cached_provider.mass)
        assert await lookup("USRC17607839", ExternalID.ISRC) is None

        search.assert_awaited_once()

    @pytest.mark.parametrize(
        ("external_id", "ean13"),
        [
            ("00-88644-50854-71", "0886445085471"),
            ("886445085471", "0886445085471"),
            ("5056564293643", "5056564293643"),
        ],
        ids=["formatted-gtin14", "upc-a", "ean-13"],
    )
    async def test_album_by_barcode(
        self, mock_provider: QobuzProvider, external_id: str, ean13: str
    ) -> None:
        """An album is searched by its 13-digit EAN and the match is hydrated into a full album."""
        search = AsyncMock(return_value={"albums": {"items": [{"id": 789012, "upc": ean13}]}})
        album = await mock_provider._parse_album({**deepcopy(ALBUM_OBJ), "upc": ean13})
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_album = AsyncMock(return_value=album)  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_album_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, external_id, ExternalID.BARCODE)

        assert result is album
        search.assert_awaited_once_with("catalog/search", query=ean13, type="albums", limit=25)
        mock_provider.get_album.assert_awaited_once_with("789012")

    async def test_album_by_barcode_skips_stale_candidate(
        self, mock_provider: QobuzProvider
    ) -> None:
        """A disappeared candidate does not prevent a later album match from succeeding."""
        barcode = "0886445085471"
        search = AsyncMock(
            return_value={
                "albums": {
                    "items": [
                        {"id": 111111, "upc": barcode},
                        {"id": 789012, "upc": barcode},
                    ]
                }
            }
        )
        album = await mock_provider._parse_album({**deepcopy(ALBUM_OBJ), "upc": barcode})
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_album = AsyncMock(  # type: ignore[method-assign]
            side_effect=[MediaNotFoundError("stale candidate"), album]
        )

        lookup: Any = QobuzProvider.get_album_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, barcode, ExternalID.BARCODE)

        assert result is album
        mock_provider.get_album.assert_has_awaits([call("111111"), call("789012")])

    async def test_album_by_barcode_rejects_wrong_search_match(
        self, mock_provider: QobuzProvider
    ) -> None:
        """A search result with another barcode is not accepted."""
        search = AsyncMock(
            return_value={"albums": {"items": [{"id": 789012, "upc": "4006381333931"}]}}
        )
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_album = AsyncMock()  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_album_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, "0886445085471", ExternalID.BARCODE)

        assert result is None
        mock_provider.get_album.assert_not_awaited()

    async def test_album_by_barcode_rejects_wrong_hydrated_album(
        self, mock_provider: QobuzProvider
    ) -> None:
        """A hydrated album with another barcode is not accepted."""
        barcode = "0886445085471"
        search = AsyncMock(return_value={"albums": {"items": [{"id": 789012, "upc": barcode}]}})
        wrong_album = await mock_provider._parse_album(
            {**deepcopy(ALBUM_OBJ), "upc": "4006381333931"}
        )
        mock_provider._get_data = search  # type: ignore[method-assign]
        mock_provider.get_album = AsyncMock(return_value=wrong_album)  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_album_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, barcode, ExternalID.BARCODE)

        assert result is None

    @pytest.mark.parametrize(
        "error",
        [
            RateLimited("rate limited", backoff_time=1),
            ResourceTemporarilyUnavailable("temporarily unavailable"),
            RetriesExhausted("retries exhausted"),
            client_exceptions.ClientError("connection failed"),
            TimeoutError("request timed out"),
            InvalidDataError("invalid response"),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_album_by_barcode_maps_temporary_errors(
        self, mock_provider: QobuzProvider, error: BaseException
    ) -> None:
        """Temporary Qobuz album lookup failures are surfaced as provider unavailability."""
        mock_provider._get_data = AsyncMock(side_effect=error)  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_album_by_external_id.__wrapped__  # type: ignore[attr-defined]
        with pytest.raises(ProviderUnavailableError) as exc_info:
            await lookup(mock_provider, "0886445085471", ExternalID.BARCODE)

        assert exc_info.value.__cause__ is error

    async def test_album_by_barcode_not_found_is_cached(
        self, cached_provider: QobuzProvider
    ) -> None:
        """A barcode Qobuz does not have is searched for once, then answered from the cache."""
        search = AsyncMock(return_value={"albums": {"items": []}})
        cached_provider._get_data = search  # type: ignore[method-assign]
        lookup = cached_provider.get_album_by_external_id

        assert await lookup("0886445085471", ExternalID.BARCODE) is None
        await wait_for_cache_writes(cached_provider.mass)
        assert await lookup("0886445085471", ExternalID.BARCODE) is None

        search.assert_awaited_once()

    @pytest.mark.parametrize(
        ("external_id", "external_id_type"),
        [
            ("invalid-barcode", ExternalID.BARCODE),
            ("USRC17607839", ExternalID.ISRC),
        ],
    )
    async def test_album_by_external_id_rejects_invalid_or_unsupported_ids(
        self,
        mock_provider: QobuzProvider,
        external_id: str,
        external_id_type: ExternalID,
    ) -> None:
        """Invalid and unsupported identifiers do not call the Qobuz API."""
        search = AsyncMock()
        mock_provider._get_data = search  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_album_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, external_id, external_id_type)

        assert result is None
        search.assert_not_awaited()

    @pytest.mark.parametrize(
        ("external_id", "external_id_type"),
        [
            ("invalid-isrc", ExternalID.ISRC),
            ("USRC17607839", ExternalID.BARCODE),
        ],
    )
    async def test_track_by_external_id_rejects_invalid_or_unsupported_ids(
        self,
        mock_provider: QobuzProvider,
        external_id: str,
        external_id_type: ExternalID,
    ) -> None:
        """Invalid and unsupported identifiers do not call the Qobuz API."""
        search = AsyncMock()
        mock_provider._get_data = search  # type: ignore[method-assign]

        lookup: Any = QobuzProvider.get_track_by_external_id.__wrapped__  # type: ignore[attr-defined]
        result = await lookup(mock_provider, external_id, external_id_type)

        assert result is None
        search.assert_not_awaited()

    def test_lookup_features_are_advertised(self) -> None:
        """Qobuz advertises the implemented track and album identifier lookups."""
        assert ProviderFeature.TRACK_BY_EXTERNAL_ID in SUPPORTED_FEATURES
        assert ProviderFeature.ALBUM_BY_EXTERNAL_ID in SUPPORTED_FEATURES
        assert ProviderFeature.ARTIST_BY_EXTERNAL_ID not in SUPPORTED_FEATURES


class TestGetAllItems:
    """Test _get_all_items paging."""

    async def test_capped_pages_return_every_item_once(self, mock_provider: QobuzProvider) -> None:
        """Test every item is returned exactly once when Qobuz caps the page size."""
        items = [{"id": idx} for idx in range(5)]

        async def get_data(_endpoint: str, **kwargs: Any) -> dict[str, Any]:
            offset = kwargs["offset"]
            return {"tracks": {"items": items[offset : offset + 2], "total": len(items)}}

        mock_provider._get_data = AsyncMock(side_effect=get_data)  # type: ignore[method-assign]

        result = await mock_provider._get_all_items("favorite/getUserFavorites")

        assert result == items
        assert [c.kwargs["offset"] for c in mock_provider._get_data.await_args_list] == [0, 2, 4]


class TestArtistAlbums:
    """Test the release types in the albums listing of an artist."""

    @pytest.mark.parametrize(
        ("album_obj", "expected"),
        [
            pytest.param(LISTED_SINGLE_OBJ, AlbumType.SINGLE, id="single"),
            pytest.param(LISTED_EP_OBJ, AlbumType.EP, id="ep"),
            pytest.param(LISTED_ALBUM_OBJ, AlbumType.UNKNOWN, id="album"),
            pytest.param(LISTED_LONG_TRACK_OBJ, AlbumType.UNKNOWN, id="long_single_track"),
            pytest.param(
                {**LISTED_SINGLE_OBJ, "tracks_count": 3, "duration": 1799},
                AlbumType.SINGLE,
                id="largest_single",
            ),
            pytest.param(
                {**LISTED_EP_OBJ, "tracks_count": 6, "duration": 1799},
                AlbumType.EP,
                id="largest_ep",
            ),
            pytest.param(
                {**LISTED_EP_OBJ, "tracks_count": 7}, AlbumType.UNKNOWN, id="too_many_tracks"
            ),
            pytest.param({**LISTED_EP_OBJ, "duration": 1800}, AlbumType.UNKNOWN, id="too_long"),
            pytest.param(
                {**LISTED_SINGLE_OBJ, "duration": None}, AlbumType.UNKNOWN, id="no_duration"
            ),
            pytest.param(
                {**LISTED_SINGLE_OBJ, "product_type": "album"}, AlbumType.ALBUM, id="typed_album"
            ),
            pytest.param(
                {**LISTED_EP_OBJ, "release_type": "single"}, AlbumType.SINGLE, id="typed_single"
            ),
            pytest.param(
                {**LISTED_SINGLE_OBJ, "release_type": "other"}, AlbumType.UNKNOWN, id="typed_other"
            ),
            pytest.param(
                {**LISTED_SINGLE_OBJ, "version": "Live at Stubb's"}, AlbumType.LIVE, id="live"
            ),
        ],
    )
    async def test_release_type(
        self, mock_provider: QobuzProvider, album_obj: dict[str, Any], expected: AlbumType
    ) -> None:
        """Test a short release without a type of its own is listed as a single or EP."""
        mock_provider._get_data = AsyncMock(  # type: ignore[method-assign]
            return_value={"albums": {"items": [deepcopy(album_obj)]}}
        )
        get_albums: Any = QobuzProvider.get_artist_albums.__wrapped__  # type: ignore[attr-defined]

        albums = await get_albums(mock_provider, "1454496")

        assert [(album.item_id, album.album_type) for album in albums] == [
            (album_obj["id"], expected)
        ]
        mock_provider._get_data.assert_awaited_once()

    async def test_library_albums_keep_unknown_type(self, mock_provider: QobuzProvider) -> None:
        """Test an estimated type is not handed to the library sync."""
        mock_provider._get_data = AsyncMock(  # type: ignore[method-assign]
            return_value={"albums": {"items": [deepcopy(LISTED_SINGLE_OBJ)], "total": 1}}
        )

        albums = [album async for album in mock_provider.get_library_albums()]

        assert [album.album_type for album in albums] == [AlbumType.UNKNOWN]


class TestArtistIdGuard:
    """Test artists whose id is their name are never sent to the API."""

    async def test_get_artist_name_id(self, mock_provider: QobuzProvider) -> None:
        """Test get_artist raises without a request for a name id."""
        mock_provider._get_data = AsyncMock()  # type: ignore[method-assign]
        get_artist: Any = QobuzProvider.get_artist.__wrapped__  # type: ignore[attr-defined]

        with pytest.raises(MediaNotFoundError):
            await get_artist(mock_provider, "Unknown Artist")

        mock_provider._get_data.assert_not_awaited()

    async def test_get_artist_albums_and_toptracks_name_id(
        self, mock_provider: QobuzProvider
    ) -> None:
        """Test artist albums and top tracks are empty without a request for a name id."""
        mock_provider._get_data = AsyncMock()  # type: ignore[method-assign]
        get_albums: Any = QobuzProvider.get_artist_albums.__wrapped__  # type: ignore[attr-defined]
        get_toptracks: Any = QobuzProvider.get_artist_toptracks.__wrapped__  # type: ignore[attr-defined]

        assert await get_albums(mock_provider, "Unknown Artist") == []
        assert await get_toptracks(mock_provider, "Unknown Artist") == []

        mock_provider._get_data.assert_not_awaited()

    async def test_library_add_remove_name_id(self, mock_provider: QobuzProvider) -> None:
        """Test library add and remove skip an artist with a name id."""
        mock_provider._get_data = AsyncMock()  # type: ignore[method-assign]
        artist = Artist(
            item_id="Unknown Artist",
            provider="qobuz_test",
            name="Unknown Artist",
            provider_mappings=set(),
        )

        assert await mock_provider.library_add(artist) is False
        assert await mock_provider.library_remove("Unknown Artist", MediaType.ARTIST) is False

        mock_provider._get_data.assert_not_awaited()

    @pytest.mark.parametrize(
        ("media_item", "id_param"),
        [
            (Artist, "artist_ids"),
            (Album, "album_ids"),
            (Track, "track_ids"),
        ],
    )
    async def test_library_add_remove_id_param(
        self,
        mock_provider: QobuzProvider,
        media_item: type[Artist | Album | Track],
        id_param: str,
    ) -> None:
        """Test library add and remove send the id in the parameter Qobuz expects."""
        mock_provider._get_data = AsyncMock(return_value={})  # type: ignore[method-assign]
        item = media_item(
            item_id="123456",
            provider="qobuz_test",
            name="Test Item",
            provider_mappings=set(),
        )

        assert await mock_provider.library_add(item) is True
        assert await mock_provider.library_remove("123456", item.media_type) is True

        assert mock_provider._get_data.await_args_list == [
            call("favorite/create", **{id_param: "123456"}),
            call("favorite/delete", **{id_param: "123456"}),
        ]
