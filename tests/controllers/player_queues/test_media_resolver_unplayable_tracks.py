"""
Tests for the playlist tracks its own service lists but can not play.

Such a track is kept when another source may play it: a streaming service the search at
stream time would still look for it on, or a playable copy in the library. A kept track is
flagged so it is looked up when it is about to play.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import MediaType, ProviderFeature, ProviderType
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import Playlist, ProviderMapping, Track

from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.constants import CACHE_CATEGORY_NO_TRACK_MATCH
from music_assistant.helpers.provider_access import PlaybackSources

IHEART = "iheartradio--abc"
OTHER_IHEART = "iheartradio--def"
SPOTIFY = "spotify--ghi"
OWN_SPOTIFY = "spotify--own"


def _track(item_id: str, instance: str = IHEART, *, available: bool = True) -> Track:
    """
    Build a provider track mapped to itself.

    :param item_id: The track's item id.
    :param instance: The provider instance the track comes from.
    :param available: Whether the track's own service can play it.
    """
    return Track(
        item_id=item_id,
        provider=instance,
        name=item_id,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=instance.split("--", maxsplit=1)[0],
                provider_instance=instance,
                available=available,
            )
        },
    )


def _playlist() -> Playlist:
    """Build a playlist of the iHeartRadio provider."""
    return Playlist(
        item_id="pl1",
        provider=IHEART,
        name="Weekly Mixtape",
        provider_mappings={
            ProviderMapping(item_id="pl1", provider_domain="iheartradio", provider_instance=IHEART)
        },
    )


def _provider(
    instance: str,
    *,
    streaming: bool = True,
    features: set[ProviderFeature] | None = None,
) -> SimpleNamespace:
    """
    Build a music provider stand-in.

    :param instance: The provider instance id, its domain before the separator.
    :param streaming: Whether the provider is a streaming provider.
    :param features: The supported features, track search when omitted.
    """
    return SimpleNamespace(
        instance_id=instance,
        domain=instance.split("--", maxsplit=1)[0],
        available=True,
        is_streaming_provider=streaming,
        supported_features={ProviderFeature.SEARCH} if features is None else features,
        supported_media_types={MediaType.TRACK},
    )


def _resolver(
    providers: list[SimpleNamespace],
    library_match: Track | None = None,
    misses: set[str] | None = None,
    row: Track | None = None,
) -> MediaResolver:
    """
    Build a bare resolver with the given music providers and library match.

    :param providers: The music providers loaded on the server.
    :param library_match: The library copy found for any track, or None.
    :param misses: The no-match cache keys the stream-time search has stored.
    :param row: The database row any track has, or None.
    """
    resolver = MediaResolver.__new__(MediaResolver)
    resolver.logger = Mock()
    resolver.mass = Mock()
    resolver.mass.create_task = Mock(side_effect=lambda coro: coro)
    resolver.mass.music.mark_item_played = Mock()
    resolver.mass.music.providers = providers
    resolver.mass.providers = providers
    resolver.mass.music.tracks.get_library_match = AsyncMock(return_value=library_match)
    resolver.mass.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=row)
    resolver.mass.webserver.auth.get_user = AsyncMock(return_value=None)

    async def _cache_get(key: str, **kwargs: Any) -> bool | None:
        if kwargs.get("category") == CACHE_CATEGORY_NO_TRACK_MATCH and key in (misses or set()):
            return True
        return None

    resolver.mass.cache.get = AsyncMock(side_effect=_cache_get)
    # every music source is loaded
    resolver.mass.get_provider = Mock(
        side_effect=lambda instance_id, **_kwargs: SimpleNamespace(
            instance_id=instance_id, available=True, type=ProviderType.MUSIC
        )
    )
    # the stream selection itself says what may play and where it would search
    resolver.mass.streams.audio = StreamsAudio(resolver.mass)
    return resolver


def _allow(
    monkeypatch: pytest.MonkeyPatch, allowed: list[str] | None, preferred: list[str] | None = None
) -> None:
    """
    Let the playback user play from the given music sources.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param allowed: The music sources the playback user may use, None for all of them.
    :param preferred: The music sources the playback user owns.
    """
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.media_resolver.playback_sources_for",
        Mock(return_value=PlaybackSources(allowed, preferred or [])),
    )


@pytest.fixture(autouse=True)
def _playback_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the playback user play from every music source."""
    _allow(monkeypatch, None)


@pytest.fixture
async def _iheart_not_loaded() -> AsyncIterator[None]:
    """Leave iHeartRadio out of the music providers that are loaded."""
    await set_global_cache_values({"available_providers": {SPOTIFY}})
    yield
    await set_global_cache_values({"available_providers": set()})


def _serve(resolver: MediaResolver, tracks: list[Track]) -> None:
    """
    List the given tracks as the playlist's tracks, in playlist order.

    :param resolver: The resolver that plays the playlist.
    :param tracks: The tracks the playlist lists.
    """

    async def _iter_tracks(*_args: Any, **_kwargs: Any) -> AsyncIterator[Track]:
        for track in tracks:
            yield track

    cast("Mock", resolver.mass).music.playlists.iter_tracks = _iter_tracks


def _miss(track: Track, instance: str) -> str:
    """Return the cache key the stream-time search stores a miss for the track under."""
    return f"{track.uri}/{instance}"


async def test_unplayable_track_is_kept_and_flagged_with_another_streaming_service() -> None:
    """A track its own service can not play is kept for lookup when another service searches."""
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY)])
    tracks = [_track("t1"), _track("t2", available=False)]
    _serve(resolver, tracks)

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item for x in resolved] == tracks
    assert [x.look_up_when_played for x in resolved] == [False, True]
    cast("AsyncMock", resolver.mass.music.tracks.get_library_match).assert_not_awaited()


async def test_unplayable_track_is_dropped_when_every_service_had_no_match() -> None:
    """A track the search found nothing for on every service it would search is left out."""
    unplayable = _track("t2", available=False)
    resolver = _resolver(
        [_provider(IHEART), _provider(SPOTIFY)], misses={_miss(unplayable, SPOTIFY)}
    )
    _serve(resolver, [_track("t1"), unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item.item_id for x in resolved] == ["t1"]


@pytest.mark.parametrize(
    ("missed_on", "kept"),
    [(OWN_SPOTIFY, False), (SPOTIFY, True)],
    ids=["miss on the instance searched", "miss on another instance"],
)
async def test_enqueue_reads_the_miss_of_the_instance_the_search_would_use(
    monkeypatch: pytest.MonkeyPatch, missed_on: str, kept: bool
) -> None:
    """Of a service with several accounts, the playback user's own one is the one searched."""
    _allow(monkeypatch, None, preferred=[OWN_SPOTIFY])
    unplayable = _track("t2", available=False)
    resolver = _resolver(
        [_provider(IHEART), _provider(SPOTIFY), _provider(OWN_SPOTIFY)],
        misses={_miss(unplayable, missed_on)},
    )
    _serve(resolver, [unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item for x in resolved] == ([unplayable] if kept else [])


async def test_unplayable_track_is_kept_with_a_library_copy_after_every_miss() -> None:
    """A playable copy in the library keeps a track no other service has."""
    unplayable = _track("t2", available=False)
    resolver = _resolver(
        [_provider(IHEART), _provider(SPOTIFY)],
        library_match=_track("1", SPOTIFY),
        misses={_miss(unplayable, SPOTIFY)},
    )
    _serve(resolver, [unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item for x in resolved] == [unplayable]
    assert resolved[0].look_up_when_played


def _row(*mappings: ProviderMapping) -> Track:
    """
    Build the database row of a track with the given copies.

    :param mappings: The copies the row holds.
    """
    return Track(item_id="7", provider="library", name="t2", provider_mappings=set(mappings))


async def test_unplayable_track_with_a_row_is_searched_under_its_row() -> None:
    """A track that has a database row is kept while the row can still be searched for."""
    unplayable = _track("t2", available=False)
    row = _row(*unplayable.provider_mappings)
    resolver = _resolver(
        [_provider(IHEART), _provider(SPOTIFY)],
        row=row,
        # a miss under the track's own uri is not the one the search of the row stores
        misses={_miss(unplayable, SPOTIFY)},
    )
    _serve(resolver, [unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item for x in resolved] == [unplayable]
    assert resolved[0].look_up_when_played


async def test_unplayable_track_with_a_row_is_dropped_when_every_service_had_no_match() -> None:
    """A miss the search stored under the track's database row leaves the track out."""
    unplayable = _track("t2", available=False)
    row = _row(*unplayable.provider_mappings)
    resolver = _resolver(
        [_provider(IHEART), _provider(SPOTIFY)],
        row=row,
        misses={f"{row.item_id}/{SPOTIFY}"},
    )
    _serve(resolver, [_track("t1"), unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item.item_id for x in resolved] == ["t1"]


async def test_unplayable_track_with_a_row_that_holds_a_playable_copy_is_kept() -> None:
    """A copy stored on the track's database row keeps the track without any search left."""
    unplayable = _track("t2", available=False)
    found = next(iter(_track("s9", SPOTIFY).provider_mappings))
    row = _row(*unplayable.provider_mappings, found)
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY)], row=row)
    _serve(resolver, [unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item for x in resolved] == [unplayable]
    assert resolved[0].look_up_when_played


async def test_unplayable_track_with_a_row_whose_copy_is_unreachable_is_dropped() -> None:
    """A row with a copy on a source the playback user can not reach is not searched for."""
    unplayable = _track("t2", available=False)
    unreachable = ProviderMapping(
        item_id="f1", provider_domain="filesystem_local", provider_instance="filesystem_local--x"
    )
    row = _row(*unplayable.provider_mappings, unreachable)
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY)], row=row)
    # no music source is loaded
    get_provider = cast("Mock", resolver.mass.get_provider)
    get_provider.side_effect = None
    get_provider.return_value = None
    _serve(resolver, [unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert resolved == []


@pytest.mark.usefixtures("_iheart_not_loaded")
async def test_track_whose_service_is_not_loaded_is_dropped() -> None:
    """A track its service gives as playable is not kept for a search while it is down."""
    resolver = _resolver([_provider(SPOTIFY)])
    unreachable = _track("t2")
    _serve(resolver, [_track("t1", SPOTIFY), unreachable])

    assert not unreachable.available
    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item.item_id for x in resolved] == ["t1"]


async def test_unplayable_track_is_dropped_when_only_its_own_service_searches() -> None:
    """Another instance of the track's own service is no other source to play it from."""
    resolver = _resolver([_provider(IHEART), _provider(OTHER_IHEART)])
    _serve(resolver, [_track("t1"), _track("t2", available=False)])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item.item_id for x in resolved] == ["t1"]


async def test_unplayable_track_is_dropped_when_the_other_service_can_not_search() -> None:
    """A streaming service without search can not stand in for the track."""
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY, features=set())])
    _serve(resolver, [_track("t1"), _track("t2", available=False)])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item.item_id for x in resolved] == ["t1"]


async def test_unplayable_track_is_dropped_when_the_user_may_not_use_the_other_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another streaming service the playback user may not play from can not stand in."""
    _allow(monkeypatch, [IHEART])
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY)])
    _serve(resolver, [_track("t1"), _track("t2", available=False)])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item.item_id for x in resolved] == ["t1"]


async def test_unplayable_track_is_dropped_when_the_user_may_not_use_the_library_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A library copy only on a music source the playback user may not use can not stand in."""
    _allow(monkeypatch, [IHEART])
    resolver = _resolver([_provider(IHEART)], library_match=_track("1", SPOTIFY))
    _serve(resolver, [_track("t2", available=False)])

    assert await resolver._resolve_media_items(_playlist()) == []


async def test_unplayable_track_is_kept_with_a_playable_library_copy() -> None:
    """Without another streaming service, a playable copy in the library keeps the track."""
    library_copy = _track("1", "library")
    resolver = _resolver([_provider(IHEART)], library_match=library_copy)
    unplayable = _track("t2", available=False)
    _serve(resolver, [unplayable])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item for x in resolved] == [unplayable]
    assert resolved[0].look_up_when_played
    get_library_match = cast("AsyncMock", resolver.mass.music.tracks.get_library_match)
    get_library_match.assert_awaited_once_with(unplayable)


async def test_unplayable_track_is_dropped_when_the_library_copy_is_unavailable() -> None:
    """A library copy that can not play either does not keep the track."""
    library_copy = _track("1", "library", available=False)
    resolver = _resolver([_provider(IHEART)], library_match=library_copy)
    _serve(resolver, [_track("t2", available=False)])

    assert await resolver._resolve_media_items(_playlist()) == []


async def test_unplayable_track_is_dropped_without_a_library_copy() -> None:
    """Without another streaming service or a library copy the track is dropped."""
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY, streaming=False)])
    _serve(resolver, [_track("t1"), _track("t2", available=False)])

    resolved = await resolver._resolve_media_items(_playlist())

    assert [x.item.item_id for x in resolved] == ["t1"]
    assert not resolved[0].look_up_when_played


async def test_playlist_tracks_drop_unplayable_tracks_by_default() -> None:
    """The playlist track listing leaves out unplayable tracks unless asked to keep them."""
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY)])
    _serve(resolver, [_track("t1"), _track("t2", available=False), _track("t3")])

    dropped = await resolver.get_playlist_tracks(_playlist(), start_item=None)
    kept = await resolver.get_playlist_tracks(
        _playlist(), start_item=None, keep_unplayable_tracks=True
    )

    assert [track.item_id for track in dropped] == ["t1", "t3"]
    assert [track.item_id for track in kept] == ["t1", "t2", "t3"]


async def test_radio_seeds_and_the_managed_pool_leave_unplayable_tracks_out() -> None:
    """A playlist that seeds a radio or feeds the managed pool only gives playable tracks."""
    resolver = _resolver([_provider(IHEART), _provider(SPOTIFY)])
    _serve(resolver, [_track("t1"), _track("t2", available=False)])

    seeds = await resolver.get_tracks_for_playback(_playlist())
    pool = await resolver.get_dynamic_source_tracks(_playlist())

    assert [track.item_id for track in seeds] == ["t1"]
    assert [track.item_id for track in pool] == ["t1"]
