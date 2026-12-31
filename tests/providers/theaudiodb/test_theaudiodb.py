"""Tests for TheAudioDB metadata provider."""

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import AlbumType, ExternalID
from music_assistant_models.media_items import Album, Artist, ProviderMapping, Track, UniqueList

from music_assistant.controllers.provider_proxy import controller as provider_proxy_controller
from music_assistant.controllers.provider_proxy.controller import ProxyBudgetUsedUpError
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.mass import MusicAssistant
from music_assistant.providers import theaudiodb
from music_assistant.providers.theaudiodb import (
    API_BASE_URL,
    CONF_ENABLE_ALBUM_METADATA,
    CONF_ENABLE_IMAGES,
    CONF_ENABLE_TRACK_METADATA,
    SUPPORTED_FEATURES,
    AudioDbMetadataProvider,
)

ARTIST_MBID = "7cf0ea9d-86b9-4dad-ba9e-2355a64899ea"
RELEASEGROUP_MBID = "1b022e01-4da6-387b-8658-8678046e4cef"
RECORDING_MBID = "b1a9c0e9-d987-4042-ae91-78d6a3267d69"
OTHER_RELEASEGROUP_MBID = "2c2f3a8e-0e0d-4d06-a1a3-3d0b5d1c6f0a"
OTHER_ARTIST_MBID = "a74b1b7f-71a5-4011-9441-d0b5e4122711"


async def test_album_backfill_runs_with_images_disabled() -> None:
    """Album and artist identifiers are backfilled even when images are turned off."""
    provider = _provider(images_enabled=False)
    artist = _artist("Nirvana")
    album = Album(
        item_id="1",
        provider="library",
        name="Nevermind",
        artists=UniqueList([artist]),
        external_ids={(ExternalID.MB_RELEASEGROUP, RELEASEGROUP_MBID)},
        provider_mappings=_mappings("1"),
    )
    provider._get_data = AsyncMock(  # type: ignore[method-assign]
        return_value={"lookup": [_adb_album()]}
    )

    metadata = await provider.get_album_metadata(album)

    assert metadata is not None
    assert metadata.images is None
    assert album.year == 1991
    assert album.album_type == AlbumType.ALBUM
    assert artist.mbid == ARTIST_MBID
    cast("AsyncMock", provider.mass.music.artists.update_item_in_library).assert_awaited_once()


@pytest.mark.parametrize(
    "library_album",
    [
        "Nevermind",
        # the retail suffix Apple Music appends carries no identity of its own
        "Nevermind - EP",
    ],
)
async def test_track_release_group_written_when_album_matches(library_album: str) -> None:
    """The album gets TheAudioDB's release group id when the matched record is that album."""
    # images off, so this covers the track backfill not being tied to the images option
    provider = _provider(images_enabled=False)
    track = _track(library_album)
    provider._get_data = AsyncMock(  # type: ignore[method-assign]
        return_value={"lookup": [_adb_track()]}
    )

    await provider.get_track_metadata(track)

    cast("AsyncMock", provider.mass.music.albums.set_release_group).assert_awaited_once_with(
        1, RELEASEGROUP_MBID
    )


@pytest.mark.parametrize(
    ("library_album", "adb_album"),
    [
        ("Nirvana: The Best Of", "Nevermind"),
        # near-identical titles are still separate releases
        ("Vol. 1", "Vol. 2"),
    ],
)
async def test_track_release_group_skipped_for_another_release(
    library_album: str, adb_album: str
) -> None:
    """A recording shared with another release must not stamp its id on our album."""
    provider = _provider()
    track = _track(library_album)
    provider._get_data = AsyncMock(  # type: ignore[method-assign]
        return_value={"lookup": [_adb_track(adb_album)]}
    )

    await provider.get_track_metadata(track)

    cast("AsyncMock", provider.mass.music.albums.set_release_group).assert_not_awaited()
    # the artist backfill is independent of the album, so it still happens
    assert track.artists[0].mbid == ARTIST_MBID


@pytest.mark.parametrize(
    ("library_album", "release_group"),
    [
        ("Nevermind", None),
        # an album named differently is still found by its release group id
        ("Nevermind (Deluxe Edition)", RELEASEGROUP_MBID),
    ],
)
async def test_track_lookup_uses_the_release_of_its_album(
    library_album: str, release_group: str | None
) -> None:
    """The record of the track's own release is used, not the first one."""
    provider = _provider(images_enabled=False)
    track = _track(library_album, release_group)
    compilation = _adb_track("Nirvana: The Best Of") | {
        "strMusicBrainzAlbumID": OTHER_RELEASEGROUP_MBID,
        "strMood": "Other",
    }
    own_release = _adb_track() | {"strMood": "Own"}
    provider._get_data = AsyncMock(  # type: ignore[method-assign]
        return_value={"lookup": [compilation, own_release]}
    )

    metadata = await provider.get_track_metadata(track)

    assert metadata is not None
    assert metadata.mood == "Own"
    provider._get_data.assert_awaited_once_with(f"lookup/track_mb/{RECORDING_MBID}")


async def test_track_lookup_prefers_the_release_group_over_the_album_name() -> None:
    """A record of the album's release group wins over an earlier one that only shares its name."""
    provider = _provider(images_enabled=False)
    track = _track("Nevermind", RELEASEGROUP_MBID)
    same_name = _adb_track() | {
        "strMusicBrainzAlbumID": OTHER_RELEASEGROUP_MBID,
        "strMood": "Other",
    }
    own_release = _adb_track() | {"strMood": "Own"}
    provider._get_data = AsyncMock(  # type: ignore[method-assign]
        return_value={"lookup": [same_name, own_release]}
    )

    metadata = await provider.get_track_metadata(track)

    assert metadata is not None
    assert metadata.mood == "Own"


async def test_track_lookup_falls_back_to_first_release() -> None:
    """Without a record for the track's own album, the first record is used."""
    provider = _provider()
    track = _track("Some Playlist Album")
    provider._get_data = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "lookup": [_adb_track("Nevermind") | {"strMood": "First"}, _adb_track("Live")]
        }
    )

    metadata = await provider.get_track_metadata(track)

    assert metadata is not None
    assert metadata.mood == "First"
    cast("AsyncMock", provider.mass.music.albums.set_release_group).assert_not_awaited()


@pytest.mark.parametrize("artist_mbid", [None, ARTIST_MBID], ids=["by-name", "by-mbid"])
async def test_album_search_fetches_full_record_of_matching_artist(
    artist_mbid: str | None,
) -> None:
    """A search result of another artist is skipped and the match is looked up in full."""
    provider = _provider(images_enabled=False)
    album = Album(
        item_id="1",
        provider="library",
        name="Nevermind/Live",
        artists=UniqueList([_artist("Nirvana", artist_mbid)]),
        provider_mappings=_mappings("1"),
    )
    search_results = [
        {
            "idAlbum": "1",
            "strArtist": "Someone Else",
            "strAlbum": "Nevermind/Live",
            "strMusicBrainzArtistID": OTHER_ARTIST_MBID,
        },
        {
            "idAlbum": "2",
            "strArtist": "Nirvana",
            "strAlbum": "Nevermind/Live",
            "strMusicBrainzArtistID": ARTIST_MBID,
        },
    ]
    responses = {
        "search/album/Nevermind%2FLive": {"search": search_results},
        "lookup/album/2": {"lookup": [_adb_album() | {"strMood": "Full"}]},
    }
    provider._get_data = AsyncMock(side_effect=responses.get)  # type: ignore[method-assign]

    metadata = await provider.get_album_metadata(album)

    assert metadata is not None
    assert metadata.mood == "Full"
    assert [c.args[0] for c in provider._get_data.await_args_list] == list(responses)


async def test_track_search_fetches_full_record_of_matching_track() -> None:
    """A track found by name is looked up in full by its TheAudioDB id."""
    provider = _provider(images_enabled=False)
    track = _track("Nevermind")
    track.external_ids = set()
    search_results = [
        _adb_track("Nevermind") | {"idTrack": "9", "strArtist": "Someone Else"},
        _adb_track("Nevermind") | {"idTrack": "7"},
    ]
    responses = {
        "search/track/Come%20as%20You%20Are": {"search": search_results},
        "lookup/track/7": {"lookup": [_adb_track() | {"strMood": "Full"}]},
    }
    provider._get_data = AsyncMock(side_effect=responses.get)  # type: ignore[method-assign]

    metadata = await provider.get_track_metadata(track)

    assert metadata is not None
    assert metadata.mood == "Full"
    assert [c.args[0] for c in provider._get_data.await_args_list] == list(responses)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"lookup": [{"strAlbum": "Nevermind"}]}, {"lookup": [{"strAlbum": "Nevermind"}]}),
        # a miss is a regular answer, so it is cached like one
        (200, {"Message": "No data found"}, {"Message": "No data found"}),
        # a failed request returns None, which is not cached
        (400, {"Message": "Missing API key in header"}, None),
    ],
)
async def test_get_data_tells_a_miss_from_a_failure(
    status: int, body: dict[str, Any], expected: dict[str, Any] | None
) -> None:
    """A miss returns TheAudioDB's answer, a failed request returns None."""
    provider = _provider()
    provider.throttler = MagicMock()
    response = MagicMock(status=status)
    response.json = AsyncMock(return_value=body)
    response.text = AsyncMock(return_value=str(body))
    request = MagicMock()
    request.__aenter__.return_value = response
    http_get = MagicMock(return_value=request)
    provider.mass.http_session.get = http_get  # type: ignore[method-assign]
    get_data = cast("Any", AudioDbMetadataProvider._get_data).__wrapped__

    with patch.object(theaudiodb, "app_var", return_value="key"):
        result = await get_data(provider, "lookup/album/2")

    assert result == expected
    http_get.assert_called_once_with(f"{API_BASE_URL}/lookup/album/2", headers={"X-API-KEY": "key"})


async def test_held_back_background_lookup_is_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    """A background lookup the proxy budget holds back for a short wait is sent again."""
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(provider_proxy_controller, "sleep", fake_sleep)
    provider = _provider()
    provider.throttler = MagicMock()
    held_back = MagicMock()
    held_back.__aenter__.side_effect = ProxyBudgetUsedUpError("held back", backoff_time=4)
    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={"lookup": []})
    answered = MagicMock()
    answered.__aenter__.return_value = response
    http_get = MagicMock(side_effect=[held_back, answered])
    provider.mass.http_session.get = http_get  # type: ignore[method-assign]
    # the fetch beneath the cache
    get_data = cast("Any", AudioDbMetadataProvider._get_data).__wrapped__

    with (
        patch.object(theaudiodb, "app_var", return_value="key"),
        request_priority(RequestPriority.LOW),
    ):
        assert await get_data(provider, "lookup/album/2") == {"lookup": []}
    assert http_get.call_count == 2
    assert slept == [4]


async def test_forced_refresh_asks_theaudiodb_again(mass_minimal: MusicAssistant) -> None:
    """A forced refresh fetches new data, any other lookup is served from the cache."""
    await mass_minimal.cache._setup_database()
    provider = _provider()
    provider.config.instance_id = "theaudiodb"
    provider.mass.cache = mass_minimal.cache
    provider.mass.create_task = mass_minimal.create_task  # type: ignore[method-assign]
    provider.throttler = MagicMock()
    old, new = {"lookup": [{"strMood": "Old"}]}, {"lookup": [{"strMood": "New"}]}
    response = MagicMock(status=200)
    response.json = AsyncMock(side_effect=[old, new])
    http_get = MagicMock()
    http_get.return_value.__aenter__.return_value = response
    provider.mass.http_session.get = http_get  # type: ignore[method-assign]

    async def lookup() -> dict[str, Any] | None:
        result = await provider._get_data("lookup/album/2")
        # the result is written to the cache in the background
        await asyncio.gather(*mass_minimal._tracked_tasks.values())
        return result

    with patch.object(theaudiodb, "app_var", return_value="key"):
        assert await lookup() == old
        assert await lookup() == old
        assert http_get.call_count == 1

        async with mass_minimal.cache.handle_refresh(True):
            assert await lookup() == new
        assert await lookup() == new
        assert http_get.call_count == 2


def _provider(*, images_enabled: bool = True) -> AudioDbMetadataProvider:
    """
    Return a provider with mocked dependencies and every metadata lookup enabled.

    :param images_enabled: Whether the provider's image option is turned on.
    """
    mass = AsyncMock()
    mass.metadata.locale = "en_US"
    manifest = MagicMock()
    manifest.domain = "theaudiodb"
    config = MagicMock()
    flags = {
        CONF_ENABLE_ALBUM_METADATA: True,
        CONF_ENABLE_TRACK_METADATA: True,
        CONF_ENABLE_IMAGES: images_enabled,
    }
    config.get_value.side_effect = lambda key: flags.get(key, "GLOBAL")
    return AudioDbMetadataProvider(mass, manifest, config, SUPPORTED_FEATURES)


def _mappings(item_id: str) -> set[ProviderMapping]:
    """Return a single library provider mapping for the given item id."""
    return {ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")}


def _artist(name: str, mbid: str | None = None) -> Artist:
    """
    Return a library artist.

    :param name: Name of the artist.
    :param mbid: MusicBrainz id of the artist, if known.
    """
    return Artist(
        item_id="artist",
        provider="library",
        name=name,
        external_ids={(ExternalID.MB_ARTIST, mbid)} if mbid else set(),
        provider_mappings=_mappings("artist"),
    )


def _track(album_name: str, release_group: str | None = None) -> Track:
    """
    Return a library track matched by its MusicBrainz recording id.

    :param album_name: Name of the track's album.
    :param release_group: MusicBrainz release group id of the track's album, if known.
    """
    return Track(
        item_id="track",
        provider="library",
        name="Come as You Are",
        external_ids={(ExternalID.MB_RECORDING, RECORDING_MBID)},
        artists=UniqueList([_artist("Nirvana")]),
        album=Album(
            item_id="1",
            provider="library",
            name=album_name,
            external_ids={(ExternalID.MB_RELEASEGROUP, release_group)} if release_group else set(),
            provider_mappings=_mappings("1"),
        ),
        provider_mappings=_mappings("track"),
    )


def _adb_album() -> dict[str, Any]:
    """Return a minimal TheAudioDB album record."""
    return {
        "strArtist": "Nirvana",
        "strAlbum": "Nevermind",
        "strMusicBrainzArtistID": ARTIST_MBID,
        "intYearReleased": "1991",
        "strReleaseFormat": "Album",
    }


def _adb_track(album_name: str = "Nevermind") -> dict[str, Any]:
    """Return a minimal TheAudioDB track record."""
    return {
        "strArtist": "Nirvana",
        "strAlbum": album_name,
        "strTrack": "Come as You Are",
        "strMusicBrainzArtistID": ARTIST_MBID,
        "strMusicBrainzAlbumID": RELEASEGROUP_MBID,
    }
