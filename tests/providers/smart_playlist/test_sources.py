"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.access import PlaylistAccess
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    AlbumType,
    ListingType,
    MediaType,
    ProviderSharing,
    ProviderType,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    Album,
    BrowseFolder,
    Genre,
    ItemMapping,
    Playlist,
    ProviderMapping,
    Track,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.cache.constants import BYPASS_CACHE
from music_assistant.controllers.cache.controller import CacheController
from music_assistant.controllers.music.listing_cache import Listing, cached_listing
from music_assistant.controllers.music.media.playlists import PlaylistController
from music_assistant.helpers.track_filter import track_filter
from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    LOGIC_AND,
    LOGIC_OR,
    SmartPlaylistRules,
)
from music_assistant.providers.smart_playlist.source_evaluator import SmartPlaylistCycleError
from tests.common import set_music_source_access
from tests.providers.smart_playlist.helpers import (
    _library_track,
    _make_ai_plugin,
    _mock_current_user,
)


def _mock_visible_sources(monkeypatch: pytest.MonkeyPatch, visible_sources: Any) -> None:
    """Set source visibility for the provider and source evaluator."""
    for module in ("provider", "source_evaluator"):
        monkeypatch.setattr(
            f"music_assistant.providers.smart_playlist.{module}.visible_music_sources",
            visible_sources,
        )


@pytest.mark.asyncio
async def test_ordered_sources_keep_all_tracks_and_filter_without_shuffling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shuffle sources, not tracks, while retaining all matches and first occurrences."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    tracks = [_library_track(str(i)) for i in range(2105)]
    album = Album(item_id="a", provider="service", name="Album", provider_mappings=set())
    source_playlist = Playlist(
        item_id="1",
        provider="library",
        name="Saved",
        provider_mappings={
            ProviderMapping(
                item_id="p", provider_instance="service", provider_domain="service", in_library=True
            )
        },
    )
    source_items = {"library://track/0": tracks[0], "service://album/a": album}
    mass.music.get_item_by_uri = AsyncMock(side_effect=lambda uri: source_items[uri])
    mass.music.albums.tracks = AsyncMock(return_value=tracks[1:1100])
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(
        return_value=source_playlist
    )
    mass.music.playlists.visible_to_caller.return_value = True
    mass.music.playlists.tracks = AsyncMock(return_value=[tracks[1], *tracks[1100:]])
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    _mock_current_user(monkeypatch, lambda: None)
    shuffle_sources = MagicMock(side_effect=lambda sources: sources.reverse())
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.evaluator.random.shuffle", shuffle_sources
    )
    rules = SmartPlaylistRules(
        source_uris=["library://track/0", "service://album/a", "library://playlist/1"],
        preserve_source_order=True,
        limit=1,
        excluded_track_uris=["library://track/5"],
        is_dynamic=False,
    )
    result = await plugin._playlist_sample("ordered", rules)
    expected = [*tracks[1100:], *tracks[1:1100], tracks[0]]
    assert [track.item_id for track in result] == [
        track.item_id for track in expected if track.item_id != "5"
    ]
    assert len(result) == 2104
    shuffle_sources.assert_called_once()
    mass.music.albums.tracks.assert_awaited_once_with("a", "service", limit=0)
    mass.music.playlists.tracks.assert_awaited_once_with(
        "1", "library", allow_dynamic_tracks=False, limit=0
    )
    preview = await plugin.preview_tracks(rules.to_dict(), limit=2)
    assert [track["item_id"] for track in preview] == ["1100", "1101"]


@pytest.mark.asyncio
async def test_ordered_dynamic_sample_hands_out_complete_groups_unplayed_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refill of an ordered playlist takes whole groups, preferring those not recently played."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    played = [_library_track(f"p{i}") for i in range(30)]
    fresh = [_library_track(f"f{i}") for i in range(20)]
    other = [_library_track(f"o{i}") for i in range(10)]
    cast("Any", plugin)._evaluate_source_groups = AsyncMock(return_value=[played, fresh, other])
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.random.shuffle", lambda _groups: None
    )
    with track_filter(lambda track: not track.item_id.startswith("p")):
        sample = await plugin._ordered_sample(SmartPlaylistRules(), None)
    assert sample == [*fresh, *other]


@pytest.mark.asyncio
async def test_ordered_dynamic_playlist_keeps_its_order_in_the_queue() -> None:
    """Only a dynamic playlist that keeps its sources in order asks the queue to keep its order."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    rules = {
        "ordered": SmartPlaylistRules(
            source_uris=["library://album/1"], preserve_source_order=True
        ),
        "static": SmartPlaylistRules(
            source_uris=["library://album/1"], preserve_source_order=True, is_dynamic=False
        ),
        "mixed": SmartPlaylistRules(source_uris=["library://album/1"]),
    }
    cast("Any", plugin)._resolve_rules_for_playlist_id = AsyncMock(
        side_effect=lambda playlist_id: (playlist_id, rules[playlist_id])
    )
    assert await plugin.dynamic_playlist_keeps_order("ordered") is True
    assert await plugin.dynamic_playlist_keeps_order("static") is False
    assert await plugin.dynamic_playlist_keeps_order("mixed") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "expected"), [(2, 2), (None, 3)])
async def test_generate_ordered_playlist_respects_count(
    count: int | None, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A count override limits static generation without limiting ordered playback."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    tracks = [_library_track(str(i)) for i in range(3)]
    cast("Any", plugin)._evaluate_sources = AsyncMock(return_value=tracks)
    playlist = MagicMock(item_id="1")
    mass.music.playlists.create_playlist = AsyncMock(return_value=playlist)
    mass.music.playlists.get_library_item = AsyncMock(return_value=playlist)
    mass.music.playlists._handle_add_playlist_tracks = AsyncMock()
    _mock_current_user(monkeypatch, lambda: None)

    await plugin.generate_playlist(
        "Test", {"source_uris": ["library://track/1"], "preserve_source_order": True}, count
    )
    mass.music.playlists._handle_add_playlist_tracks.assert_awaited_once_with(
        1, [track.uri for track in tracks[:expected]], None
    )


@pytest.mark.asyncio
async def test_folder_sources_keep_album_order_and_filename_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shuffle albums, keeping only selected folder tracks and fallback folder order."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    album = ItemMapping(media_type=MediaType.ALBUM, item_id="1", provider="library", name="Album")

    def track(
        item_id: str, filename: str, position: int = 0, album_item: ItemMapping | None = None
    ) -> Track:
        return Track(
            item_id=item_id,
            provider="library",
            name=item_id,
            uri=f"library://track/{item_id}",
            album=album_item,
            track_number=position,
            provider_mappings={
                ProviderMapping(
                    item_id=filename,
                    provider_instance="filesystem_local--abc",
                    provider_domain="filesystem_local",
                )
            },
        )

    first = track("1", "Books/Album/02.mp3", 1, album)
    second = track("2", "Books/Album/01.mp3", 2, album)
    second.disc_number = 2
    fallback_first = track("3", "Books/Untagged/01.mp3")
    fallback_second = track("4", "Books/Untagged/02.mp3")
    cast("Any", plugin)._folder_tracks = AsyncMock(
        return_value=[second, fallback_second, first, fallback_first]
    )
    mass.music.albums.get_library_items_by_query = AsyncMock(
        return_value=[
            Album(
                item_id="1",
                provider="library",
                name="Album",
                provider_mappings={
                    ProviderMapping(
                        item_id="Books/Album",
                        provider_instance="filesystem_local--abc",
                        provider_domain="filesystem_local",
                        url="Books/Album",
                    )
                },
            )
        ]
    )
    cast("Any", plugin)._filter_source_tracks = AsyncMock(side_effect=lambda tracks, *_: tracks)
    _mock_current_user(monkeypatch, lambda: None)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.source_evaluator.random.shuffle",
        lambda x: x.reverse(),
    )
    rules = SmartPlaylistRules(
        source_folder_paths=["filesystem_local--abc://Books"], preserve_source_order=True
    )
    assert await plugin._evaluate_rules(rules) == [fallback_first, fallback_second, first, second]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["other_folder", "missing_disc"])
async def test_folder_sources_use_filenames_when_album_order_is_uncertain(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Keep uncertain albums together by disc folder and filename."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    album = ItemMapping(media_type=MediaType.ALBUM, item_id="1", provider="library", name="Album")
    tracks = [
        Track(
            item_id=str(item_id),
            provider="library",
            name=str(item_id),
            album=album,
            disc_number=0 if reason == "missing_disc" and item_id == 1 else disc,
            track_number=position,
            provider_mappings={
                ProviderMapping(
                    item_id=f"Books/Album/{filename}.mp3",
                    provider_instance="filesystem_local--abc",
                    provider_domain="filesystem_local",
                )
            },
        )
        for item_id, filename, position, disc in [
            (1, "CD1/01", 2, 1),
            (2, "CD1/02", 1, 1),
            (3, "CD2/01", 3, 2),
            (4, "CD10/01", 4, 10),
        ]
    ]
    cast("Any", plugin)._folder_tracks = AsyncMock(return_value=tracks[::-1])
    cast("Any", plugin)._filter_source_tracks = AsyncMock(side_effect=lambda items, *_: items)
    mass.music.albums.get_library_items_by_query = AsyncMock(
        return_value=[
            Album(
                item_id="1",
                provider="library",
                name="Album",
                provider_mappings={
                    ProviderMapping(
                        item_id="Other/Album" if reason == "other_folder" else "Books/Album",
                        provider_instance="filesystem_local--abc",
                        provider_domain="filesystem_local",
                        url="Other/Album" if reason == "other_folder" else "Books/Album",
                    )
                },
            )
        ]
    )
    _mock_current_user(monkeypatch, lambda: None)
    rules = SmartPlaylistRules(
        source_folder_paths=["filesystem_local--abc://Books"], preserve_source_order=True
    )
    assert await plugin._evaluate_rules(rules) == tracks


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["validation", "evaluation"])
async def test_ordered_sources_reject_dynamic_playlists(stage: str) -> None:
    """A saved source becoming dynamic is rejected before its tracks are fetched."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    playlist = Playlist(
        item_id="1",
        provider="library",
        name="Dynamic",
        is_dynamic=True,
        provider_mappings={
            ProviderMapping(
                item_id="p", provider_instance="service", provider_domain="service", in_library=True
            )
        },
    )
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(return_value=playlist)
    mass.music.playlists.visible_to_caller.return_value = True
    mass.music.playlists.tracks = AsyncMock()
    rules = SmartPlaylistRules(source_uris=["library://playlist/1"], preserve_source_order=True)
    if stage == "validation":
        with pytest.raises(InvalidDataError, match="Dynamic playlists"):
            await plugin._validate_source_playlists(rules)
    else:
        with pytest.raises(MediaNotFoundError, match="None of the selected"):
            await plugin._evaluate_rules(rules)
    mass.music.playlists.tracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_playlist_dynamic_state_follows_the_rules() -> None:
    """The stored playlist follows the dynamic state of its rules, even with the same description."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    playlist = Playlist(
        item_id="1", provider="library", name="Saved", provider_mappings=set(), is_dynamic=True
    )
    playlist.metadata.description = "Same"
    mass.music.playlists.get_library_item = AsyncMock(return_value=playlist)
    mass.music.playlists.update_item_in_library = AsyncMock()
    await plugin._update_playlist_description("1", "Same", is_dynamic=False)
    stored = mass.music.playlists.update_item_in_library.call_args.args[1]
    assert stored.is_dynamic is False
    assert playlist.is_dynamic is True
    plugin._names_store = {}
    plugin._descriptions_store = {}
    cast("Any", plugin)._images_for = AsyncMock(return_value=UniqueList())
    ordered = await plugin._build_playlist(
        "ordered", SmartPlaylistRules(source_uris=["library://track/1"], preserve_source_order=True)
    )
    assert ordered.is_dynamic is True
    static = await plugin._build_playlist(
        "static",
        SmartPlaylistRules(
            source_uris=["library://album/1"], preserve_source_order=True, is_dynamic=False
        ),
    )
    assert static.is_dynamic is False


@pytest.mark.asyncio
async def test_selected_source_filters_keep_unknown_metadata() -> None:
    """AND/OR filter library identities while retaining unresolved external metadata."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    artist = ItemMapping(
        media_type=MediaType.ARTIST, item_id="10", provider="library", name="Artist"
    )
    matching = _library_track("1")
    matching.artists = UniqueList([artist])
    matching.metadata.genres = {"Rock"}
    different = _library_track("2")
    different.artists = UniqueList(
        [ItemMapping(media_type=MediaType.ARTIST, item_id="20", provider="library", name="Other")]
    )
    different.metadata.genres = {"Pop"}
    unknown = Track(
        item_id="ext",
        provider="service--1",
        name="External",
        provider_mappings={
            ProviderMapping(
                item_id="ext", provider_instance="service--1", provider_domain="service"
            )
        },
    )
    mass.music.get_controller.return_value.get_library_items_by_query = AsyncMock(
        return_value=[MagicMock(item_id="10", provider_mappings=[])]
    )
    mass.music.tracks.get_library_items_by_prov_id = AsyncMock(return_value=[])
    mass.music.genres.tracks_in_genres = AsyncMock(
        side_effect=lambda ids, _tracks: {("library", "1")} if ids else set()
    )
    mass.music.genres.library_items = AsyncMock(return_value=[])
    rules = SmartPlaylistRules(
        artist_ids=[10], genre_ids=[5], genre_names={5: "Rock"}, logic=LOGIC_AND
    )
    result = await plugin._filter_source_tracks([matching, different, unknown], rules, None)
    assert {track.item_id for track in result} == {"1", "ext"}
    rules.logic = LOGIC_OR
    different.artists = UniqueList([artist])
    result = await plugin._filter_source_tracks([matching, different, unknown], rules, None)
    assert {track.item_id for track in result} == {"1", "2", "ext"}


@pytest.mark.asyncio
async def test_selected_library_track_missing_metadata_remains_eligible() -> None:
    """Missing library artist, album and genre metadata is not a proven mismatch."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track = _library_track("1")
    mass.music.get_controller.return_value.get_library_items_by_query = AsyncMock(
        side_effect=lambda **kwargs: [
            MagicMock(item_id=str(item_id), provider_mappings=[])
            for item_id in kwargs["extra_query_params"]["source_filter_ids"]
        ]
    )
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    rules = SmartPlaylistRules(
        artist_ids=[10], album_ids=[20], genre_ids=[5], genre_names={5: "Rock"}
    )
    mass.music.genres.library_items = AsyncMock(return_value=[])
    assert await plugin._filter_source_tracks([track], rules, None) == [track]


@pytest.mark.asyncio
@pytest.mark.parametrize("available_ids", [[10, 20], [10], []])
async def test_selected_source_entity_filters_use_batch_lookups(available_ids: list[int]) -> None:
    """Missing artist filters are ignored without changing the saved rules."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track = _library_track("1")
    controller = mass.music.get_controller.return_value
    controller.db_table = "artists"
    controller.get_library_item = AsyncMock()
    controller.get_library_items_by_query = AsyncMock(
        return_value=[
            MagicMock(item_id=str(item_id), provider_mappings=[]) for item_id in available_ids
        ]
    )
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    rules = SmartPlaylistRules(artist_ids=[10, 20])
    assert await plugin._filter_source_tracks([track], rules, None) == [track]
    assert rules.artist_ids == [10, 20]
    controller.get_library_item.assert_not_awaited()
    controller.get_library_items_by_query.assert_awaited_once()
    assert set(
        controller.get_library_items_by_query.call_args.kwargs["extra_query_params"][
            "source_filter_ids"
        ]
    ) == {10, 20}


@pytest.mark.asyncio
@pytest.mark.parametrize("logic", [LOGIC_AND, LOGIC_OR])
async def test_missing_entity_filters_leave_other_filters_active(
    logic: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Deleted inclusions and exclusions are ignored without relaxing remaining rules."""
    mass = MagicMock()
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, MagicMock(domain="smart_playlist"), config, set())
    matching = _library_track("1")
    matching.artists = UniqueList(
        [ItemMapping(media_type=MediaType.ARTIST, item_id="10", provider="library", name="A")]
    )
    different = _library_track("2")
    different.artists = UniqueList(
        [ItemMapping(media_type=MediaType.ARTIST, item_id="20", provider="library", name="B")]
    )
    mass.music.get_controller.return_value.get_library_items_by_query = AsyncMock(
        side_effect=lambda **kwargs: [
            MagicMock(item_id=str(item_id), provider_mappings=[])
            for item_id in kwargs["extra_query_params"]["source_filter_ids"]
            if item_id == 10
        ]
    )
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    rules = SmartPlaylistRules(artist_ids=[10, 99], excluded_album_ids=[88], logic=logic)

    assert await plugin._filter_source_tracks([matching, different], rules, None) == [matching]
    assert rules.artist_ids == [10, 99]
    assert "99" in caplog.text
    assert "88" in caplog.text


@pytest.mark.asyncio
async def test_source_id_collection_yields_before_library_lookup() -> None:
    """Collecting source identifiers allows other event-loop tasks to run."""
    mass = MagicMock()
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, MagicMock(domain="smart_playlist"), config, set())
    track = _library_track("1")
    track.provider = "service"
    scheduled = asyncio.Event()

    async def lookup(**_kwargs: Any) -> None:
        assert scheduled.is_set()
        raise RuntimeError("lookup reached")

    async def set_event() -> None:
        scheduled.set()

    mass.music.tracks.get_library_items_by_prov_id = AsyncMock(side_effect=lookup)
    task = asyncio.create_task(set_event())
    with pytest.raises(RuntimeError, match="lookup reached"):
        await plugin._filter_source_tracks([track], SmartPlaylistRules(), None)
    await task


@pytest.mark.asyncio
async def test_public_source_playlist_requires_library() -> None:
    """An unsaved provider playlist cannot trigger an unbounded catalogue fetch."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(return_value=None)
    mass.music.playlists.tracks = AsyncMock()
    with pytest.raises(UnsupportedFeaturedException, match="saved in the library"):
        await plugin._tracks_for_source("service://playlist/1")
    mass.music.playlists.tracks.assert_not_awaited()
    with pytest.raises(UnsupportedFeaturedException, match="saved in the library"):
        await plugin.create_smart_playlist("Test", {"source_uris": ["service://playlist/1"]})
    mass.music.playlists.add_item_to_library.assert_not_called()


@pytest.mark.asyncio
async def test_selected_library_track_uses_current_metadata() -> None:
    """A selected library track is read afresh instead of from the source cache."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track = _library_track("1")
    mass.music.get_item_by_uri = AsyncMock(return_value=track)
    cast("Any", plugin)._cached_source_track = AsyncMock()
    assert await plugin._tracks_for_source("library://track/1") == [track]
    cast("Any", plugin)._cached_source_track.assert_not_awaited()


@pytest.mark.asyncio
async def test_selected_provider_track_cache_uses_resolved_instance() -> None:
    """A provider-domain source does not reuse another serving account's track."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track = _library_track("1")
    mass.music.resolve_visible_provider.return_value.instance_id = "service--account"
    cast("Any", plugin)._cached_source_track = AsyncMock(return_value=track)
    await plugin._tracks_for_source("service://track/1")
    cast("Any", plugin)._cached_source_track.assert_awaited_once_with(
        "service--account://track/1", None
    )


@pytest.mark.asyncio
async def test_selected_dynamic_library_playlist_requests_a_fresh_sample() -> None:
    """A dynamic source playlist is refreshed when the selected pool is evaluated."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    playlist = Playlist(
        item_id="1",
        provider="library",
        name="Dynamic",
        is_dynamic=True,
        provider_mappings={
            ProviderMapping(
                item_id="1", provider_instance="builtin", provider_domain="builtin", in_library=True
            )
        },
    )
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(return_value=playlist)
    mass.music.playlists.visible_to_caller.return_value = True
    mass.music.playlists.tracks = AsyncMock(return_value=[])
    await plugin._tracks_for_source("library://playlist/1")
    mass.music.playlists.tracks.assert_awaited_once_with(
        "1", "library", allow_dynamic_tracks=True, limit=0
    )


@pytest.mark.asyncio
async def test_selected_playlist_is_rejected_when_not_visible() -> None:
    """A private library playlist cannot be used through its provider URI."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    playlist = Playlist(item_id="1", provider="library", name="Private", provider_mappings=set())
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(return_value=playlist)
    mass.music.playlists.visible_to_caller.return_value = False
    with pytest.raises(MediaNotFoundError):
        await plugin._tracks_for_source("service://playlist/1")


@pytest.mark.asyncio
async def test_smart_playlist_source_cycle_is_rejected() -> None:
    """A smart playlist cannot recursively evaluate itself."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    plugin._rules_store = {"one": SmartPlaylistRules(source_uris=["library://playlist/1"])}

    async def recursive_sample(*_args: Any) -> list[Track]:
        return await plugin.get_playlist_tracks("one")

    cast("Any", plugin)._playlist_sample = recursive_sample
    with pytest.raises(InvalidDataError, match="cycle"):
        await plugin.get_playlist_tracks("one")


@pytest.mark.asyncio
async def test_indirect_smart_playlist_source_cycle_is_rejected() -> None:
    """Cycles spanning several smart playlists cannot recurse indefinitely."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    plugin._rules_store = {
        "one": SmartPlaylistRules(source_uris=["library://playlist/2"]),
        "two": SmartPlaylistRules(source_uris=["library://playlist/1"]),
    }

    async def recursive_sample(playlist_id: str, _rules: SmartPlaylistRules) -> list[Track]:
        return await plugin.get_playlist_tracks("two" if playlist_id == "one" else "one")

    cast("Any", plugin)._playlist_sample = recursive_sample
    with pytest.raises(InvalidDataError, match="cycle"):
        await plugin.get_playlist_tracks("one")


@pytest.mark.asyncio
async def test_smart_playlist_source_cycle_through_listing_cache_is_rejected() -> None:
    """A fixed smart playlist that includes itself fails instead of awaiting its own listing."""
    mass = MagicMock()
    mass.cache.get = AsyncMock(return_value=None)
    config = MagicMock(instance_id="smart_playlist")
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, MagicMock(domain="smart_playlist"), config, set())
    plugin._rules_store = {
        "one": SmartPlaylistRules(source_uris=["library://playlist/1"], is_dynamic=False)
    }
    playlist = Playlist(
        item_id="1",
        provider="library",
        name="Self",
        provider_mappings={
            ProviderMapping(
                item_id="one",
                provider_domain="smart_playlist",
                provider_instance="smart_playlist",
                in_library=True,
            )
        },
    )
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(return_value=playlist)
    mass.music.playlists.visible_to_caller.return_value = True

    async def assemble() -> Listing[Track]:
        return Listing(await plugin.get_playlist_tracks("one"))

    async def playlist_tracks(item_id: str, *_args: Any, **_kwargs: Any) -> list[Track]:
        return await cached_listing(
            mass,
            ListingType.PLAYLIST_TRACKS,
            f"library://playlist/{item_id}",
            assemble,
            item_type=Track,
        )

    mass.music.playlists.tracks = playlist_tracks

    async def sample(*_args: Any) -> list[Track]:
        return await plugin._tracks_for_source("library://playlist/1")

    cast("Any", plugin)._playlist_sample = sample
    with pytest.raises(SmartPlaylistCycleError):
        await asyncio.wait_for(mass.music.playlists.tracks("1", "library"), timeout=5)


@pytest.mark.asyncio
async def test_entity_filters_match_artists_identified_by_service_domain() -> None:
    """Artist rules also match tracks whose artists carry the service's domain."""
    mass = MagicMock()
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, MagicMock(domain="smart_playlist"), config, set())

    def service_track(item_id: str, artist_id: str) -> Track:
        return Track(
            item_id=item_id,
            provider="apple_music--1",
            name=item_id,
            artists=UniqueList(
                [
                    ItemMapping(
                        media_type=MediaType.ARTIST,
                        item_id=artist_id,
                        provider="apple_music",
                        name=artist_id,
                    )
                ]
            ),
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_instance="apple_music--1",
                    provider_domain="apple_music",
                )
            },
        )

    excluded = service_track("t1", "a1")
    other = service_track("t2", "a2")
    artist = MagicMock(
        item_id="10",
        provider_mappings=[
            ProviderMapping(
                item_id="a1", provider_instance="apple_music--1", provider_domain="apple_music"
            )
        ],
    )
    mass.music.get_controller.return_value.get_library_items_by_query = AsyncMock(
        return_value=[artist]
    )
    mass.music.tracks.get_library_items_by_prov_id = AsyncMock(return_value=[])
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())

    excluding = SmartPlaylistRules(excluded_artist_ids=[10])
    assert await plugin._filter_source_tracks([excluded, other], excluding, None) == [other]
    including = SmartPlaylistRules(artist_ids=[10])
    assert await plugin._filter_source_tracks([excluded, other], including, None) == [excluded]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        MediaNotFoundError("gone"),
        UnsupportedFeaturedException("not saved"),
        TimeoutError("timeout"),
        ConnectionError("offline"),
        InvalidDataError("invalid provider data"),
    ],
)
async def test_selected_sources_continue_after_unavailable_source(
    caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """An inaccessible source is logged without discarding the other selected sources."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track = _library_track("1")
    cast("Any", plugin)._tracks_for_source = AsyncMock(side_effect=[error, [track]])
    cast("Any", plugin)._filter_source_tracks = AsyncMock(return_value=[track])
    rules = SmartPlaylistRules(source_uris=["library://playlist/1", "library://track/1"])
    assert await plugin._evaluate_sources(rules, None) == [track]
    assert "Cannot use smart playlist source" in caplog.text
    assert mass.cache.handle_refresh.call_args_list == [((False,), {}), ((False,), {})]


@pytest.mark.asyncio
async def test_cycle_is_not_skipped_as_a_provider_error() -> None:
    """A source cycle still fails even when another source could be played."""
    mass = MagicMock()
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, MagicMock(domain="smart_playlist"), config, set())
    cast("Any", plugin)._tracks_for_source = AsyncMock(side_effect=SmartPlaylistCycleError("cycle"))
    with pytest.raises(InvalidDataError, match="cycle"):
        await plugin._evaluate_sources(
            SmartPlaylistRules(source_uris=["library://playlist/1", "library://track/2"]), None
        )


@pytest.mark.asyncio
async def test_source_lookup_uses_cache_during_refresh() -> None:
    """Source lookups use cached data and restore the caller's refresh context."""
    mass = MagicMock()
    mass.cache.handle_refresh.side_effect = lambda bypass: CacheController.handle_refresh(
        mass.cache, bypass
    )
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, MagicMock(domain="smart_playlist"), config, set())

    async def lookup(*_args: Any, **_kwargs: Any) -> list[Track]:
        assert BYPASS_CACHE.get() is False
        return []

    cast("Any", plugin)._tracks_for_source = lookup
    token = BYPASS_CACHE.set(True)
    try:
        assert (
            await plugin._evaluate_sources(
                SmartPlaylistRules(source_uris=["library://track/1"]), None
            )
            == []
        )
        assert BYPASS_CACHE.get() is True
    finally:
        BYPASS_CACHE.reset(token)


@pytest.mark.asyncio
async def test_visible_library_sources_are_batched_across_playlists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only visible and existing library items are returned by the batched lookup."""
    mass = MagicMock()
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, MagicMock(domain="smart_playlist"), config, set())
    _mock_current_user(
        monkeypatch, lambda: User(user_id="guest", username="guest", role=UserRole.USER)
    )
    visible = _library_track("1")
    hidden = _library_track("2")
    mass.music.get_controller.return_value.get_library_items_by_query = AsyncMock(
        return_value=[visible, hidden]
    )
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.has_visible_source",
        lambda _mass, mappings, _user: mappings is visible.provider_mappings,
    )
    result = await plugin._visible_library_sources(
        [
            SmartPlaylistRules(source_uris=["library://track/1", "library://track/2"]),
            SmartPlaylistRules(source_uris=["library://track/1", "library://track/3"]),
        ]
    )
    assert result == {MediaType.TRACK: {"1"}}
    query = mass.music.get_controller.return_value.get_library_items_by_query
    query.assert_awaited_once()
    assert set(query.await_args.kwargs["extra_query_params"]["source_ids"]) == {"1", "2", "3"}


@pytest.mark.asyncio
async def test_ordered_sources_skip_a_playlist_that_became_dynamic(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A newly dynamic source does not prevent other sources from playing."""
    mass = MagicMock()
    manifest = MagicMock(domain="smart_playlist")
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track = _library_track("1")
    playlist = Playlist(
        item_id="1",
        provider="library",
        name="Dynamic",
        is_dynamic=True,
        provider_mappings={
            ProviderMapping(
                item_id="p", provider_instance="service", provider_domain="service", in_library=True
            )
        },
    )
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(return_value=playlist)
    mass.music.playlists.visible_to_caller.return_value = True
    mass.music.get_item_by_uri = AsyncMock(return_value=track)
    cast("Any", plugin)._filter_source_tracks = AsyncMock(return_value=[track])
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.source_evaluator.random.shuffle", lambda _: None
    )
    rules = SmartPlaylistRules(
        source_uris=["library://playlist/1", "library://track/1"],
        preserve_source_order=True,
    )

    assert await plugin._evaluate_sources(rules, None) == [track]
    assert "Dynamic playlists cannot be used" in caplog.text


@pytest.mark.asyncio
async def test_selected_sources_combine_provider_track_album_and_saved_playlist() -> None:
    """Individual provider tracks and albums combine with saved playlist tracks."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track, album_track, playlist_track = (_library_track(str(i)) for i in range(1, 4))
    album = Album(item_id="a", provider="service", name="Album", provider_mappings=set())
    playlist = Playlist(
        item_id="3",
        provider="library",
        name="Playlist",
        provider_mappings={
            ProviderMapping(
                item_id="p", provider_instance="service", provider_domain="service", in_library=True
            )
        },
    )
    cast("Any", plugin)._cached_source_track = AsyncMock(return_value=track)
    mass.music.get_item_by_uri = AsyncMock(return_value=album)
    mass.music.albums.tracks = AsyncMock(return_value=[album_track])
    mass.music.playlists.get_visible_library_item_by_prov_id = AsyncMock(return_value=playlist)
    mass.music.playlists.visible_to_caller.return_value = True
    mass.music.playlists.tracks = AsyncMock(return_value=[playlist_track])
    cast("Any", plugin)._filter_source_tracks = AsyncMock(
        side_effect=lambda tracks, _rules, _providers: tracks
    )
    rules = SmartPlaylistRules(
        source_uris=["service://track/t", "service://album/a", "service://playlist/p"]
    )

    assert await plugin._evaluate_sources(rules, None) == [track, album_track, playlist_track]
    mass.music.albums.tracks.assert_awaited_once_with("a", "service", limit=0)
    mass.music.playlists.tracks.assert_awaited_once_with(
        "3", "library", allow_dynamic_tracks=False, limit=0
    )


@pytest.mark.asyncio
async def test_selected_sources_do_not_fall_back_to_library_when_unavailable() -> None:
    """A missing source cannot turn a source playlist into an unrestricted library playlist."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    cast("Any", plugin)._tracks_for_source = AsyncMock(side_effect=MediaNotFoundError("gone"))
    cast("Any", plugin)._get_library_tracks = AsyncMock()
    with pytest.raises(MediaNotFoundError, match="None of the selected"):
        await plugin._evaluate_rules(SmartPlaylistRules(source_uris=["library://playlist/1"]))
    cast("Any", plugin)._get_library_tracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_cache_not_served_after_playlist_access_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sample cached with a now-private source is not returned to the user."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    _mock_current_user(
        monkeypatch,
        lambda: MagicMock(user_id="user"),
    )
    _mock_visible_sources(
        monkeypatch,
        lambda _mass, _user: None,
    )
    rules = SmartPlaylistRules(source_uris=["library://playlist/1", "library://playlist/2"])
    visible = SmartPlaylistRules(source_uris=["library://playlist/2"])
    cast("Any", plugin)._for_current_user = AsyncMock(return_value=visible)
    cast("Any", plugin)._cached_dynamic_sample = AsyncMock(return_value=[_library_track("1")])
    cast("Any", plugin)._evaluate_rules = AsyncMock(return_value=[_library_track("2")])
    result = await plugin._playlist_sample("smart", rules)
    assert [track.item_id for track in result] == ["2"]
    cast("Any", plugin)._cached_dynamic_sample.assert_not_awaited()


@pytest.mark.asyncio
async def test_selected_sources_recheck_nested_sources_on_each_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached outer sample cannot retain tracks from a now-hidden nested source."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    _mock_current_user(
        monkeypatch,
        lambda: MagicMock(user_id="user"),
    )
    _mock_visible_sources(
        monkeypatch,
        lambda _mass, _user: None,
    )
    rules = SmartPlaylistRules(source_uris=["library://playlist/1"])
    cast("Any", plugin)._for_current_user = AsyncMock(return_value=rules)
    cast("Any", plugin)._evaluate_rules = AsyncMock(
        side_effect=[[_library_track("1")], [_library_track("2")]]
    )
    assert (await plugin._playlist_sample("smart", rules))[0].item_id == "1"
    assert (await plugin._playlist_sample("smart", rules))[0].item_id == "2"
    assert cast("Any", plugin)._evaluate_rules.await_count == 2


@pytest.mark.asyncio
async def test_selected_sources_apply_external_album_type() -> None:
    """Known external album types are filtered; an unknown type remains eligible."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    track = Track(
        item_id="1",
        provider="service--1",
        name="Track",
        provider_mappings={
            ProviderMapping(item_id="1", provider_instance="service--1", provider_domain="service")
        },
        album=Album(
            item_id="1",
            provider="service--1",
            name="Single",
            album_type=AlbumType.SINGLE,
            provider_mappings=set(),
        ),
    )
    mass.music.tracks.get_library_items_by_prov_id = AsyncMock(return_value=[])
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    cast("Any", plugin)._get_album_ids_for_types = AsyncMock(return_value=set())
    rules = SmartPlaylistRules(album_types=[AlbumType.ALBUM.value])
    assert await plugin._filter_source_tracks([track], rules, None) == []
    assert isinstance(track.album, Album)
    track.album.album_type = AlbumType.UNKNOWN
    assert await plugin._filter_source_tracks([track], rules, None) == [track]


@pytest.mark.asyncio
async def test_selected_source_prefers_library_genre_over_provider_metadata() -> None:
    """An existing library genre assignment takes precedence over provider metadata."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    mapping = ProviderMapping(
        item_id="1", provider_instance="service--1", provider_domain="service"
    )
    external = Track(item_id="1", provider="service--1", name="Track", provider_mappings={mapping})
    external.metadata.genres = {"Rock"}
    library = Track(item_id="7", provider="library", name="Track", provider_mappings={mapping})
    library.metadata.genres = {"Pop"}
    mass.music.tracks.get_library_items_by_prov_id = AsyncMock(return_value=[library])
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    mass.music.genres.library_items = AsyncMock(return_value=[])
    rules = SmartPlaylistRules(genre_ids=[5], genre_names={5: "Rock"})
    assert await plugin._filter_source_tracks([external], rules, None) == []


@pytest.mark.asyncio
async def test_selected_sources_require_a_positive_favorite(tmp_path: Any) -> None:
    """Unrated provider tracks do not satisfy the favorites-only condition."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    mass = cast("Any", plugin.mass)
    mass.music.tracks.get_library_items_by_prov_id = AsyncMock(return_value=[])
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    track = Track(item_id="1", provider="service--1", name="Track", provider_mappings=set())
    rules = SmartPlaylistRules(favorites_only=True)
    assert await plugin._filter_source_tracks([track], rules, None) == []
    track.favorite = True
    assert await plugin._filter_source_tracks([track], rules, None) == [track]


@pytest.mark.asyncio
async def test_selected_sources_exclude_resolved_library_track(tmp_path: Any) -> None:
    """An excluded library URI also excludes the provider version of the track."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    mass = cast("Any", plugin.mass)
    mapping = ProviderMapping(
        item_id="1", provider_instance="service--1", provider_domain="service"
    )
    external = Track(item_id="1", provider="service--1", name="Track", provider_mappings={mapping})
    library = Track(item_id="7", provider="library", name="Track", provider_mappings={mapping})
    mass.music.tracks.get_library_items_by_prov_id = AsyncMock(return_value=[library])
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    assert library.uri is not None
    rules = SmartPlaylistRules(excluded_track_uris=[library.uri])
    assert await plugin._filter_source_tracks([external], rules, None) == []


@pytest.mark.asyncio
async def test_selected_sources_distinguish_album_genres_from_unknown(tmp_path: Any) -> None:
    """Known nonmatching DB album genres reject tracks even without track metadata."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    mass = cast("Any", plugin.mass)
    known, unknown = _library_track("1"), _library_track("2")
    mass.music.genres.library_items = AsyncMock(
        return_value=[
            Genre(item_id="5", provider="library", name="Rock", provider_mappings=set()),
            Genre(item_id="6", provider="library", name="Pop", provider_mappings=set()),
        ]
    )
    mass.music.genres.tracks_in_genres = AsyncMock(
        side_effect=lambda ids, _tracks: {("library", "1")} if 6 in ids else set()
    )
    rules = SmartPlaylistRules(genre_ids=[5], genre_names={5: "Rock"})
    assert await plugin._filter_source_tracks([known, unknown], rules, None) == [unknown]
    mass.music.genres.library_items.assert_awaited_once_with(limit=0, hide_empty=False)


@pytest.mark.asyncio
async def test_selected_sources_apply_library_album_types_best_effort(tmp_path: Any) -> None:
    """Known library types are filtered while unknown types remain eligible."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    mass = cast("Any", plugin.mass)
    albums = [
        Album(
            item_id=str(index),
            provider="library",
            name=album_type.value,
            album_type=album_type,
            provider_mappings=set(),
        )
        for index, album_type in enumerate(
            [AlbumType.ALBUM, AlbumType.SINGLE, AlbumType.UNKNOWN], 1
        )
    ]
    tracks = [_library_track(album.item_id) for album in albums]
    for track, album in zip(tracks, albums, strict=True):
        track.album = ItemMapping.from_item(album)
    mass.music.albums.get_library_items_by_query = AsyncMock(return_value=albums)
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    rules = SmartPlaylistRules(
        album_types=[AlbumType.ALBUM.value], excluded_album_types=[AlbumType.SINGLE.value]
    )
    assert await plugin._filter_source_tracks(tracks, rules, None) == [tracks[0], tracks[2]]
    mass.music.albums.get_library_items_by_query.assert_awaited_once()


@pytest.mark.asyncio
async def test_folder_tracks_browses_recursively() -> None:
    """Folder tracks come from browsing the folders and their subfolders."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    root, sub = "filesystem_local--abc://Rock", "filesystem_local--abc://Rock/Classic"
    gone = "filesystem_local--abc://Deleted"
    listings: dict[str, list[Any]] = {
        root: [
            BrowseFolder(item_id="back", provider="x", path="filesystem_local--abc://", name=".."),
            BrowseFolder(item_id="Rock/Classic", provider="x", path=sub, name="Classic"),
            _library_track("1"),
            # not in the library (yet), so no smart playlist can hold it
            ItemMapping(media_type=MediaType.TRACK, item_id="new.mp3", provider="x", name="new"),
        ],
        # more than one page of a browse listing
        sub: [_library_track(str(i)) for i in range(2, 602)],
    }

    async def browse(path: str, *, limit: int = 500) -> list[Any]:
        if path == gone:
            raise FileNotFoundError(path)
        if path not in listings:
            msg = "hidden"
            raise InsufficientPermissions(msg)
        return listings[path][:limit] if limit else listings[path]

    mass.music.browse = AsyncMock(side_effect=browse)

    tracks = await plugin._folder_tracks([root, sub, gone, "filesystem_local--hidden://Diary"])
    assert {t.item_id for t in tracks} == {str(i) for i in range(1, 602)}
    # the subfolder is in the rule and under the folder, yet browsed once
    assert [c.args[0] for c in mass.music.browse.call_args_list].count(sub) == 1
    # the parent entry is not followed
    assert "filesystem_local--abc://" not in [c.args[0] for c in mass.music.browse.call_args_list]

    # a parent full of explicit tracks still leaves the clean ones of its subfolder in
    explicit_tracks = [_library_track("e1"), _library_track("e2")]
    for track in explicit_tracks:
        track.metadata.explicit = True
    listings[root] = [*explicit_tracks, listings[root][1]]
    listings[sub] = [_library_track("clean")]
    assert [t.item_id for t in await plugin._folder_tracks([root], False)] == ["clean"]

    # a background refresh has no user for browse to check, only the user's sources
    mass.music.browse.reset_mock()
    assert await plugin._folder_tracks([root], None, ["filesystem_local--other"]) == []
    mass.music.browse.assert_not_called()


@pytest.mark.asyncio
async def test_rules_hide_folders_on_hidden_music_sources(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Folders on sources hidden from the user are left out of responses but kept on save."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    playlist = Playlist(
        item_id="1",
        provider="library",
        name="Visible",
        provider_mappings={
            ProviderMapping(
                item_id="abc",
                provider_domain="smart_playlist",
                provider_instance=plugin.instance_id,
            )
        },
    )

    async def visible_playlists(_provider: str) -> AsyncIterator[Playlist]:
        yield playlist

    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=playlist)
    monkeypatch.setattr(plugin, "_update_playlist_description", AsyncMock())
    mass.music.playlists.iter_library_items_by_prov_id = visible_playlists
    shared, private = "filesystem_local--shared://80s", "filesystem_local--private://Diary"
    plugin._rules_store["abc"] = SmartPlaylistRules(folder_paths=[private, shared])
    set_music_source_access(
        mass,
        {
            "filesystem_local--shared": None,
            "filesystem_local--private": ProviderAccess(
                owner="user-a", sharing=ProviderSharing.PRIVATE
            ),
        },
    )
    guest = User(user_id="user-b", username="user-b", role=UserRole.GUEST)
    _mock_current_user(monkeypatch, lambda: guest)

    rules = await plugin.get_smart_playlist_rules("abc")
    assert rules is not None
    assert rules["folder_paths"] == [shared]
    [listed] = await plugin.list_smart_playlists()
    assert listed["rules"]["folder_paths"] == [shared]
    assert "Diary" not in listed["summary"]

    # an unchanged save keeps the stored order, so it is no rule change
    await plugin.update_smart_playlist_rules("abc", {"folder_paths": [shared]})
    assert plugin._rules_store["abc"].folder_paths == [private, shared]
    await plugin.update_smart_playlist_rules("abc", {"folder_paths": []})
    assert plugin._rules_store["abc"].folder_paths == [private]


@pytest.mark.asyncio
async def test_folder_sources_hide_and_preserve_inaccessible_sources(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Source folders obey visibility without deleting hidden choices on save."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(plugin, "_update_playlist_description", AsyncMock())
    shared = "filesystem_local--shared://Music"
    private = "filesystem_local--private://Books"
    plugin._rules_store["abc"] = SmartPlaylistRules(source_folder_paths=[shared, private])
    set_music_source_access(
        mass,
        {
            "filesystem_local--shared": None,
            "filesystem_local--private": ProviderAccess(
                owner="user-a", sharing=ProviderSharing.PRIVATE
            ),
        },
    )
    guest = User(user_id="user-b", username="user-b", role=UserRole.GUEST)
    _mock_current_user(monkeypatch, lambda: guest)
    rules = await plugin.get_smart_playlist_rules("abc")
    assert rules is not None
    assert rules["source_folder_paths"] == [shared]
    with pytest.raises(InsufficientPermissions):
        await plugin.update_smart_playlist_rules(
            "abc", {"source_folder_paths": [shared], "preserve_source_order": True}
        )
    await plugin.update_smart_playlist_rules("abc", {"source_folder_paths": [shared]})
    assert plugin._rules_store["abc"].source_folder_paths == [shared, private]
    plugin._rules_store["abc"].source_folder_paths = [private]
    with pytest.raises(InsufficientPermissions):
        await plugin.get_smart_playlist_rules("abc")
    with pytest.raises(MediaNotFoundError):
        await plugin._evaluate_rules(plugin._rules_store["abc"])


@pytest.mark.asyncio
async def test_rules_cannot_enable_ordering_with_hidden_sources(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mode switch cannot validate a hidden dynamic playlist on behalf of another user."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    hidden_uri = "library://playlist/9"
    source_uri = "service--1://track/1"
    stored = SmartPlaylistRules(source_uris=[hidden_uri, source_uri])
    await plugin._save_rules("abc", stored)
    monkeypatch.setattr(
        plugin,
        "_for_current_user",
        AsyncMock(return_value=SmartPlaylistRules(source_uris=[source_uri])),
    )
    with pytest.raises(InsufficientPermissions):
        await plugin.update_smart_playlist_rules(
            "abc", {"source_uris": [source_uri], "preserve_source_order": True}
        )
    assert plugin._rules_store["abc"] is stored
    await plugin.update_smart_playlist_rules("abc", {"source_uris": [source_uri]})
    assert plugin._rules_store["abc"].source_uris == [hidden_uri, source_uri]


@pytest.mark.asyncio
async def test_rules_check_playlist_visibility_and_management(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rules follow playlist visibility and ownership even when the description is unchanged."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    user = User(user_id="viewer", username="viewer", role=UserRole.USER)
    _mock_current_user(monkeypatch, lambda: user)
    monkeypatch.setattr(
        "music_assistant.controllers.music.media.playlists.get_current_user", lambda: user
    )
    controller = PlaylistController(plugin.mass)
    provider = MagicMock(instance_id=plugin.instance_id, available=True, type=ProviderType.PLUGIN)
    mass.get_provider = MagicMock(
        side_effect=lambda instance_id, **_kwargs: (
            provider if instance_id == plugin.instance_id else None
        )
    )
    mass.music.playlists.visible_to_caller.side_effect = controller.visible_to_caller
    mass.music.playlists.check_edit_allowed.side_effect = controller.check_edit_allowed

    def playlist(item_id: str, owner: str, sharing: ProviderSharing) -> Playlist:
        return Playlist(
            item_id=item_id,
            provider="library",
            name=item_id,
            access=PlaylistAccess(owner=owner, sharing=sharing),
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain="smart_playlist",
                    provider_instance=plugin.instance_id,
                )
            },
        )

    owned = playlist("owned", "viewer", ProviderSharing.PRIVATE)
    shared = playlist("shared", "other", ProviderSharing.EVERYONE)
    private = playlist("private", "other", ProviderSharing.PRIVATE)
    entries = {item.item_id: item for item in (owned, shared, private)}
    for item_id in (*entries, "orphan"):
        plugin._rules_store[item_id] = SmartPlaylistRules()
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(
        side_effect=lambda item_id, _provider: entries.get(item_id)
    )

    async def library_playlists(_provider: str) -> AsyncIterator[Playlist]:
        for item in entries.values():
            yield item

    mass.music.playlists.iter_library_items_by_prov_id = library_playlists
    save = AsyncMock(return_value=None)
    monkeypatch.setattr(plugin, "_save_rules_update", save)

    assert await plugin.get_smart_playlist_rules("owned") is not None
    assert await plugin.get_smart_playlist_rules("shared") is not None
    assert {item["playlist_id"] for item in await plugin.list_smart_playlists()} == {
        "owned",
        "shared",
    }
    for item_id in ("private", "orphan"):
        assert await plugin.get_smart_playlist_rules(item_id) is None
        with pytest.raises(MediaNotFoundError):
            await plugin.update_smart_playlist_rules(item_id, {})
    with pytest.raises(InsufficientPermissions):
        await plugin.update_smart_playlist_rules("shared", {})
    save.assert_not_awaited()
    await plugin.update_smart_playlist_rules("owned", {})
    save.assert_awaited_once()


@pytest.mark.asyncio
async def test_clean_missing_sources_preserves_private_and_offline_sources(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cleanup removes confirmed missing and unfollowed sources, never exposing private names."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=MagicMock())
    guest = User(user_id="guest", username="guest", role=UserRole.USER)
    _mock_current_user(monkeypatch, lambda: guest)
    missing = "library://playlist/7"
    private = "library://playlist/8"
    offline = "service--offline://playlist/9"
    visible = "library://track/10"
    unfollowed = "library://playlist/11"
    stored = SmartPlaylistRules(
        source_uris=[missing, private, offline, visible, unfollowed],
        source_names={
            missing: "Deleted",
            private: "Private",
            offline: "Offline",
            visible: "Track",
            unfollowed: "Unfollowed",
        },
    )
    plugin._rules_store["abc"] = stored
    monkeypatch.setattr(
        plugin, "_source_library_playlist", AsyncMock(side_effect=MediaNotFoundError)
    )
    mass.music.get_item_by_uri = AsyncMock(return_value=_library_track("10"))
    mass.music.resolve_visible_provider.side_effect = ProviderUnavailableError
    controller = MagicMock()
    controller.get_library_items_by_query = AsyncMock(return_value=[_library_track("10")])
    mass.music.playlists.get_library_items_by_query = AsyncMock(return_value=[])

    def _library_playlist(item_id: str, _provider: str) -> Playlist | None:
        if item_id == "7":
            return None
        return Playlist(
            item_id=item_id,
            provider="library",
            name=item_id,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_instance="service",
                    provider_domain="service",
                    in_library=item_id != "11",
                )
            },
        )

    controller.get_library_item_by_prov_id = AsyncMock(side_effect=_library_playlist)
    mass.music.get_controller.return_value = controller
    save = AsyncMock(return_value=None)
    monkeypatch.setattr(plugin, "_save_rules_update", save)
    monkeypatch.setattr(plugin, "_schedule_ai_description_refresh", MagicMock())

    before = await plugin.get_smart_playlist_edit_rules("abc")
    assert before["source_uris"] == [visible]
    assert before["source_names"] == {visible: "Track"}
    await plugin.clean_missing_sources("abc", {"source_uris": [visible]})
    assert save.await_args is not None
    updated = save.await_args.args[1]
    assert updated.source_uris == [private, offline, visible]
    assert updated.source_names == {private: "Private", offline: "Offline", visible: "Track"}
    assert stored.source_uris == [missing, private, offline, visible, unfollowed]
    assert stored.source_names[missing] == "Deleted"
    assert not any(
        call.args[0] == "9" for call in controller.get_library_item_by_prov_id.await_args_list
    )


@pytest.mark.asyncio
async def test_clean_all_missing_sources_requires_replacement(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last source cannot be removed without atomically adding a visible replacement."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=MagicMock())
    _mock_current_user(
        monkeypatch, lambda: User(user_id="guest", username="guest", role=UserRole.USER)
    )
    missing = "library://playlist/7"
    stored = SmartPlaylistRules(source_uris=[missing], source_names={missing: "Deleted"})
    plugin._rules_store["abc"] = stored
    monkeypatch.setattr(
        plugin, "_source_library_playlist", AsyncMock(side_effect=MediaNotFoundError)
    )
    mass.music.get_item_by_uri = AsyncMock(return_value=_library_track("10"))
    mass.music.playlists.get_library_items_by_query = AsyncMock(return_value=[])
    controller = MagicMock()
    controller.get_library_item_by_prov_id = AsyncMock(return_value=None)
    mass.music.get_controller.return_value = controller
    save = AsyncMock(return_value=None)
    monkeypatch.setattr(plugin, "_save_rules_update", save)
    monkeypatch.setattr(plugin, "_schedule_ai_description_refresh", MagicMock())

    with pytest.raises(InsufficientPermissions):
        await plugin.get_smart_playlist_rules("abc")
    edit_rules = await plugin.get_smart_playlist_edit_rules("abc")
    assert edit_rules["source_uris"] == []
    assert edit_rules["source_names"] == {}
    with pytest.raises(InvalidDataError):
        await plugin.clean_missing_sources("abc", {})
    save.assert_not_awaited()
    controller.get_library_item_by_prov_id.assert_not_awaited()
    await plugin.clean_missing_sources("abc", {"source_uris": ["library://track/10"]})
    assert save.await_args is not None
    assert save.await_args.args[1].source_uris == ["library://track/10"]
    assert stored.source_uris == [missing]


@pytest.mark.asyncio
async def test_cleanup_rejects_unsupported_replacement_source(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cleanup cannot replace a source with an unsupported media type."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=MagicMock())
    plugin._rules_store["abc"] = SmartPlaylistRules(source_uris=["library://playlist/7"])
    save = AsyncMock()
    monkeypatch.setattr(plugin, "_save_rules_update", save)

    with pytest.raises(InvalidDataError, match="Unsupported smart playlist source"):
        await plugin.clean_missing_sources("abc", {"source_uris": ["library://artist/1"]})
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_checks_edit_permission_before_source_lookup(tmp_path: Any) -> None:
    """A user who cannot edit a playlist cannot inspect or alter its sources."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=MagicMock())
    mass.music.playlists.check_edit_allowed.side_effect = InsufficientPermissions
    plugin._rules_store["abc"] = SmartPlaylistRules(source_uris=["library://playlist/7"])
    with pytest.raises(InsufficientPermissions):
        await plugin.get_smart_playlist_edit_rules("abc")
    with pytest.raises(InsufficientPermissions):
        await plugin.clean_missing_sources("abc", {})
    mass.music.get_controller.assert_not_called()


@pytest.mark.asyncio
async def test_source_playlists_of_all_smart_playlists_are_looked_up_in_one_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Listing smart playlists looks up their source playlists per provider, not per playlist."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    _mock_current_user(
        monkeypatch, lambda: User(user_id="guest", username="guest", role=UserRole.USER)
    )
    _mock_visible_sources(monkeypatch, lambda *_args: None)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.has_visible_source",
        lambda *_args: True,
    )

    def _playlist(item_id: str, provider_item_id: str, in_library: bool = True) -> Playlist:
        return Playlist(
            item_id=item_id,
            provider="library",
            name=item_id,
            provider_mappings={
                ProviderMapping(
                    item_id=provider_item_id,
                    provider_instance="service",
                    provider_domain="service",
                    in_library=in_library,
                )
            },
        )

    playlists = mass.music.playlists
    playlists.visible_to_caller.return_value = True
    playlists.get_library_items_by_query = AsyncMock(
        return_value=[_playlist("1", "a"), _playlist("2", "b", in_library=False)]
    )
    playlists.get_library_items_by_prov_id = AsyncMock(
        return_value=[_playlist("3", "c"), _playlist("4", "d")]
    )
    rules_list = [
        SmartPlaylistRules(source_uris=["library://playlist/1", "service://playlist/c"]),
        SmartPlaylistRules(source_uris=["library://playlist/2", "service://playlist/d"]),
    ]

    visible = await plugin._visible_library_sources(rules_list)

    assert visible[MediaType.PLAYLIST] == {
        "library://playlist/1",
        "service://playlist/c",
        "service://playlist/d",
    }
    playlists.get_library_items_by_query.assert_awaited_once()
    playlists.get_library_items_by_prov_id.assert_awaited_once()
