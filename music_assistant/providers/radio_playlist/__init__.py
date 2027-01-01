"""
Endless Mix Playlists provider for Music Assistant.

Generates dynamic "endless mix" playlists from a seed media item (artist / album / track / genre /
playlist) — a mix of the seed's own tracks and similar tracks. An endless mix is a normal dynamic
playlist (``is_dynamic=True``): the queue and the rest of Music Assistant treat it exactly like any
other provider's dynamic playlist (a station, a smart playlist). The playlist's ``item_id`` is the
seed item's own URI, so ``radio_playlist://playlist/<seed-uri>`` round-trips straight back to the
seed.
"""

from __future__ import annotations

import math
import random
from statistics import quantiles
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import unquote

from music_assistant_models.enums import MediaType, ProviderFeature, ProviderType
from music_assistant_models.errors import (
    MediaNotFoundError,
    MusicAssistantError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    BrowseFolder,
    MediaItemMetadata,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import DYNAMIC_PLAYLIST_SAMPLE_SIZE
from music_assistant.controllers.music.constants import (
    DYNAMIC_RADIO_BASE_SAMPLE_SIZE,
    DYNAMIC_RADIO_DYNAMIC_TARGET,
    DYNAMIC_RADIO_WALK_TARGET,
    RADIO_TRACK_MAX_DURATION_SECS,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.provider_access import visible_items
from music_assistant.helpers.throttle_retry import RequestPriority, set_request_priority
from music_assistant.helpers.track_filter import get_track_filter
from music_assistant.models.plugin import PluginProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.media_items import MediaItemType
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant.models.media_capabilities import MusicDiscoveryMixin

# a track with fewer similar tracks than this gets extra ones from a metadata provider,
# which is asked for this many
SIMILAR_TRACKS_TOP_UP_SIZE: Final[int] = 10
CACHE_CATEGORY_TOP_UP: Final[int] = 1
TOP_UP_CACHE_EXPIRATION: Final[int] = 14 * 24 * 60 * 60
# an answer short of that number may lack tracks a service could not be asked for
SHORT_TOP_UP_CACHE_EXPIRATION: Final[int] = 24 * 60 * 60


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return RadioPlaylistProvider(mass, manifest, config, set())


def radio_playlist_uri(seed: MediaItemType) -> str:
    """
    Return the radio-playlist URI for a seed media item.

    :param seed: The media item (artist/album/track/genre/playlist) to base the radio playlist on.
    """
    return f"radio_playlist://playlist/{seed.uri}"


class RadioPlaylistProvider(PluginProvider):
    """Always-on provider that generates dynamic radio playlists from a seed media item."""

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider (none needed)."""
        return ()

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """
        Return the (virtual, dynamic) radio playlist for the given seed.

        :param prov_playlist_id: The seed item's URI (raw or url-encoded).
        """
        seed = await self._resolve_seed(prov_playlist_id)
        playlist = Playlist(
            item_id=prov_playlist_id,
            provider=self.instance_id,
            name=f"{seed.name} Endless Mix",
            provider_mappings={
                ProviderMapping(
                    item_id=prov_playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    is_unique=True,
                )
            },
        )
        playlist.is_dynamic = True
        if images := getattr(seed.metadata, "images", None):
            playlist.metadata = MediaItemMetadata(images=UniqueList(images))
        return playlist

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """
        Return a fresh sample of the radio playlist's tracks (the seed's own tracks + similar).

        :param prov_playlist_id: The seed item's URI (raw or url-encoded).
        :param page: Pagination; a dynamic playlist returns its full fresh batch on page 0 only.
        """
        if page > 0:
            return []
        seed = await self._resolve_seed(prov_playlist_id)
        try:
            return await self.get_dynamic_tracks(
                [seed],
                include_base_tracks=True,
                target_size=DYNAMIC_PLAYLIST_SAMPLE_SIZE,
                fill_with_rejected=True,
                top_up_similar=True,
            )
        except MusicAssistantError:
            return []

    async def get_dynamic_tracks(
        self,
        seeds: list[MediaItemType],
        *,
        include_base_tracks: bool = False,
        target_size: int = 25,
        preferred_provider_instances: list[str] | None = None,
        fill_with_rejected: bool = False,
        top_up_similar: bool = False,
    ) -> list[Track]:
        """
        Generate a dynamic radio track pool from one or more seed media items.

        :param seeds: Seed media items (Track, Artist, Album, Playlist, ...) used as sources.
        :param include_base_tracks: When True, interleave the sampled base tracks into the result
            using the BDDBDD pattern, apart from those a published track filter rejects. When
            False, only similar tracks are returned.
        :param target_size: Maximum number of dynamic (similar) tracks to sample into the result.
            When ``include_base_tracks`` is True, base tracks are added on top of this cap.
        :param preferred_provider_instances: Provider instance IDs preferred for similar lookups.
        :param fill_with_rejected: When True, fill a batch that a single track seed leaves short
            of ``target_size`` with the tracks a published track filter rejects, behind all others.
        :param top_up_similar: When True, add tracks from a metadata provider to a single track
            seed with few similar tracks. They are looked up in the background, so they are only
            part of the batches generated after that.
        :raises UnsupportedFeaturedException: When no base tracks could be derived from any seed.
        """
        # the mix is fresh through its own random sampling, so a caller's cache bypass (a queue
        # refill of a dynamic playlist) must not reach the seed and similar-track lookups
        async with self.mass.cache.handle_refresh(False):
            return await self._generate_dynamic_tracks(
                seeds,
                include_base_tracks=include_base_tracks,
                target_size=target_size,
                preferred_provider_instances=preferred_provider_instances,
                fill_with_rejected=fill_with_rejected,
                top_up_similar=top_up_similar,
            )

    async def _generate_dynamic_tracks(
        self,
        seeds: list[MediaItemType],
        *,
        include_base_tracks: bool,
        target_size: int,
        preferred_provider_instances: list[str] | None,
        fill_with_rejected: bool,
        top_up_similar: bool,
    ) -> list[Track]:
        """Generate the dynamic track pool, as described on `get_dynamic_tracks`."""
        seen: set[Track] = set()
        available_base_tracks: list[Track] = []
        for seed in random.sample(seeds, len(seeds)):
            # artist seeds only feed the base-track sample, so the bounded top tracks suffice
            if seed.media_type == MediaType.ARTIST:
                seed_tracks = await self.mass.music.artists.top_tracks(
                    seed.item_id, seed.provider, limit=None
                )
                if not seed_tracks:
                    seed_tracks = await self.mass.music.artists.tracks(
                        seed.item_id, seed.provider, limit=None
                    )
            else:
                seed_tracks = await self.mass.player_queues.get_tracks_for_playback(seed)
            for track in seed_tracks:
                if track not in seen:
                    seen.add(track)
                    available_base_tracks.append(track)
        if not available_base_tracks:
            raise UnsupportedFeaturedException("No base tracks available for the given seeds")

        base_tracks = random.sample(
            available_base_tracks,
            min(DYNAMIC_RADIO_BASE_SAMPLE_SIZE, len(available_base_tracks)),
        )

        rejected_tracks: set[Track] = set()
        is_track_seed = len(seeds) == 1 and seeds[0].media_type == MediaType.TRACK
        if is_track_seed:
            # a single track seed fetches one deterministic similar list, so every batch would be
            # the same: random-walk the similarity graph from the seed instead
            dynamic_tracks, rejected_tracks = await self._walk_similar_tracks(
                base_tracks, preferred_provider_instances, top_up=top_up_similar
            )
        else:
            dynamic_tracks = await self._spread_similar_tracks(
                base_tracks,
                max(target_size, DYNAMIC_RADIO_DYNAMIC_TARGET),
                preferred_provider_instances,
            )

        result: list[Track] = []
        # shuffled once, so a similar track lands in the result at most once
        similar_tracks = random.sample(list(dynamic_tracks), len(dynamic_tracks))
        if include_base_tracks:
            # a consumer (e.g. the player queue) may publish a best-effort filter to pre-skip tracks
            # it would discard anyway; a base track it rejects still served as a seed, and the base
            # tracks stay when nothing else would be returned (the consumer then repeats them)
            active_filter = get_track_filter()
            result_base_tracks = [
                track
                for track in base_tracks
                if active_filter is None or active_filter.allows(track)
            ] or (base_tracks if not similar_tracks else [])
            for index, base_track in enumerate(result_base_tracks):
                result.append(base_track)
                if index > 0:
                    result += similar_tracks[:2]
                    del similar_tracks[:2]
        result += similar_tracks[:target_size]
        if fill_with_rejected and is_track_seed:
            # few similar tracks are soon all heard: a consumer that got none of those would run
            # dry, while it can still pick the ones heard longest ago when it gets them
            filler = random.sample(list(rejected_tracks), len(rejected_tracks))
            if include_base_tracks:
                filler = [track for track in base_tracks if track not in result] + filler
            result += filler[: max(target_size - len(similar_tracks), 0)]
        return result

    async def _spread_similar_tracks(
        self,
        base_tracks: list[Track],
        pool_size: int,
        preferred_provider_instances: list[str] | None,
    ) -> set[Track]:
        """
        Collect an even share of each base track's better-known eligible similar tracks.

        :param base_tracks: The sampled base tracks, each used as a seed.
        :param pool_size: How many similar tracks to collect across all seeds.
        :param preferred_provider_instances: Provider instance IDs preferred for similar lookups.
        """
        active_filter = get_track_filter()
        eligible_per_seed: list[set[Track]] = []
        for base_track in base_tracks:
            for allow_lookup in (False, True):
                try:
                    similar = await self.mass.music.tracks.similar_tracks(
                        base_track.item_id,
                        base_track.provider,
                        limit=None,
                        allow_lookup=allow_lookup,
                        preferred_provider_instances=preferred_provider_instances,
                    )
                except MusicAssistantError:
                    continue
                eligible_tracks = {
                    track
                    for track in similar
                    if track not in base_tracks
                    and track.duration <= RADIO_TRACK_MAX_DURATION_SECS
                    and (active_filter is None or active_filter.allows(track))
                }
                if eligible_tracks:
                    eligible_per_seed.append(eligible_tracks)
                    break
        if not eligible_per_seed:
            return set()
        kept_tracks = _drop_least_popular(
            {track for eligible_tracks in eligible_per_seed for track in eligible_tracks}
        )
        # one seed's share is capped, so a single odd seed cannot dominate the batch
        per_seed_limit = math.ceil(pool_size / len(eligible_per_seed))
        dynamic_tracks: set[Track] = set()
        for eligible_tracks in eligible_per_seed:
            candidates = [
                track
                for track in eligible_tracks
                if track in kept_tracks and track not in dynamic_tracks
            ]
            dynamic_tracks.update(random.sample(candidates, min(per_seed_limit, len(candidates))))
        return dynamic_tracks

    async def _walk_similar_tracks(
        self,
        base_tracks: list[Track],
        preferred_provider_instances: list[str] | None,
        *,
        top_up: bool,
    ) -> tuple[set[Track], set[Track]]:
        """
        Collect similar tracks along a walk from a single track seed.

        :param base_tracks: The seed track, as the only item.
        :param preferred_provider_instances: Provider instance IDs preferred for similar lookups.
        :param top_up: Add the top-up of the seed when the walk finds few tracks.
        :return: The better-known eligible tracks, and the tracks a published filter rejects.
        """
        dynamic_tracks: set[Track] = set()
        rejected_tracks: set[Track] = set()
        walk_track = base_tracks[0]
        for _ in range(DYNAMIC_RADIO_BASE_SAMPLE_SIZE):
            try:
                similar = await self.mass.music.tracks.similar_tracks(
                    walk_track.item_id,
                    walk_track.provider,
                    limit=None,
                    allow_lookup=True,
                    preferred_provider_instances=preferred_provider_instances,
                )
            except MusicAssistantError:
                break
            if not similar:
                break
            allowed, rejected = _split_by_track_filter(similar, base_tracks)
            dynamic_tracks |= allowed
            rejected_tracks |= rejected
            if len(dynamic_tracks) >= DYNAMIC_RADIO_WALK_TARGET:
                break
            # the walk deliberately ignores recency: a recently played track is still a valid
            # stepping stone, and when the mix is exhausted every direct neighbor is recent
            walk_track = random.choice(similar)  # noqa: S311 - track selection
        kept_tracks = _drop_least_popular(dynamic_tracks)
        if top_up and len(dynamic_tracks | rejected_tracks) < SIMILAR_TRACKS_TOP_UP_SIZE:
            allowed, rejected = _split_by_track_filter(
                await self._get_top_up_tracks(base_tracks[0]), base_tracks
            )
            kept_tracks |= allowed
            rejected_tracks |= rejected
        return kept_tracks, rejected_tracks

    async def _get_top_up_tracks(self, seed: Track) -> list[Track]:
        """
        Return the cached extra similar tracks of a seed the current user can play.

        Returns nothing when they are not cached yet, and has them looked up in the background.

        :param seed: The track to return extra similar tracks for.
        """
        sources = self.mass.get_providers_supporting_feature(
            ProviderFeature.SIMILAR_TRACKS, priority=(ProviderType.METADATA,)
        )
        source = next(iter(sources), None)
        if source is None:
            return []
        cache_key = f"{seed.provider}/{seed.item_id}"
        tracks: list[Track] | None = await self.mass.cache.get(
            cache_key,
            provider=self.instance_id,
            category=CACHE_CATEGORY_TOP_UP,
            base_class=Track,
        )
        if tracks is not None:
            # shared by all users, so it is narrowed on every read
            return visible_items(self.mass, tracks, get_current_user())
        # not awaited: resolving the tracks takes a search per track, while a listener may be
        # waiting for this batch to start
        self.mass.create_task(
            self._cache_top_up_tracks(seed, cast("MusicDiscoveryMixin", source), cache_key),
            task_id=f"{self.instance_id}_top_up_{cache_key}",
            task_name="Look up extra similar tracks",
            eager_start=False,
            log_exceptions=False,
        )
        return []

    async def _cache_top_up_tracks(
        self, seed: Track, source: MusicDiscoveryMixin, cache_key: str
    ) -> None:
        """
        Look up the extra similar tracks of a seed and cache them.

        :param seed: The track to look up extra similar tracks for.
        :param source: The metadata provider to ask.
        :param cache_key: The key to cache the tracks under.
        """
        set_request_priority(RequestPriority.LOW)
        tracks = await source.get_similar_tracks(seed, limit=SIMILAR_TRACKS_TOP_UP_SIZE)
        await self.mass.cache.set(
            cache_key,
            [track.to_dict() for track in tracks],
            expiration=(
                TOP_UP_CACHE_EXPIRATION
                if len(tracks) >= SIMILAR_TRACKS_TOP_UP_SIZE
                else SHORT_TOP_UP_CACHE_EXPIRATION
            ),
            provider=self.instance_id,
            category=CACHE_CATEGORY_TOP_UP,
        )

    async def _resolve_seed(self, prov_playlist_id: str) -> MediaItemType:
        """Resolve a radio-playlist item id (the seed's URI, raw or url-encoded) to the seed item."""
        seed_uri = prov_playlist_id if "://" in prov_playlist_id else unquote(prov_playlist_id)
        try:
            seed = await self.mass.music.get_item_by_uri(seed_uri)
        except MusicAssistantError as err:
            raise MediaNotFoundError(f"Radio playlist seed not found: {seed_uri}") from err
        if isinstance(seed, BrowseFolder):
            raise MediaNotFoundError(f"Radio playlist seed is not a media item: {seed_uri}")
        return seed


def _split_by_track_filter(
    tracks: list[Track], base_tracks: list[Track]
) -> tuple[set[Track], set[Track]]:
    """
    Split similar tracks into those a published track filter allows and those it rejects.

    The base tracks and tracks too long for a mix are in neither.

    :param tracks: The similar tracks to split.
    :param base_tracks: The tracks the similar tracks were looked up for.
    """
    active_filter = get_track_filter()
    allowed: set[Track] = set()
    rejected: set[Track] = set()
    for track in tracks:
        if track in base_tracks or track.duration > RADIO_TRACK_MAX_DURATION_SECS:
            continue
        if active_filter is None or active_filter.allows(track):
            allowed.add(track)
        else:
            rejected.add(track)
    return allowed, rejected


def _drop_least_popular(tracks: set[Track]) -> set[Track]:
    """
    Return the tracks without the least popular quarter of those that carry a popularity.

    Tracks without a popularity are kept, and fewer than four popularities keep all tracks.

    :param tracks: The candidate similar tracks.
    """
    popularities = [
        track.metadata.popularity for track in tracks if track.metadata.popularity is not None
    ]
    if len(popularities) < 4:
        return tracks
    threshold = quantiles(popularities, n=4)[0]
    return {
        track
        for track in tracks
        if track.metadata.popularity is None or track.metadata.popularity >= threshold
    }
