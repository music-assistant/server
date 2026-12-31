"""Tests for Emby response parsers."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest
from music_assistant_models.enums import ExternalID, ImageType

from music_assistant.providers.emby.parsers import (
    parse_album,
    parse_artist,
    parse_playlist,
    parse_track,
)

INSTANCE_ID = "emby--test123"
BASE_URL = "http://127.0.0.1:8096/"


@pytest.fixture
def provider() -> Mock:
    """Create a stub Emby provider for the parsers."""
    prov = Mock()
    prov.domain = "emby"
    prov._base_url = BASE_URL
    return prov


def _image_path(item: Any) -> str | None:
    images = item.metadata.images or []
    thumb = next((x for x in images if x.type == ImageType.THUMB), None)
    return thumb.path if thumb else None


def test_track_image_url_carries_tag(provider: Mock) -> None:
    """The track image URL must carry the image tag for ValidateImageTags servers."""
    item: dict[str, Any] = {
        "Id": "track-1",
        "Name": "Track",
        "AlbumId": "album-1",
        "Album": "Album",
        "RunTimeTicks": 180 * 10000000,
        "ImageTags": {"Primary": "a1b2c3"},
        "MediaStreams": [{"Type": "Audio", "Codec": "flac"}],
    }
    track = parse_track(INSTANCE_ID, provider, item)
    assert _image_path(track) == (f"{BASE_URL}Items/track-1/Images/Primary?tag=a1b2c3")


def test_track_without_image_tag_has_no_image(provider: Mock) -> None:
    """A track without a Primary image tag must not get an image."""
    item: dict[str, Any] = {
        "Id": "track-1",
        "Name": "Track",
        "AlbumId": "album-1",
        "Album": "Album",
        "RunTimeTicks": 180 * 10000000,
        "MediaStreams": [{"Type": "Audio", "Codec": "flac"}],
    }
    track = parse_track(INSTANCE_ID, provider, item)
    assert _image_path(track) is None


def test_track_has_its_album(provider: Mock) -> None:
    """A track on an album points to that album."""
    item: dict[str, Any] = {
        "Id": "track-1",
        "Name": "Track",
        "AlbumId": "album-1",
        "Album": "Album",
        "MediaStreams": [{"Type": "Audio", "Codec": "flac"}],
    }
    track = parse_track(INSTANCE_ID, provider, item)
    assert track.album is not None
    assert track.album.item_id == "album-1"
    assert track.album.name == "Album"


def test_track_without_album_has_no_album(provider: Mock) -> None:
    """A song without an album tag gets no album, not one called "None"."""
    item: dict[str, Any] = {
        "Id": "track-1",
        "Name": "Track",
        "MediaStreams": [{"Type": "Audio", "Codec": "flac"}],
    }
    track = parse_track(INSTANCE_ID, provider, item)
    assert track.album is None


def test_track_with_unnamed_album_gets_placeholder_name(provider: Mock) -> None:
    """A track whose album has an id but no name gets a readable album name."""
    item: dict[str, Any] = {
        "Id": "track-1",
        "Name": "Track",
        "AlbumId": "album-1",
        "MediaStreams": [{"Type": "Audio", "Codec": "flac"}],
    }
    track = parse_track(INSTANCE_ID, provider, item)
    assert track.album is not None
    assert track.album.name == "Unknown Album (album-1)"


def test_artist_image_url_carries_tag(provider: Mock) -> None:
    """The artist image URL must carry the image tag."""
    item: dict[str, Any] = {
        "Id": "artist-1",
        "Name": "Artist",
        "ImageTags": {"Primary": "art-tag"},
    }
    artist = parse_artist(INSTANCE_ID, provider, item)
    assert _image_path(artist) == (f"{BASE_URL}Items/artist-1/Images/Primary?tag=art-tag")


def test_album_image_prefers_primary_image_tag(provider: Mock) -> None:
    """An album borrowing its parent's image must use PrimaryImageTag on that item."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "ImageTags": {},
        "PrimaryImageItemId": "parent-album-1",
        "PrimaryImageTag": "album-tag",
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert _image_path(album) == (f"{BASE_URL}Items/parent-album-1/Images/Primary?tag=album-tag")


def test_album_image_falls_back_to_own_tag(provider: Mock) -> None:
    """Without PrimaryImageTag the album's own ImageTags entry is used."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "ImageTags": {"Primary": "own-tag"},
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert _image_path(album) == (f"{BASE_URL}Items/album-1/Images/Primary?tag=own-tag")


def test_album_fallback_tag_pairs_with_own_item_id(provider: Mock) -> None:
    """A parent image id without the parent tag must not pair it with the album's own tag."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "ImageTags": {"Primary": "own-tag"},
        "PrimaryImageItemId": "parent-album-1",
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert _image_path(album) == (f"{BASE_URL}Items/album-1/Images/Primary?tag=own-tag")


def test_album_without_tag_has_no_image(provider: Mock) -> None:
    """An album id without a tag must not get an image (it would 404)."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "ImageTags": {},
        "PrimaryImageItemId": "album-1",
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert _image_path(album) is None


def test_playlist_image_url_carries_tag(provider: Mock) -> None:
    """The playlist image URL must carry the image tag."""
    item: dict[str, Any] = {
        "Id": "playlist-1",
        "Name": "Playlist",
        "ImageTags": {"Primary": "pl-tag"},
    }
    playlist = parse_playlist(INSTANCE_ID, provider, item)
    assert _image_path(playlist) == (f"{BASE_URL}Items/playlist-1/Images/Primary?tag=pl-tag")


def test_album_artists_prefer_album_artists_over_artist_items(provider: Mock) -> None:
    """Featured track artists in ArtistItems must not become album artists."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "AlbumArtists": [{"Id": "artist-a", "Name": "Artist A"}],
        "ArtistItems": [
            {"Id": "artist-a", "Name": "Artist A"},
            {"Id": "artist-b", "Name": "Featured B"},
        ],
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert [artist.item_id for artist in album.artists] == ["artist-a"]


def test_album_artists_fall_back_to_artist_items(provider: Mock) -> None:
    """Without AlbumArtists the album artists come from ArtistItems."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "ArtistItems": [{"Id": "artist-a", "Name": "Artist A"}],
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert [artist.item_id for artist in album.artists] == ["artist-a"]


def test_album_musicbrainz_ids(provider: Mock) -> None:
    """The album's MusicBrainz release and release group ids become external ids."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "ProviderIds": {
            "MusicBrainzAlbum": "060e8f54-c06d-4267-8f74-a90d8790b8b7",
            "MusicBrainzReleaseGroup": "1f8d45d3-e593-3bdf-b5ea-7b7aeffba440",
            "MusicBrainzAlbumArtist": "a466c2a2-6517-42fb-a160-1087c3bafd9f",
        },
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert album.mbid == "060e8f54-c06d-4267-8f74-a90d8790b8b7"
    assert album.external_ids == {
        (ExternalID.MB_ALBUM, "060e8f54-c06d-4267-8f74-a90d8790b8b7"),
        (ExternalID.MB_RELEASEGROUP, "1f8d45d3-e593-3bdf-b5ea-7b7aeffba440"),
    }


def test_album_without_provider_ids_has_no_external_ids(provider: Mock) -> None:
    """An album Emby holds no MusicBrainz ids for gets no external ids."""
    item: dict[str, Any] = {"Id": "album-1", "Name": "Album", "ProviderIds": {}}
    album = parse_album(INSTANCE_ID, provider, item)
    assert album.external_ids == set()


def test_album_invalid_musicbrainz_id_is_skipped(provider: Mock) -> None:
    """An invalid MusicBrainz id is skipped without dropping the valid ones."""
    item: dict[str, Any] = {
        "Id": "album-1",
        "Name": "Album",
        "ProviderIds": {
            "MusicBrainzAlbum": "not-a-uuid",
            "MusicBrainzReleaseGroup": "1f8d45d3-e593-3bdf-b5ea-7b7aeffba440",
        },
    }
    album = parse_album(INSTANCE_ID, provider, item)
    assert album.external_ids == {
        (ExternalID.MB_RELEASEGROUP, "1f8d45d3-e593-3bdf-b5ea-7b7aeffba440"),
    }
    provider.logger.warning.assert_called_once()


def test_artist_musicbrainz_id(provider: Mock) -> None:
    """The artist's MusicBrainz id becomes its mbid."""
    item: dict[str, Any] = {
        "Id": "artist-1",
        "Name": "Artist",
        "ProviderIds": {"MusicBrainzArtist": "a466c2a2-6517-42fb-a160-1087c3bafd9f"},
    }
    artist = parse_artist(INSTANCE_ID, provider, item)
    assert artist.mbid == "a466c2a2-6517-42fb-a160-1087c3bafd9f"
