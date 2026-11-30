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

import random
from typing import TYPE_CHECKING
from urllib.parse import unquote

from music_assistant_models.enums import MediaType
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
    RADIO_TRACK_MAX_DURATION_SECS,
)
from music_assistant.helpers.track_filter import get_track_filter
from music_assistant.models.plugin import PluginProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.media_items import MediaItemType
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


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
                [seed], include_base_tracks=True, target_size=DYNAMIC_PLAYLIST_SAMPLE_SIZE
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
    ) -> list[Track]:
        """
        Generate a dynamic radio track pool from one or more seed media items.

        :param seeds: Seed media items (Track, Artist, Album, Playlist, ...) used as sources.
        :param include_base_tracks: When True, interleave the sampled base tracks into the result
            using the BDDBDD pattern. When False, only similar tracks are returned.
        :param target_size: Maximum number of dynamic (similar) tracks to sample into the result.
            When ``include_base_tracks`` is True, base tracks are added on top of this cap.
        :param preferred_provider_instances: Provider instance IDs preferred for similar lookups.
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
            )

    async def _generate_dynamic_tracks(
        self,
        seeds: list[MediaItemType],
        *,
        include_base_tracks: bool,
        target_size: int,
        preferred_provider_instances: list[str] | None,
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
        # a consumer (e.g. the player queue) may publish a best-effort filter to pre-skip tracks it
        # would discard anyway; keep the original base sample if filtering would leave no seed
        active_filter = get_track_filter()
        if active_filter is not None:
            base_tracks = [t for t in base_tracks if active_filter.allows(t)] or base_tracks

        if len(seeds) == 1 and seeds[0].media_type == MediaType.TRACK:
            # a single track seed fetches one deterministic similar list, so every batch would be
            # the same: random-walk the similarity graph from the seed instead
            dynamic_tracks = await self._walk_similar_tracks(
                base_tracks, preferred_provider_instances
            )
        else:
            dynamic_tracks = set()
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
                        and track not in dynamic_tracks
                        and track.duration <= RADIO_TRACK_MAX_DURATION_SECS
                        and (active_filter is None or active_filter.allows(track))
                    }
                    if eligible_tracks:
                        dynamic_tracks.update(eligible_tracks)
                        break
                if len(dynamic_tracks) >= DYNAMIC_RADIO_DYNAMIC_TARGET:
                    break

        result: list[Track] = []
        dynamic_tracks_list = list(dynamic_tracks)
        if include_base_tracks:
            result.append(base_tracks[0])
            if len(base_tracks) > 1:
                for base_track in base_tracks[1:]:
                    result.append(base_track)
                    if len(dynamic_tracks_list) > 2:
                        result += random.sample(dynamic_tracks_list, 2)
                    else:
                        result += dynamic_tracks_list
        remaining_dynamic = [t for t in dynamic_tracks_list if t not in result]
        if remaining_dynamic:
            result += random.sample(remaining_dynamic, min(len(remaining_dynamic), target_size))
        return result

    async def _walk_similar_tracks(
        self,
        base_tracks: list[Track],
        preferred_provider_instances: list[str] | None,
    ) -> set[Track]:
        """Collect eligible similar tracks along a short random walk from a single track seed."""
        active_filter = get_track_filter()
        dynamic_tracks: set[Track] = set()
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
            dynamic_tracks.update(
                track
                for track in similar
                if track not in base_tracks
                and track.duration <= RADIO_TRACK_MAX_DURATION_SECS
                and (active_filter is None or active_filter.allows(track))
            )
            if len(dynamic_tracks) >= DYNAMIC_RADIO_DYNAMIC_TARGET:
                break
            # the walk deliberately ignores recency: a recently played track is still a valid
            # stepping stone, and when the mix is exhausted every direct neighbor is recent
            walk_track = random.choice(similar)  # noqa: S311 - track selection
        return dynamic_tracks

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
