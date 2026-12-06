"""
Which copy of a media item a stream plays, and the search for a copy on other services.

The impure side of the stream source selection: it expands the item's provider mappings to the
loaded instances that may stream them, has `stream_sources` rank them, searches the other
streaming services for a match at stream time and asks the providers for stream details.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, cast
from weakref import WeakValueDictionary

import aiohttp
from music_assistant_models.enums import ContentType, MediaType, ProviderType
from music_assistant_models.errors import (
    AudioError,
    MediaNotFoundError,
    MusicAssistantError,
    RateLimited,
    RetriesExhausted,
)
from music_assistant_models.media_items import Album, Track

from music_assistant.controllers.music.helpers import (
    copy_search_providers,
    provider_mappings_from_urls,
)
from music_assistant.controllers.streams.constants import (
    CACHE_CATEGORY_NO_TRACK_MATCH,
    CACHE_PROVIDER,
    NO_TRACK_MATCH_EXPIRATION,
    STREAM_SLOT_MATCH_TIMEOUT,
)
from music_assistant.controllers.streams.stream_sources import (
    QualityTier,
    SourceCandidate,
    quality_tier,
    rank_provider_mappings,
    rank_stream_sources,
)
from music_assistant.helpers.compare import compare_track
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.models.music_provider import PROVIDER_FETCH_ERRORS, MusicProvider
from music_assistant.providers.musicbrainz.provider import relation_urls

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from music_assistant_models.media_items import (
        AudioFormat,
        MediaItemType,
        Playlist,
        ProviderMapping,
    )
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.stream_sources import StreamSourcePolicy
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.media_capabilities import AudioStreamMixin
    from music_assistant.models.provider import Provider
    from music_assistant.providers.musicbrainz import MusicbrainzProvider


class SourceSelection:
    """The choice of the copy a stream plays, among the copies a media item has or gets."""

    def __init__(self, mass: MusicAssistant, logger: logging.Logger) -> None:
        """
        Initialize the source selection.

        :param mass: The MusicAssistant instance.
        :param logger: The logger to log the selection to.
        """
        self.mass = mass
        self.logger = logger
        # queue items whose track was searched for a better copy, so it is searched only once
        # per item; an entry goes with its queue item
        self._better_copy_searched: WeakValueDictionary[tuple[str, str], QueueItem] = (
            WeakValueDictionary()
        )

    def get_stream_providers(
        self, mapping: ProviderMapping, allowed: list[str] | None
    ) -> list[Provider]:
        """
        Return the loaded providers that can stream the item a provider mapping points to.

        :param mapping: The provider mapping of the item.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        providers: list[Provider] = []
        if (
            (
                primary_provider := self.mass.get_provider(
                    mapping.provider_instance, return_unavailable=True
                )
            )
            and primary_provider.available
            # a plugin provider (ai_radio, smart_playlist) carries no access record of its
            # own, so only music sources are narrowed down to what this user may use
            and (
                allowed is None
                or primary_provider.type != ProviderType.MUSIC
                or primary_provider.instance_id in allowed
            )
        ):
            providers.append(primary_provider)
        # another account of the same streaming catalog serves the same item ID,
        # so it can stand in when the mapped instance can not
        for provider in self.mass.providers:
            if (
                not isinstance(provider, MusicProvider)
                or not provider.available
                or not provider.is_streaming_provider
                or provider.domain != mapping.provider_domain
                or provider in providers
                or (allowed is not None and provider.instance_id not in allowed)
            ):
                continue
            providers.append(provider)
        if not providers:
            self.logger.debug("Skipping %s - provider not available", mapping)
        return providers

    def get_stream_candidates(
        self,
        provider_mappings: Iterable[ProviderMapping],
        allowed: list[str] | None,
        excluded_provider_instances: set[str] | None = None,
    ) -> list[tuple[ProviderMapping, Provider]]:
        """
        Return the mappings of an item with the loaded providers that may stream them, unranked.

        :param provider_mappings: Mappings attached to the media item.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param excluded_provider_instances: Provider instances to leave out, if any.
        """
        mappings = list(provider_mappings)
        candidates: dict[tuple[str, str], tuple[ProviderMapping, Provider]] = {}
        # an account that no longer finds an item id is no stand-in for it either
        unavailable = {
            (mapping.provider_instance, mapping.item_id)
            for mapping in mappings
            if not mapping.available
        }
        # best mapping first, so an account standing in for a sibling's item id is backed by
        # the sibling's best mapping
        for mapping in rank_provider_mappings(mappings):
            if not mapping.available:
                self.logger.debug("Skipping unavailable %s", mapping)
                continue
            for provider in self.get_stream_providers(mapping, allowed):
                if excluded_provider_instances and (
                    provider.instance_id in excluded_provider_instances
                ):
                    continue
                candidate_id = (provider.instance_id, mapping.item_id)
                if candidate_id in unavailable:
                    continue
                # a sibling account only stands in for an item id when the item has no
                # mapping of its own on that account
                if candidate_id in candidates and provider.instance_id != mapping.provider_instance:
                    continue
                candidates[candidate_id] = (mapping, provider)
        return list(candidates.values())

    def has_alternative_match_providers(
        self, media_item: Playlist | Album | Track, allowed: list[str] | None
    ) -> bool:
        """
        Return whether a streaming provider the item has no mapping on could stream a match.

        :param media_item: The item whose own mappings define the providers it is known on.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        return bool(
            copy_search_providers(
                self.mass.music.providers,
                MediaType.TRACK,
                media_item.provider_mappings,
                allowed,
                (),
            )
        )

    async def has_searchable_match_providers(
        self, track: Track, allowed: list[str] | None, preferred: list[str]
    ) -> bool:
        """
        Return whether a search at stream time would still look for the track elsewhere.

        That is a streaming provider the track has no mapping on, unless it recently found no
        match for the track.

        :param track: The track to search a match for.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param preferred: Music sources the playback user owns, searched ahead of the rest.
        """
        for provider in self._match_search_providers(track, allowed, preferred):
            if not await self._had_no_match(track, provider):
                return True
        return False

    def get_streamdetail_candidates(
        self,
        provider_mappings: Iterable[ProviderMapping],
        preferred_providers: list[str],
        excluded_provider_instances: set[str],
        allowed: list[str] | None,
        policy: StreamSourcePolicy,
        pinned: tuple[str, str] | None = None,
        stand_ins: Sequence[str] = (),
    ) -> list[tuple[ProviderMapping, Provider]]:
        """
        Return the mapping candidates that may serve a stream, in the order to try them.

        Every mapping is expanded to the instances that can resolve it; the stream source
        ranking then orders the candidates. The accounts that step in follow all others, in
        the order given.

        :param provider_mappings: Mappings attached to the media item.
        :param preferred_providers: Provider instances the playback user owns, tried first.
        :param excluded_provider_instances: Provider instances unavailable to this attempt.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param policy: The source selection settings to rank under.
        :param pinned: The (provider instance, item id) the item is to be played from, if any.
        :param stand_ins: Accounts that step in when none of the allowed sources can serve it.
        :return: Ordered provider mapping candidates.
        """
        provider_mappings = list(provider_mappings)
        ranked = rank_stream_sources(
            self._get_source_candidates(provider_mappings, allowed, excluded_provider_instances),
            pinned=pinned,
            preferred=preferred_providers,
            policy=policy,
        )
        # ranked apart from the rest: no pin and no better copy puts one ahead of a closer source
        for stand_in in stand_ins:
            ranked += rank_stream_sources(
                (
                    candidate
                    for candidate in self._get_source_candidates(
                        provider_mappings, [stand_in], excluded_provider_instances
                    )
                    # a plugin provider is not narrowed, so it is among the others already
                    if candidate.provider.instance_id == stand_in
                ),
                policy=policy,
            )
        if ranked and self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Stream source order: %s",
                ", ".join(
                    f"{candidate.provider.instance_id}/{candidate.mapping.item_id} "
                    f"({candidate.reason})"
                    for candidate in ranked
                ),
            )
        return [(candidate.mapping, candidate.provider) for candidate in ranked]

    def may_serve_playback(self, instance_id: str, allowed: list[str] | None) -> bool:
        """
        Return whether the given provider instance may serve this playback.

        :param instance_id: The provider instance to check.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        if allowed is None:
            return True
        # a plugin provider (ai_radio, smart_playlist) carries no access record of its
        # own, so only music sources are narrowed down to what this user may use
        provider = self.mass.get_provider(instance_id, return_unavailable=True)
        return provider is not None and (
            provider.type != ProviderType.MUSIC or instance_id in allowed
        )

    async def discover_alternative_provider_mappings(
        self,
        queue_item: QueueItem,
        excluded: set[str],
        remaining: float,
        allowed: list[str] | None,
        preferred: list[str],
        reason: str,
        min_tier: QualityTier | None = None,
        *,
        no_playable_copy: bool = False,
    ) -> set[str]:
        """
        Search other streaming providers for the queue item's track and widen its mappings.

        Without a quality to reach, only providers that can start a stream right now are
        searched, up to the first match; for a track without a playable copy a provider is
        searched even while it has no free stream slot. With a quality, the search goes on
        past a poorer match until a match of that quality is found, and a match of unknown
        quality is only stored. A found mapping is added to the media item, so the selection
        can continue on the discovered provider. It is stored, without merging another library
        item into the track, for a library track and for a track without a playable copy; the
        latter is given a database row that stays out of the user's library, so a later play
        of the same provider track finds the mapping without a search. A provider that
        recently found no match for the track is not searched for it again.

        :param queue_item: Queue item whose track should be matched on another provider.
        :param excluded: Provider instances not to search on.
        :param remaining: Seconds the caller can spare for the search.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param preferred: Music sources the playback user owns, searched ahead of the rest.
        :param reason: Why the search runs, for the log.
        :param min_tier: The quality a match is searched for, or None for any match a
            provider can stream right now.
        :param no_playable_copy: Whether the track's own sources list it as unplayable, so
            nothing plays without a match.
        :return: Provider instances able to serve the discovered mappings.
        """
        media_item = queue_item.media_item
        if not isinstance(media_item, Track):
            return set()
        candidates = self._match_search_providers(
            media_item,
            allowed,
            preferred,
            excluded,
            # a copy that rescues this playback has to stream right now, while a better copy,
            # or the only copy of a track without a playable one, waits for a free slot like
            # any other copy
            require_free_slot=min_tier is None and not no_playable_copy,
        )
        if not candidates:
            return set()
        # the track's own album is free, sufficient evidence for the strict compare and
        # avoids match_provider's multi-provider album lookup on every call
        ref_albums = [media_item.album] if isinstance(media_item.album, Album) else []
        matches: list[ProviderMapping] = []
        try:
            # one time budget for the whole search, whatever the number of providers
            async with asyncio.timeout(remaining):
                # only a track without a playable copy can spare the time the aggregate takes,
                # and at most half of the budget, so the search keeps time of its own
                linked = (
                    await self._musicbrainz_linked_tracks(media_item, remaining / 2)
                    if no_playable_copy
                    else {}
                )
                for provider in candidates:
                    found = await self._linked_copy(media_item, provider, linked, ref_albums)
                    if not found:
                        if await self._had_no_match(media_item, provider):
                            continue
                        # one failing provider must not end the search on the others
                        try:
                            found = await self.mass.music.tracks.match_provider(
                                media_item, provider, strict=True, ref_albums=ref_albums
                            )
                        except Exception as err:  # noqa: BLE001 - one failing provider must not end the search
                            self.logger.debug(
                                "Searching a match on %s failed: %s", provider.name, err
                            )
                            continue
                        if not found:
                            self._remember_no_match(media_item, provider)
                    matches += found
                    if found and (
                        min_tier is None
                        or max(quality_tier(mapping.audio_format) for mapping in found) >= min_tier
                    ):
                        break
        except TimeoutError:
            self.logger.debug("Searching an alternative provider for %s timed out", media_item.name)
        if not matches:
            return set()
        # a copy of unknown quality can not be judged against the quality searched for: it is
        # kept for later plays, which learn its quality, but takes no part in this selection
        usable = (
            matches
            if min_tier is None
            else [
                mapping
                for mapping in matches
                if quality_tier(mapping.audio_format) != QualityTier.UNKNOWN
            ]
        )
        if media_item.provider == "library":
            # persist in the background so future plays have the mapping ahead of time;
            # cancellation of this playback must never interrupt the library write
            self.mass.create_task(
                self.mass.music.tracks.add_unclaimed_provider_mappings(media_item.item_id, matches)
            )
        elif no_playable_copy:
            # the row is made from the track as its own service lists it, without the matches
            listed_track = replace(media_item, provider_mappings=set(media_item.provider_mappings))
            self.mass.create_task(self.mass.music.tracks.store_found_copies(listed_track, matches))
        media_item.provider_mappings.update(usable)
        self.logger.info(
            "Found %s on %s (searched because %s)",
            media_item.name,
            ", ".join(dict.fromkeys(mapping.provider_domain for mapping in matches)),
            reason,
        )
        return {
            provider.instance_id
            for mapping in usable
            for provider in self.get_stream_providers(mapping, allowed)
        }

    async def search_better_copy(
        self,
        queue_item: QueueItem,
        upgrade_below: QualityTier,
        allowed: list[str] | None,
        preferred: list[str],
    ) -> bool:
        """
        Search the other streaming providers for a better copy of a library track.

        Only the first search of a queue item runs; one that finds nothing leaves the chosen
        copy to play.

        :param queue_item: Queue item whose chosen copy is below the upgrade quality.
        :param upgrade_below: The upgrade quality a better copy is searched for.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param preferred: Music sources the playback user owns, searched ahead of the rest.
        :return: Whether a copy was found and added to the item's mappings.
        """
        media_item = queue_item.media_item
        key = (queue_item.queue_id, queue_item.queue_item_id)
        if (
            not isinstance(media_item, Track)
            or media_item.provider != "library"
            or key in self._better_copy_searched
        ):
            return False
        found = await self.discover_alternative_provider_mappings(
            queue_item,
            set(),
            STREAM_SLOT_MATCH_TIMEOUT,
            allowed,
            preferred,
            "the chosen copy is below the upgrade quality",
            min_tier=upgrade_below,
        )
        # marked only once done, so a search cut short by a cancellation runs again
        self._better_copy_searched[key] = queue_item
        if not found:
            self.logger.debug("No better copy of %s found, it plays as chosen", queue_item.name)
        return bool(found)

    async def request_streamdetails(
        self,
        candidates: Iterable[tuple[ProviderMapping, Provider]],
        media_item: MediaItemType,
    ) -> StreamDetails | None:
        """
        Request stream details from ordered provider mapping candidates.

        A library item's mapping whose own provider no longer finds the item is marked
        unavailable.

        :param candidates: Candidates in mapping and compatible-instance order.
        :param media_item: The media item the candidates belong to.
        :return: The first resolved stream details, or None when every candidate failed.
        :raises RateLimited: When no candidate resolved and a provider is rate limited.
        :raises RetriesExhausted: When no candidate resolved and a provider gave up retrying.
        :raises AudioError: The last (actionable) audio error when no candidate resolved.
        """
        last_audio_error: AudioError | None = None
        temporary_error: RateLimited | RetriesExhausted | None = None
        for mapping, provider in candidates:
            # any provider that streams its own items can own the mapping
            try:
                stream_prov = cast("AudioStreamMixin", provider)
                with request_priority(RequestPriority.HIGH):
                    return await stream_prov.get_stream_details(
                        mapping.item_id, media_item.media_type
                    )
            except AudioError as err:
                # remember the last one so its (actionable) message can be re-raised
                last_audio_error = err
                self.logger.warning("%s", err)
            except MediaNotFoundError as err:
                if provider.instance_id == mapping.provider_instance:
                    self.logger.warning("%s", err)
                    self.mass.create_task(
                        self.mass.music.mark_provider_mapping_unavailable(media_item, mapping)
                    )
                else:
                    # another account of the same service may simply lack the item
                    self.logger.debug("%s", err)
            except (RateLimited, RetriesExhausted) as err:
                # the provider asked us to back off, the item may well play once it clears
                temporary_error = err
                self.logger.warning("%s", err)
            except MusicAssistantError as err:
                self.logger.warning("%s", err)
        if temporary_error is not None:
            raise temporary_error
        if last_audio_error is not None:
            raise last_audio_error
        return None

    def fill_in_mapping_audio_format(
        self, media_item: MediaItemType, streamdetails: StreamDetails
    ) -> None:
        """
        Store the audio format a stream revealed on the library mapping that served it.

        A mapping added without fetching the provider item (e.g. from a MusicBrainz link)
        ranks last among the item's sources until its format is known; the streamdetails
        supply it at no extra provider request. A mapping that already has a format keeps
        it, unless its provider declares that the stream's format supersedes the catalog's.
        Only the mapping of the instance that served the stream is written: another account
        of the same service may be on a different tier.

        :param media_item: The library item being played.
        :param streamdetails: The streamdetails a provider resolved for it.
        """
        mapping = next(
            (
                mapping
                for mapping in media_item.provider_mappings
                if mapping.provider_instance == streamdetails.provider
                and mapping.item_id == streamdetails.item_id
            ),
            None,
        )
        if mapping is None or streamdetails.audio_format.content_type == ContentType.UNKNOWN:
            return
        if mapping.audio_format.content_type != ContentType.UNKNOWN:
            provider = self.mass.get_provider(streamdetails.provider)
            if (
                not isinstance(provider, MusicProvider)
                or not provider.stream_format_supersedes_catalog
                or mapping.audio_format == streamdetails.audio_format
            ):
                return
        # ffmpeg fills in more of the streamdetails' format once the stream runs, so the
        # mapping gets its own copy of what the provider declared
        audio_format = replace(streamdetails.audio_format)
        # the queue keeps this media item, so its next selection ranks on the format
        # right away instead of writing it again
        mapping.audio_format = audio_format
        self.mass.create_task(self._update_mapping_audio_format(media_item, mapping, audio_format))

    def _get_source_candidates(
        self,
        provider_mappings: Iterable[ProviderMapping],
        allowed: list[str] | None,
        excluded_provider_instances: set[str],
    ) -> list[SourceCandidate]:
        """
        Return the mappings of an item on the sources that may stream them, for the ranking.

        :param provider_mappings: Mappings attached to the media item.
        :param allowed: Music sources that may serve the stream, or None for all of them.
        :param excluded_provider_instances: Provider instances unavailable to this attempt.
        """
        return [
            SourceCandidate(
                mapping=mapping,
                provider=provider,
                is_streaming=isinstance(provider, MusicProvider) and provider.is_streaming_provider,
            )
            for mapping, provider in self.get_stream_candidates(
                provider_mappings, allowed, excluded_provider_instances
            )
        ]

    def _match_search_providers(
        self,
        track: Track,
        allowed: list[str] | None,
        preferred: list[str],
        excluded: set[str] | None = None,
        require_free_slot: bool = False,
    ) -> list[MusicProvider]:
        """
        Return the providers a match for the track is searched on, in search order.

        That is one instance of each streaming service the track has no mapping on, the
        playback user's own instances first.

        :param track: The track to search a match for.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param preferred: Music sources the playback user owns, searched ahead of the rest.
        :param excluded: Provider instances not to search on.
        :param require_free_slot: Whether a provider has to be able to start a stream right now.
        """
        # filtered ahead of the selection, so another instance of a service can stand in
        providers = (
            provider
            for provider in self.mass.music.providers
            if (not excluded or provider.instance_id not in excluded)
            and (not require_free_slot or provider.has_available_stream_slot)
        )
        return copy_search_providers(
            providers, MediaType.TRACK, track.provider_mappings, allowed, preferred
        )

    async def _musicbrainz_linked_tracks(self, track: Track, timeout: float) -> dict[str, str]:
        """
        Return the tracks MusicBrainz links a track's recording to, from the aggregate only.

        Only the provider proxy's aggregate and MA's own cache are read, so this adds no
        MusicBrainz request to the wait for the playback.

        :param track: The track to find copies of.
        :param timeout: The longest the lookup may take, in seconds.
        :return: The item id of the linked track per provider domain.
        """
        if (
            not self.mass.provider_proxy.active
            or not self.mass.metadata.link_providers_via_musicbrainz
            or not (
                musicbrainz := cast(
                    "MusicbrainzProvider | None", self.mass.get_provider("musicbrainz")
                )
            )
        ):
            return {}
        try:
            async with asyncio.timeout(timeout):
                recording = await musicbrainz.resolve_recording(track, aggregate_only=True)
        except (MusicAssistantError, aiohttp.ClientError, TimeoutError) as err:
            self.logger.debug("Track %s not linked through MusicBrainz: %s", track.name, err)
            return {}
        if recording is None:
            return {}
        mappings = await provider_mappings_from_urls(
            self.mass, relation_urls(recording.relations), MediaType.TRACK, exclude_domains=set()
        )
        return {mapping.provider_domain: mapping.item_id for mapping in mappings}

    async def _linked_copy(
        self,
        track: Track,
        provider: MusicProvider,
        linked: dict[str, str],
        ref_albums: list[Album],
    ) -> list[ProviderMapping]:
        """
        Return the copy on the provider MusicBrainz links the track to, when it is the track.

        :param track: The track to find a copy of.
        :param provider: The provider to fetch the copy from.
        :param linked: The item id of the linked track per provider domain.
        :param ref_albums: The track's albums, for the comparison.
        :return: The copy's mappings, or none when it is not linked, not fetched or not the track.
        """
        if not (item_id := linked.get(provider.domain)):
            return []
        try:
            provider_track = await self.mass.music.tracks.get_provider_item(
                item_id, provider.instance_id, allow_fallback=False, strict_provider_instance=True
            )
        except PROVIDER_FETCH_ERRORS as err:
            self.logger.debug(
                "Linked track %s on %s not fetched: %s", track.name, provider.name, err
            )
            return []
        if not provider_track.available or not compare_track(
            track, provider_track, strict=True, track_albums=ref_albums
        ):
            self.logger.debug(
                "Linked track %s on %s through MusicBrainz is not the track",
                track.name,
                provider.name,
            )
            return []
        self.logger.debug(
            "Linked track %s on %s through MusicBrainz is the track", track.name, provider.name
        )
        return list(provider_track.provider_mappings)

    async def _had_no_match(self, track: Track, provider: MusicProvider) -> bool:
        """
        Return whether the provider recently found no match for the track.

        :param track: The track to match.
        :param provider: The provider to search the match on.
        """
        return bool(
            await self.mass.cache.get(
                self._no_match_key(track, provider),
                provider=CACHE_PROVIDER,
                category=CACHE_CATEGORY_NO_TRACK_MATCH,
            )
        )

    def _remember_no_match(self, track: Track, provider: MusicProvider) -> None:
        """
        Remember for a while that the provider found no match for the track.

        :param track: The track that was matched.
        :param provider: The provider the match was searched on.
        """
        # stored in the background, so a cut short playback never interrupts the write
        self.mass.create_task(
            self.mass.cache.set(
                self._no_match_key(track, provider),
                True,
                expiration=NO_TRACK_MATCH_EXPIRATION,
                provider=CACHE_PROVIDER,
                category=CACHE_CATEGORY_NO_TRACK_MATCH,
            )
        )

    @staticmethod
    def _no_match_key(track: Track, provider: MusicProvider) -> str:
        """Return the cache key that records a provider without a match for a track."""
        # the item id of a track outside the library is only unique within its provider
        track_key = track.item_id if track.provider == "library" else track.uri
        return f"{track_key}/{provider.instance_id}"

    async def _update_mapping_audio_format(
        self, media_item: MediaItemType, mapping: ProviderMapping, audio_format: AudioFormat
    ) -> None:
        """Persist the audio format on a library item's provider mapping."""
        # the item or its mapping may be gone by now, e.g. removed while the queue held it
        with suppress(MediaNotFoundError):
            await self.mass.music.update_provider_mapping(
                media_item.media_type,
                media_item.item_id,
                mapping.provider_instance,
                mapping.item_id,
                audio_format=audio_format,
            )
