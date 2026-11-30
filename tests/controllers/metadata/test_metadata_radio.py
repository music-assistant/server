"""Tests for the RadioArtworkMixin helpers on MetaDataController."""

from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    ContentType,
    ExternalID,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    MediaItemMetadata,
    Radio,
    Track,
)
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.metadata import MetaDataController
from music_assistant.controllers.metadata.constants import (
    CACHE_EXPIRATION_RADIO_ARTWORK,
    CACHE_EXPIRATION_RADIO_ARTWORK_MISS,
)
from music_assistant.providers.musicbrainz import MusicBrainzReleaseGroup
from music_assistant.providers.musicbrainz.models import MusicBrainzArtist


def _artist(name: str) -> Artist | ItemMapping:
    """Build a minimal artist ItemMapping with the given name."""
    return ItemMapping(item_id=name, provider="library", name=name)


def _release_group(title: str, primary_type: str | None = None) -> MusicBrainzReleaseGroup:
    """Build a minimal release group with the given title and type."""
    return MusicBrainzReleaseGroup(id=title, title=title, primary_type=primary_type)


def _controller() -> MetaDataController:
    """Create a bare MetaDataController without running __init__."""
    return MetaDataController.__new__(MetaDataController)


def _thumb() -> MediaItemImage:
    """Build a thumb a metadata provider found online."""
    return MediaItemImage(
        type=ImageType.THUMB,
        path="http://images/thumb.jpg",
        provider="working",
        remotely_accessible=True,
    )


def _providers(feature: ProviderFeature, lookup: str) -> tuple[MagicMock, MagicMock]:
    """
    Build two metadata providers: one that ran out of retries, and one that finds a thumb.

    :param feature: The metadata feature both providers support.
    :param lookup: Name of the provider method the feature is served by.
    """
    failing = MagicMock(supported_features={feature}, priority=1)
    setattr(failing, lookup, AsyncMock(side_effect=RetriesExhausted("gave up")))
    working = MagicMock(supported_features={feature}, priority=2)
    working.name = "Working"
    setattr(
        working,
        lookup,
        AsyncMock(return_value=MediaItemMetadata(images=UniqueList([_thumb()]))),
    )
    return failing, working


def _streamdetails() -> StreamDetails:
    """Build minimal radio streamdetails bound to queue q1."""
    return StreamDetails(
        provider="radio_prov",
        item_id="1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HTTP,
        path="http://stream",
        queue_id="q1",
    )


def _image(path: str, image_type: ImageType = ImageType.THUMB) -> MediaItemImage:
    """Build an image of the given type."""
    return MediaItemImage(type=image_type, path=path, provider="fs", remotely_accessible=True)


def _metadata(path: str) -> MediaItemMetadata:
    """Build metadata holding a single thumb at the given path."""
    return MediaItemMetadata(images=UniqueList([_image(path)]))


def _album_ref() -> ItemMapping:
    """Build a reference to the library album Kind of Blue, without an image."""
    return ItemMapping(
        media_type=MediaType.ALBUM, item_id="2", provider="library", name="Kind of Blue"
    )


def _library_album(images: list[MediaItemImage]) -> Album:
    """Build the library album Kind of Blue with the given images."""
    return Album(
        item_id="2",
        provider="library",
        name="Kind of Blue",
        provider_mappings=set(),
        metadata=MediaItemMetadata(images=UniqueList(images)),
    )


def _library_artist(name: str, images: list[MediaItemImage]) -> Artist:
    """Build a library artist with the given images."""
    return Artist(
        item_id=name,
        provider="library",
        name=name,
        provider_mappings=set(),
        metadata=MediaItemMetadata(images=UniqueList(images)),
    )


def _library_track(
    name: str = "So What",
    album: ItemMapping | None = None,
    artists: list[Artist | ItemMapping] | None = None,
    images: list[MediaItemImage] | None = None,
) -> Track:
    """Build a library track with the given album, artists and images."""
    return Track(
        item_id=name,
        provider="library",
        name=name,
        provider_mappings=set(),
        album=album,
        artists=UniqueList(artists or []),
        metadata=MediaItemMetadata(images=UniqueList(images or [])),
    )


def _mock_mass(ctrl: MetaDataController) -> MagicMock:
    """Return the mocked server of a controller built by these tests."""
    return cast("MagicMock", ctrl.mass)


MILES_DAVIS = MusicBrainzArtist(
    id="561d854a-6a28-4aa7-8c99-323e6ce46c2a", name="Miles Davis", sort_name="Davis, Miles"
)


class TestNormalizeRadioArtistName:
    """`normalize_radio_artist_name` flips "Last, First" while sparing edge cases."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Squier, Billy", "Billy Squier"),
            ("Beatles, The", "The Beatles"),
            ("Billy Joel", "Billy Joel"),
            ("Billy_Squier", "Billy Squier"),
            ("Lipps, Inc.", "Lipps, Inc."),
            ("Portugal, The Man", "Portugal, The Man"),
            ("Crosby, Stills & Nash", "Crosby, Stills & Nash"),
            ("Crosby, Stills and Nash", "Crosby, Stills and Nash"),
            ("hello, goodbye", "hello, goodbye"),
        ],
    )
    def test_normalize(self, raw: str, expected: str) -> None:
        """Each raw radio artist string normalizes to the expected display form."""
        assert MetaDataController.normalize_radio_artist_name(raw) == expected


class TestMatchArtistName:
    """`_match_artist_name` matches names directly and across "The" prefix variants."""

    def test_exact_match(self) -> None:
        """An exact name matches."""
        ctrl = _controller()
        assert ctrl._match_artist_name("Billy Squier", [_artist("Billy Squier")]) is True

    def test_the_prefix_on_library_artist(self) -> None:
        """A search without "The" matches a library artist that carries the prefix."""
        ctrl = _controller()
        assert ctrl._match_artist_name("Beatles", [_artist("The Beatles")]) is True

    def test_no_match(self) -> None:
        """Unrelated names do not match."""
        ctrl = _controller()
        assert ctrl._match_artist_name("Madonna", [_artist("Prince")]) is False

    def test_empty_artist_list(self) -> None:
        """No artists means no match."""
        ctrl = _controller()
        assert ctrl._match_artist_name("Anyone", []) is False


class TestGetThumbImage:
    """`_get_thumb_image` extracts only the THUMB image from metadata."""

    def test_returns_only_thumb(self) -> None:
        """A THUMB image is returned in isolation, dropping other image types."""
        ctrl = _controller()
        thumb = MediaItemImage(
            type=ImageType.THUMB,
            path="https://img/thumb.jpg",
            provider="theaudiodb",
            remotely_accessible=True,
        )
        fanart = MediaItemImage(type=ImageType.FANART, path="fanart.jpg", provider="theaudiodb")
        metadata = MediaItemMetadata(images=UniqueList([fanart, thumb]))
        result = ctrl._get_thumb_image(metadata)
        assert result is not None
        assert result.images is not None
        assert list(result.images) == [thumb]

    def test_local_thumb_is_served_through_the_image_proxy(self) -> None:
        """A THUMB that is a local file is returned as its image proxy URL."""
        ctrl = _controller()
        ctrl.get_image_url = MagicMock(return_value="http://ma/imageproxy/abc")  # type: ignore[method-assign]
        thumb = MediaItemImage(
            type=ImageType.THUMB, path="Radiohead/folder.jpg", provider="local_metadata"
        )
        result = ctrl._get_thumb_image(MediaItemMetadata(images=UniqueList([thumb])))
        assert result is not None
        assert list(result.images or []) == [
            MediaItemImage(
                type=ImageType.THUMB,
                path="http://ma/imageproxy/abc",
                provider="library",
                remotely_accessible=True,
            )
        ]
        ctrl.get_image_url.assert_called_once_with(thumb, prefer_proxy=True)

    def test_returns_none_without_thumb(self) -> None:
        """Metadata with only non-THUMB images yields None."""
        ctrl = _controller()
        fanart = MediaItemImage(type=ImageType.FANART, path="fanart.jpg", provider="theaudiodb")
        metadata = MediaItemMetadata(images=UniqueList([fanart]))
        assert ctrl._get_thumb_image(metadata) is None

    def test_returns_none_without_images(self) -> None:
        """Metadata without any images yields None."""
        ctrl = _controller()
        assert ctrl._get_thumb_image(MediaItemMetadata()) is None


class TestPrioritizeReleaseGroups:
    """`_prioritize_release_groups` floats announced-album matches to the front."""

    def test_matching_album_moves_first(self) -> None:
        """The release group whose title matches the announced album sorts first."""
        groups = [_release_group("Some Album"), _release_group("Greatest Hits")]
        result = MetaDataController._prioritize_release_groups(groups, "Greatest Hits")
        assert [rg.title for rg in result] == ["Greatest Hits", "Some Album"]

    def test_announced_substring_of_title_matches(self) -> None:
        """A shorter announced album still matches a longer release-group title."""
        groups = [_release_group("Some Album"), _release_group("Greatest Hits Vol. 1")]
        result = MetaDataController._prioritize_release_groups(groups, "Greatest Hits")
        assert result[0].title == "Greatest Hits Vol. 1"

    def test_title_substring_of_announced_matches(self) -> None:
        """A shorter release-group title still matches a longer announced album."""
        groups = [_release_group("Live in Tokyo"), _release_group("Hits")]
        result = MetaDataController._prioritize_release_groups(groups, "Greatest Hits")
        assert result[0].title == "Hits"

    def test_no_match_preserves_order(self) -> None:
        """Without any album match the original order is kept (stable sort)."""
        groups = [_release_group("First"), _release_group("Second")]
        result = MetaDataController._prioritize_release_groups(groups, "Unrelated")
        assert [rg.title for rg in result] == ["First", "Second"]

    def test_single_group_returned_unchanged(self) -> None:
        """A list with fewer than two groups short-circuits and is returned as-is."""
        groups = [_release_group("Only One")]
        result = MetaDataController._prioritize_release_groups(groups, "Only One")
        assert result is groups

    def test_album_normalizing_to_empty_returns_unchanged(self) -> None:
        """An album name that normalizes to an empty string leaves the order untouched."""
        groups = [_release_group("First"), _release_group("Second")]
        result = MetaDataController._prioritize_release_groups(groups, "!!!")
        assert result is groups


class TestGetRadioStreamStationImage:
    """`get_radio_stream_station_image` only trusts the queue item that owns the stream."""

    @staticmethod
    def _setup(current_streamdetails: StreamDetails) -> MetaDataController:
        """Build a controller whose queue is playing a radio item with a logo."""
        radio = Radio(item_id="1", provider="library", name="Station", provider_mappings=set())
        radio.metadata.images = UniqueList(
            [MediaItemImage(type=ImageType.THUMB, path="logo.png", provider="library")]
        )
        current_item = QueueItem(
            queue_id="q1",
            queue_item_id="qi1",
            name=radio.name,
            duration=None,
            streamdetails=current_streamdetails,
            media_item=radio,
        )
        queue = MagicMock(current_item=current_item)
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.player_queues.get.return_value = queue
        ctrl.get_image_url = MagicMock(return_value="http://ma/logo.png")  # type: ignore[method-assign]
        return ctrl

    def test_image_of_owning_item(self) -> None:
        """The station logo is returned when the current item holds these streamdetails."""
        streamdetails = _streamdetails()
        ctrl = self._setup(streamdetails)
        assert ctrl.get_radio_stream_station_image(streamdetails) == "http://ma/logo.png"

    def test_no_image_from_previous_item(self) -> None:
        """No image is returned while the queue still reports another item as current."""
        ctrl = self._setup(_streamdetails())
        assert ctrl.get_radio_stream_station_image(_streamdetails()) is None


class TestGetLibraryItemThumb:
    """Tests for _get_library_item_thumb."""

    async def test_prefers_the_album_image_of_a_library_track(self) -> None:
        """A library track matched to the stream shows the image of its album."""
        album_thumb = MediaItemImage(type=ImageType.THUMB, path="album.jpg", provider="fs")
        track = Track(
            item_id="1",
            provider="library",
            name="So What",
            provider_mappings=set(),
            album=ItemMapping(
                media_type=MediaType.ALBUM,
                item_id="2",
                provider="library",
                name="Kind of Blue",
                image=album_thumb,
            ),
            metadata=MediaItemMetadata(
                images=UniqueList(
                    [MediaItemImage(type=ImageType.THUMB, path="track.jpg", provider="fs")]
                )
            ),
        )
        ctrl = _controller()
        ctrl.get_image_url = MagicMock(side_effect=lambda img, **_: img.path)  # type: ignore[method-assign]
        assert await ctrl._get_library_item_thumb(track) == album_thumb.path

    async def test_thumb_of_the_album_fetched_from_the_library(self) -> None:
        """An album known only by reference is fetched from the library for its thumb."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.music.albums.get_library_item = AsyncMock(
            return_value=_library_album([_image("album.jpg")])
        )
        ctrl.get_image_url = MagicMock(side_effect=lambda img, **_: img.path)  # type: ignore[method-assign]

        assert await ctrl._get_library_item_thumb(_library_track(album=_album_ref())) == "album.jpg"

    async def test_thumb_of_the_artist_when_the_album_is_gone(self) -> None:
        """When the album is no longer in the library, the artist thumb is used."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.music.albums.get_library_item = AsyncMock(side_effect=MediaNotFoundError("gone"))
        ctrl.mass.music.artists.get_library_item = AsyncMock(
            return_value=_library_artist("Miles Davis", [_image("miles.jpg")])
        )
        ctrl.get_image_url = MagicMock(side_effect=lambda img, **_: img.path)  # type: ignore[method-assign]
        track = _library_track(album=_album_ref(), artists=[_artist("Miles Davis")])

        assert await ctrl._get_library_item_thumb(track) == "miles.jpg"

    async def test_thumb_of_the_full_artist(self) -> None:
        """A track without album artwork shows the thumb of its artist."""
        ctrl = _controller()
        ctrl.get_image_url = MagicMock(side_effect=lambda img, **_: img.path)  # type: ignore[method-assign]
        artist = _library_artist("Miles Davis", [_image("miles.jpg")])

        assert await ctrl._get_library_item_thumb(_library_track(artists=[artist])) == "miles.jpg"

    async def test_no_thumb_anywhere(self) -> None:
        """No artwork when neither the track nor its artist has a thumb."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.music.artists.get_library_item = AsyncMock(side_effect=MediaNotFoundError("gone"))
        track = _library_track(artists=[_artist("Miles Davis")])

        assert await ctrl._get_library_item_thumb(track) is None


class TestProviderOutOfRetries:
    """A metadata provider that ran out of retries leaves the lookup to the next provider."""

    @staticmethod
    def _setup(providers: tuple[MagicMock, MagicMock]) -> MetaDataController:
        """Build a controller that has the given metadata providers loaded."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.get_providers.return_value = list(providers)
        ctrl.logger = MagicMock()
        return ctrl

    async def test_release_group_artwork_comes_from_the_next_provider(self) -> None:
        """The cover of a release group is taken from the provider that still answers."""
        failing, working = _providers(ProviderFeature.ALBUM_METADATA, "get_album_metadata")
        ctrl = self._setup((failing, working))

        release_group = MusicBrainzReleaseGroup(
            id="8e8a594f-2175-38c7-a871-abb68ec363e7", title="Kind of Blue"
        )

        result = await ctrl._get_release_group_artwork(release_group)

        failing.get_album_metadata.assert_awaited_once()
        assert result is not None
        metadata, provider_name = result
        assert metadata.images == [_thumb()]
        assert provider_name == "Working"

    async def test_artist_artwork_comes_from_the_next_provider(self) -> None:
        """The artist image of a stream is taken from the provider that still answers."""
        failing, working = _providers(ProviderFeature.ARTIST_METADATA, "get_artist_metadata")
        ctrl = self._setup((failing, working))
        mb_artist = MusicBrainzArtist(
            id="561d854a-6a28-4aa7-8c99-323e6ce46c2a", name="Miles Davis", sort_name="Davis, Miles"
        )
        ctrl._get_library_track_metadata = AsyncMock(return_value=None)  # type: ignore[method-assign]
        ctrl._get_library_artist_metadata = AsyncMock(return_value=None)  # type: ignore[method-assign]
        # MusicBrainz knows the artist, but no release group to take a cover from
        ctrl._search_musicbrainz_with_variants = AsyncMock(  # type: ignore[method-assign]
            return_value=((mb_artist, []), False)
        )

        metadata, source, _, _ = await ctrl.get_track_metadata_by_name("Miles Davis", "So What")

        failing.get_artist_metadata.assert_awaited_once()
        assert metadata is not None
        assert metadata.images == [_thumb()]
        assert source == "artist 'Miles Davis' via Working"


class _Lookups(NamedTuple):
    """The lookups `get_track_metadata_by_name` relies on, as mocks."""

    library_track: AsyncMock
    library_artist: AsyncMock
    musicbrainz: AsyncMock
    release_group_artwork: AsyncMock


class TestGetTrackMetadataByName:
    """`get_track_metadata_by_name` tries the library, then MusicBrainz, then the artist."""

    @staticmethod
    def _setup(
        musicbrainz: bool = True, mb_result: Any = None, swapped: bool = False
    ) -> tuple[MetaDataController, _Lookups]:
        """Build a controller with no library match and the given MusicBrainz answer."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.get_provider.return_value = MagicMock() if musicbrainz else None
        ctrl.mass.get_providers.return_value = []
        ctrl.logger = MagicMock()
        lookups = _Lookups(
            library_track=AsyncMock(return_value=None),
            library_artist=AsyncMock(return_value=None),
            musicbrainz=AsyncMock(return_value=(mb_result, swapped)),
            release_group_artwork=AsyncMock(return_value=None),
        )
        ctrl._get_library_track_metadata = lookups.library_track  # type: ignore[method-assign]
        ctrl._get_library_artist_metadata = lookups.library_artist  # type: ignore[method-assign]
        ctrl._search_musicbrainz_with_variants = lookups.musicbrainz  # type: ignore[method-assign]
        ctrl._get_release_group_artwork = lookups.release_group_artwork  # type: ignore[method-assign]
        return ctrl, lookups

    async def test_library_track_comes_first_with_the_cleaned_title(self) -> None:
        """A library track match wins, and the version suffix is left out of the title."""
        ctrl, lookups = self._setup()
        lookups.library_track.return_value = _metadata("library.jpg")

        result = await ctrl.get_track_metadata_by_name("Miles Davis", "So What (Remastered)")

        assert result == (_metadata("library.jpg"), "library track", "Miles Davis", "So What")
        lookups.library_track.assert_awaited_once_with("Miles Davis", "So What")
        lookups.musicbrainz.assert_not_awaited()

    @pytest.mark.parametrize("musicbrainz", [False, True])
    async def test_library_artist_when_musicbrainz_has_nothing(self, musicbrainz: bool) -> None:
        """Without MusicBrainz, or without a match there, the library artist image is used."""
        ctrl, lookups = self._setup(musicbrainz=musicbrainz)
        lookups.library_artist.return_value = _metadata("artist.jpg")

        result = await ctrl.get_track_metadata_by_name("Miles Davis", "So What")

        assert result == (
            _metadata("artist.jpg"),
            "library artist 'Miles Davis'",
            "Miles Davis",
            "So What",
        )

    @pytest.mark.parametrize("musicbrainz", [False, True])
    async def test_nothing_found_without_musicbrainz_match(self, musicbrainz: bool) -> None:
        """Without a MusicBrainz match or library artist the lookup finds nothing."""
        ctrl, _ = self._setup(musicbrainz=musicbrainz)

        result = await ctrl.get_track_metadata_by_name("Miles Davis", "So What")

        assert result == (None, None, None, None)

    async def test_single_artwork_wins_over_album_artwork(self) -> None:
        """The cover of a single is preferred over that of an album."""
        single = _release_group("So What", "Single")
        album = _release_group("Kind of Blue", "Album")
        ctrl, lookups = self._setup(mb_result=(MILES_DAVIS, [album, single]))
        lookups.release_group_artwork.return_value = (_metadata("single.jpg"), "Working")

        metadata, source, _, _ = await ctrl.get_track_metadata_by_name("Miles Davis", "So What")

        assert metadata == _metadata("single.jpg")
        assert source == "single 'So What' via Working"
        lookups.release_group_artwork.assert_awaited_once_with(single)

    async def test_album_artwork_when_the_single_has_none(self) -> None:
        """An album cover is used when no provider has a cover for the single."""
        single = _release_group("So What", "Single")
        album = _release_group("Kind of Blue", "Album")
        ctrl, lookups = self._setup(mb_result=(MILES_DAVIS, [single, album]))
        lookups.release_group_artwork.side_effect = [None, (_metadata("album.jpg"), "Working")]

        metadata, source, _, _ = await ctrl.get_track_metadata_by_name("Miles Davis", "So What")

        assert metadata == _metadata("album.jpg")
        assert source == "album 'Kind of Blue' via Working"

    async def test_announced_album_is_tried_first(self) -> None:
        """The album the station announced is tried before other albums with the track."""
        compilation = _release_group("The Best of Miles Davis", "Album")
        original = _release_group("Kind of Blue", "Album")
        ctrl, lookups = self._setup(mb_result=(MILES_DAVIS, [compilation, original]))
        lookups.release_group_artwork.return_value = (_metadata("album.jpg"), "Working")

        await ctrl.get_track_metadata_by_name("Miles Davis", "So What", album_name="Kind of Blue")

        lookups.release_group_artwork.assert_awaited_once_with(original)

    async def test_swapped_names_are_returned_corrected(self) -> None:
        """A station that sends the title as the artist gets the names back the right way round."""
        ctrl, lookups = self._setup(mb_result=(MILES_DAVIS, []), swapped=True)
        lookups.library_artist.return_value = _metadata("artist.jpg")

        result = await ctrl.get_track_metadata_by_name("So What", "Miles Davis")

        assert result == (
            _metadata("artist.jpg"),
            "library artist 'Miles Davis'",
            "Miles Davis",
            "So What",
        )

    async def test_nothing_found_when_no_provider_has_artist_artwork(self) -> None:
        """Providers without artist metadata are skipped, and a logo is not artwork."""
        ctrl, _ = self._setup(mb_result=(MILES_DAVIS, []))
        album_only = MagicMock(supported_features={ProviderFeature.ALBUM_METADATA}, priority=1)
        logo_only = MagicMock(supported_features={ProviderFeature.ARTIST_METADATA}, priority=2)
        logo_only.get_artist_metadata = AsyncMock(
            return_value=MediaItemMetadata(images=UniqueList([_image("logo.png", ImageType.LOGO)]))
        )
        _mock_mass(ctrl).get_providers.return_value = [album_only, logo_only]

        result = await ctrl.get_track_metadata_by_name("Miles Davis", "So What")

        assert result == (None, None, None, None)
        album_only.get_artist_metadata.assert_not_called()
        logo_only.get_artist_metadata.assert_awaited_once()


class TestGetImageUrlByName:
    """`get_image_url_by_name` picks the artwork for a stream title and remembers the answer."""

    @staticmethod
    def _setup(cached: str | None = None) -> tuple[MetaDataController, AsyncMock]:
        """Build a controller whose lookup finds nothing, with the given remembered answer."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.cache.get = AsyncMock(return_value=cached)
        ctrl.mass.cache.set = AsyncMock()
        ctrl.logger = MagicMock()
        lookup = AsyncMock(return_value=(None, None, None, None))
        ctrl.get_track_metadata_by_name = lookup  # type: ignore[method-assign]
        return ctrl, lookup

    @pytest.mark.parametrize(
        "artist", ["Miles Davis / John Coltrane", "Miles Davis feat. John Coltrane"]
    )
    async def test_looks_up_the_first_artist_only(self, artist: str) -> None:
        """A credit naming several artists is looked up by the first one."""
        ctrl, lookup = self._setup()

        await ctrl.get_image_url_by_name(artist, "So What")

        lookup.assert_awaited_once_with(
            artist_name="Miles Davis", track_name="So What", album_name=None
        )

    async def test_advert_keeps_the_station_image(self) -> None:
        """An advert gets the station image without any lookup."""
        ctrl, lookup = self._setup()

        result = await ctrl.get_image_url_by_name("Station Promo", "Win tickets", "logo.png")

        assert result == ("logo.png", None, None)
        lookup.assert_not_awaited()
        _mock_mass(ctrl).cache.get.assert_not_awaited()

    async def test_remembered_artwork_is_used(self) -> None:
        """Artwork found before is used again without a lookup."""
        ctrl, lookup = self._setup(cached="http://images/so-what.jpg")

        result = await ctrl.get_image_url_by_name("Miles Davis", "So What", "logo.png")

        assert result == ("http://images/so-what.jpg", None, None)
        lookup.assert_not_awaited()

    async def test_remembered_miss_keeps_the_station_image(self) -> None:
        """A title that had no artwork before is not looked up again."""
        ctrl, lookup = self._setup(cached="")

        result = await ctrl.get_image_url_by_name("Miles Davis", "So What", "logo.png")

        assert result == ("logo.png", None, None)
        lookup.assert_not_awaited()

    async def test_found_artwork_is_remembered(self) -> None:
        """Found artwork is returned with the corrected names, and remembered."""
        ctrl, lookup = self._setup()
        lookup.return_value = (
            _metadata("http://images/so-what.jpg"),
            "library track",
            "Miles Davis",
            "So What",
        )

        result = await ctrl.get_image_url_by_name("So What", "Miles Davis", "logo.png")

        assert result == ("http://images/so-what.jpg", "Miles Davis", "So What")
        cache_set = _mock_mass(ctrl).cache.set
        cache_set.assert_awaited_once()
        assert cache_set.await_args.kwargs["data"] == "http://images/so-what.jpg"
        assert cache_set.await_args.kwargs["expiration"] == CACHE_EXPIRATION_RADIO_ARTWORK

    async def test_image_proxy_link_is_not_remembered(self) -> None:
        """Artwork reached through the image proxy is used but not remembered."""
        ctrl, lookup = self._setup()
        lookup.return_value = (_metadata("http://ma/imageproxy?path=cover.jpg"), "x", None, None)

        result = await ctrl.get_image_url_by_name("Miles Davis", "So What", "logo.png")

        assert result[0] == "http://ma/imageproxy?path=cover.jpg"
        _mock_mass(ctrl).cache.set.assert_not_awaited()

    async def test_miss_is_remembered_and_keeps_the_station_image(self) -> None:
        """A title without artwork keeps the station image and is remembered as a miss."""
        ctrl, _ = self._setup()

        result = await ctrl.get_image_url_by_name("Miles Davis", "So What", "logo.png")

        assert result == ("logo.png", None, None)
        cache_set = _mock_mass(ctrl).cache.set
        assert cache_set.await_args.kwargs["data"] == ""
        assert cache_set.await_args.kwargs["expiration"] == CACHE_EXPIRATION_RADIO_ARTWORK_MISS

    @pytest.mark.parametrize(
        "error", [ProviderUnavailableError, ResourceTemporarilyUnavailable, InvalidDataError]
    )
    async def test_failed_lookup_keeps_the_station_image(self, error: type[Exception]) -> None:
        """A lookup that fails keeps the station image and remembers nothing."""
        ctrl, lookup = self._setup()
        lookup.side_effect = error("failed")

        result = await ctrl.get_image_url_by_name("Miles Davis", "So What", "logo.png")

        assert result == ("logo.png", None, None)
        _mock_mass(ctrl).cache.set.assert_not_awaited()

    async def test_announced_album_is_part_of_what_is_remembered(self) -> None:
        """The same title on two announced albums is remembered separately."""
        ctrl, _ = self._setup()

        await ctrl.get_image_url_by_name("Miles Davis", "So What", album_name="Kind of Blue")
        await ctrl.get_image_url_by_name("Miles Davis", "So What", album_name="Live at Newport")

        keys = [call.kwargs["key"] for call in _mock_mass(ctrl).cache.get.await_args_list]
        assert keys[0] != keys[1]


class TestUpdateRadioStreamArtwork:
    """`update_radio_stream_artwork` updates the stream title only when the lookup changed it."""

    @staticmethod
    def _setup(
        lookup_result: tuple[str | None, str | None, str | None] = ("logo.png", None, None),
        enabled: bool = True,
    ) -> tuple[MetaDataController, AsyncMock]:
        """Build a controller whose artwork lookup returns the given answer."""
        ctrl = _controller()
        ctrl.domain = "metadata"
        ctrl.mass = MagicMock()
        ctrl.mass.config.get_raw_core_config_value.return_value = enabled
        lookup = AsyncMock(return_value=lookup_result)
        ctrl.get_image_url_by_name = lookup  # type: ignore[method-assign]
        return ctrl, lookup

    @staticmethod
    def _now_playing(artist: str | None = "Miles Davis", title: str = "So What") -> StreamDetails:
        """Build radio streamdetails announcing the given artist and title."""
        streamdetails = _streamdetails()
        streamdetails.stream_metadata = StreamMetadata(
            title=title, artist=artist, album="Kind of Blue", image_url="logo.png"
        )
        return streamdetails

    async def test_new_artwork_updates_the_stream_title(self) -> None:
        """Found artwork replaces the station image and the queue is told."""
        ctrl, lookup = self._setup(lookup_result=("http://images/so-what.jpg", None, None))
        streamdetails = self._now_playing()

        await ctrl.update_radio_stream_artwork(streamdetails)

        assert streamdetails.stream_metadata == StreamMetadata(
            title="So What",
            artist="Miles Davis",
            album="Kind of Blue",
            image_url="http://images/so-what.jpg",
        )
        assert streamdetails.stream_metadata_last_updated
        _mock_mass(ctrl).player_queues.signal_update.assert_called_once_with("q1")
        lookup.assert_awaited_once_with(
            artist_name="Miles Davis",
            track_name="So What",
            fallback_image_url="logo.png",
            album_name="Kind of Blue",
        )

    async def test_swapped_names_are_corrected_without_new_artwork(self) -> None:
        """Names the lookup turned the right way round are used even without new artwork."""
        ctrl, _ = self._setup(lookup_result=("logo.png", "Miles Davis", "So What"))
        streamdetails = self._now_playing(artist="So What", title="Miles Davis")

        await ctrl.update_radio_stream_artwork(streamdetails)

        assert streamdetails.stream_metadata is not None
        assert streamdetails.stream_metadata.artist == "Miles Davis"
        assert streamdetails.stream_metadata.title == "So What"
        _mock_mass(ctrl).player_queues.signal_update.assert_called_once_with("q1")

    async def test_nothing_changes_when_the_lookup_found_nothing_new(self) -> None:
        """The stream title is left alone and the queue is not told when nothing changed."""
        ctrl, _ = self._setup()
        streamdetails = self._now_playing()
        stream_metadata = streamdetails.stream_metadata

        await ctrl.update_radio_stream_artwork(streamdetails)

        assert streamdetails.stream_metadata is stream_metadata
        _mock_mass(ctrl).player_queues.signal_update.assert_not_called()

    @pytest.mark.parametrize(
        ("enabled", "stream_metadata"),
        [
            (False, StreamMetadata(title="So What", artist="Miles Davis")),
            (True, StreamMetadata(title="So What", artist=None)),
            (True, StreamMetadata(title="", artist="Miles Davis")),
            (True, None),
        ],
        ids=["disabled", "no_artist", "empty_title", "no_metadata"],
    )
    async def test_no_lookup(self, enabled: bool, stream_metadata: StreamMetadata | None) -> None:
        """No lookup when it is turned off, or the stream sent no artist, an empty or no title."""
        ctrl, lookup = self._setup(enabled=enabled)
        streamdetails = _streamdetails()
        streamdetails.stream_metadata = stream_metadata

        await ctrl.update_radio_stream_artwork(streamdetails)

        lookup.assert_not_awaited()

    async def test_failed_lookup_leaves_the_stream_alone(self) -> None:
        """A lookup that fails leaves the stream title as it was."""
        ctrl, lookup = self._setup()
        lookup.side_effect = MusicAssistantError("failed")
        streamdetails = self._now_playing()
        stream_metadata = streamdetails.stream_metadata

        await ctrl.update_radio_stream_artwork(streamdetails)

        assert streamdetails.stream_metadata is stream_metadata


class TestSearchMusicbrainzWithVariants:
    """`_search_musicbrainz_with_variants` retries swapped and without a leading "The"."""

    @pytest.mark.parametrize(
        ("artist", "title", "match", "swapped"),
        [
            ("The Who", "My Generation", ("The Who", "My Generation"), False),
            ("My Generation", "The Who", ("The Who", "My Generation"), True),
            ("The Talking Heads", "Psycho Killer", ("Talking Heads", "Psycho Killer"), False),
            ("Psycho Killer", "The Talking Heads", ("Talking Heads", "Psycho Killer"), True),
        ],
    )
    async def test_variant_that_matches(
        self, artist: str, title: str, match: tuple[str, str], swapped: bool
    ) -> None:
        """The first variant MusicBrainz knows is returned, flagged when it was swapped."""
        ctrl = _controller()
        ctrl.logger = MagicMock()
        musicbrainz = MagicMock()
        musicbrainz.get_release_group_by_track_name = AsyncMock(
            side_effect=lambda a, t: "result" if (a, t) == match else None
        )

        result = await ctrl._search_musicbrainz_with_variants(musicbrainz, artist, title)

        assert result == ("result", swapped)

    async def test_no_variant_matches(self) -> None:
        """Nothing is returned when MusicBrainz knows none of the variants."""
        ctrl = _controller()
        ctrl.logger = MagicMock()
        musicbrainz = MagicMock()
        musicbrainz.get_release_group_by_track_name = AsyncMock(return_value=None)

        result = await ctrl._search_musicbrainz_with_variants(musicbrainz, "Miles Davis", "So What")

        assert result == (None, False)
        assert musicbrainz.get_release_group_by_track_name.await_count == 2


class TestGetLibraryTrackMetadata:
    """`_get_library_track_metadata` matches the stream names to a library track."""

    async def test_track_with_matching_artist_and_title(self) -> None:
        """Only the library track whose artist and title both match gives its artwork."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.music.tracks.search = AsyncMock(
            return_value=[
                _library_track(
                    artists=[_artist("Miles Davis Tribute Band")], images=[_image("tribute.jpg")]
                ),
                _library_track(
                    name="Freddie Freeloader",
                    artists=[_artist("Miles Davis")],
                    images=[_image("freddie.jpg")],
                ),
                _library_track(artists=[_artist("Miles Davis")], images=[_image("so-what.jpg")]),
            ]
        )
        ctrl.get_image_url = MagicMock(side_effect=lambda img, **_: img.path)  # type: ignore[method-assign]

        metadata = await ctrl._get_library_track_metadata("Miles Davis", "So What")

        assert metadata == MediaItemMetadata(
            images=UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path="so-what.jpg",
                        provider="library",
                        remotely_accessible=True,
                    )
                ]
            )
        )


class TestGetLibraryArtistMetadata:
    """`_get_library_artist_metadata` takes the thumb of the matching library artist."""

    @staticmethod
    def _setup(artists: list[Artist]) -> MetaDataController:
        """Build a controller whose library artist search returns the given artists."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        ctrl.mass.music.artists.search = AsyncMock(return_value=artists)
        ctrl.get_image_url = MagicMock(side_effect=lambda img, **_: img.path)  # type: ignore[method-assign]
        return ctrl

    async def test_thumb_of_the_matching_artist(self) -> None:
        """The thumb of the matching library artist is used, other image types are not."""
        ctrl = self._setup(
            [
                _library_artist("Miles Davis Quintet", [_image("quintet.jpg")]),
                _library_artist(
                    "Miles Davis", [_image("logo.png", ImageType.LOGO), _image("miles.jpg")]
                ),
            ]
        )

        metadata = await ctrl._get_library_artist_metadata("Miles Davis")

        assert metadata is not None
        assert metadata.images
        assert metadata.images[0].path == "miles.jpg"

    async def test_artist_without_thumb(self) -> None:
        """A matching library artist with only a logo gives no artwork."""
        ctrl = self._setup([_library_artist("Miles Davis", [_image("logo.png", ImageType.LOGO)])])

        assert await ctrl._get_library_artist_metadata("Miles Davis") is None


class TestFailedLibrarySearch:
    """A library search that fails leaves the lookup without library artwork."""

    @pytest.mark.parametrize(
        "lookup",
        [
            lambda ctrl: ctrl._get_library_track_metadata("Miles Davis", "So What"),
            lambda ctrl: ctrl._get_library_artist_metadata("Miles Davis"),
        ],
        ids=["track", "artist"],
    )
    async def test_finds_nothing(
        self,
        lookup: Callable[[MetaDataController], Awaitable[MediaItemMetadata | None]],
    ) -> None:
        """A failed track or artist search finds no artwork."""
        ctrl = _controller()
        ctrl.mass = MagicMock()
        search = AsyncMock(side_effect=InvalidDataError("bad"))
        ctrl.mass.music.tracks.search = search
        ctrl.mass.music.artists.search = search

        assert await lookup(ctrl) is None
        search.assert_awaited_once()


class TestGetReleaseGroupArtwork:
    """`_get_release_group_artwork` asks the providers that can look up album artwork."""

    async def test_skips_providers_that_cannot_help(self) -> None:
        """Providers without album metadata are skipped and an unavailable one is passed over."""
        ctrl = _controller()
        ctrl.logger = MagicMock()
        artist_only = MagicMock(supported_features={ProviderFeature.ARTIST_METADATA}, priority=1)
        unavailable = MagicMock(supported_features={ProviderFeature.ALBUM_METADATA}, priority=2)
        unavailable.get_album_metadata = AsyncMock(side_effect=ProviderUnavailableError("down"))
        ctrl.mass = MagicMock()
        ctrl.mass.get_providers.return_value = [artist_only, unavailable]
        release_group = MusicBrainzReleaseGroup(
            id="8e8a594f-2175-38c7-a871-abb68ec363e7",
            title="Kind of Blue",
            barcode="074646093523",
        )

        assert await ctrl._get_release_group_artwork(release_group) is None
        artist_only.get_album_metadata.assert_not_called()
        album = unavailable.get_album_metadata.await_args.args[0]
        assert album.get_external_id(ExternalID.BARCODE) == "074646093523"
