"""
Rich metadata enrichment for the Metadata Controller.

Provides the MetadataEnrichmentMixin, mixed into the MetaDataController, with the
per-mediatype updaters that merge metadata from the music and metadata providers
into library items (artists, albums, tracks, playlists, audiobooks and podcasts).
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from operator import itemgetter
from time import time
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import aiohttp
from music_assistant_models.enums import (
    AlbumType,
    ExternalID,
    MediaType,
    ProviderFeature,
    ProviderType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemImage,
    MediaItemMetadata,
    ProviderMapping,
    Track,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import VARIOUS_ARTISTS_MBID, VARIOUS_ARTISTS_NAME
from music_assistant.controllers.music.helpers import (
    discogs_external_id,
    fill_track_from_recording,
    merge_metadata,
    provider_mappings_from_urls,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.collections import merge_collections
from music_assistant.helpers.compare import compare_strings, is_explicit_album
from music_assistant.helpers.external_ids import (
    is_valid_barcode,
    is_valid_isrc,
    normalize_external_ids,
)
from music_assistant.helpers.provider_access import visible_music_sources
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.musicbrainz.provider import (
    MusicbrainzProvider,
    artist_type_and_life_span,
    is_clean_release,
    relation_urls,
)

from .constants import (
    CONF_ENABLE_ONLINE_METADATA,
    CONF_PREFER_LOCAL_GENRES,
    REFRESH_INTERVAL,
    REFRESH_RETRY_INTERVAL,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import Iterable, Sequence

    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.media_items import Audiobook, MediaItemType, Playlist, Podcast

    from music_assistant import MusicAssistant
    from music_assistant.models.media_capabilities import MusicDiscoveryMixin
    from music_assistant.models.metadata_provider import MetadataProvider
    from music_assistant.providers.musicbrainz.models import (
        MusicBrainzArtist,
        MusicBrainzBarcodeRelease,
        MusicBrainzRelease,
    )
    from music_assistant.providers.musicbrainz.provider import IdentifiedArtist

# how many reference albums and tracks an artist is identified on MusicBrainz through
MAX_MUSICBRAINZ_REF_ITEMS = 3
# how many top track titles an artist is searched on MusicBrainz by, at most
MAX_TOP_TRACK_TITLES = 25
_MUSICBRAINZ_ID_TYPES = {
    ExternalID.MB_ALBUM,
    ExternalID.MB_RELEASEGROUP,
    ExternalID.MB_RECORDING,
}
# the errors a metadata provider is expected to recover from, which make the item's
# refresh due again after REFRESH_RETRY_INTERVAL
_TEMPORARY_ERRORS = (
    aiohttp.ClientError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    TimeoutError,
)
# the sources of a refresh, in the order their values win on an update: the local metadata
# provider, the music folder, the music services, then the online metadata providers
_LOCAL_METADATA, _LOCAL_MUSIC, _MUSIC_SERVICE, _ONLINE_METADATA = range(4)
# the single-value metadata fields an update writes over the stored ones (besides the description)
_ARTIST_FIELDS = ("style", "mood", "life_span", "artist_entity_type", "label")
_ALBUM_FIELDS = ("review", "label", "release_date", "copyright", "explicit", "style", "mood")
_TRACK_FIELDS = ("copyright", "explicit", "grouping", "release_date", "style", "mood")
_LYRICS_ONLY = {ProviderFeature.TRACK_METADATA, ProviderFeature.LYRICS}


class _AlbumCopy(NamedTuple):
    """An album as one of its music services has it."""

    mapping: ProviderMapping
    album: Album
    tracks: list[Track]

    @property
    def marked_clean(self) -> bool:
        """Return whether the service marks every track, and not the album, as not explicit."""
        return (
            bool(self.tracks)
            and not self.album.metadata.explicit
            and all(track.metadata.explicit is False for track in self.tracks)
        )


class _CleanEditionLink(NamedTuple):
    """What an explicit library album has from its clean edition."""

    album_copies: list[ProviderMapping]
    # the (provider domain, track id) pairs of the clean edition on those services
    track_copies: set[tuple[str, str]]
    album_ids: set[tuple[ExternalID, str]]
    track_ids: set[tuple[ExternalID, str]]
    # the tracks of the album's own copies, by (provider domain, track id)
    own_tracks: dict[tuple[str, str], Track]


class MetadataEnrichmentMixin:
    """
    Rich metadata enrichment functionality for the MetaDataController.

    Expects to be mixed with a class providing ``mass``, ``logger``, ``config``
    and the ``providers``, ``preferred_language``, ``language_changed`` and
    ``link_providers_via_musicbrainz`` properties.
    """

    if TYPE_CHECKING:
        mass: MusicAssistant
        logger: logging.Logger
        config: CoreConfig

        @property
        def preferred_language(self) -> str: ...  # noqa: D102

        @property
        def language_changed(self) -> int: ...  # noqa: D102

        @property
        def providers(self) -> list[MetadataProvider]: ...  # noqa: D102

        @property
        def link_providers_via_musicbrainz(self) -> bool: ...  # noqa: D102

    @property
    def musicbrainz(self) -> MusicbrainzProvider | None:
        """Return the MusicBrainz provider, None when it is not loaded."""
        return cast("MusicbrainzProvider | None", self.mass.get_provider("musicbrainz"))

    async def follow_musicbrainz_relink(self, artist: Artist) -> Artist:
        """
        Move a library artist to another MusicBrainz artist when its own pages now lead there.

        After a move the artist has the new MusicBrainz id and is merged with a library artist
        that already has it. The old artist's Discogs id, biography, links and online images
        are dropped, and so are its pages that linking through MusicBrainz added. An artist
        keeps its id when it comes from a local source, as the id may come from tags, or when a
        page its stored MusicBrainz artist lists is in the library.

        :param artist: The library artist.
        :return: The library artist, as stored after a move.
        """
        if not artist.mbid or artist.mbid == VARIOUS_ARTISTS_MBID:
            return artist
        local_provs = cast("set[str]", get_global_cache_value("non_streaming_providers") or set())
        if not artist.provider_mappings or any(
            mapping.provider_instance in local_provs for mapping in artist.provider_mappings
        ):
            return artist
        if not (musicbrainz := self.musicbrainz):
            return artist
        try:
            # the refresh that links the artist right after asks for the same aggregate, so
            # the proxy fetches the artist from MusicBrainz only once
            async with (
                self.mass.cache.handle_refresh(True),
                musicbrainz.aggregate_answer(
                    MediaType.ARTIST, musicbrainz.aggregate_evidence(artist)
                ),
            ):
                details = await musicbrainz.get_artist_details(artist.mbid)
            new_mbid = await self._follow_musicbrainz_relink(musicbrainz, artist, details)
        except _TEMPORARY_ERRORS as err:
            self.logger.debug(
                "Artist %s could not be checked on MusicBrainz right now: %s", artist.name, err
            )
            return artist
        except InvalidDataError:
            # MusicBrainz no longer knows the stored id, so there is nothing to follow
            return artist
        if new_mbid is None:
            return artist
        await self._drop_online_metadata(artist)
        artist_id = await self.mass.music.artists.merge_library_artists_by_mbid(
            int(artist.item_id), new_mbid
        )
        return await self.mass.music.artists.get_library_item(artist_id)

    async def unlink_clean_edition(self, album: Album) -> Album:
        """
        Undo the link of an explicit library album to its clean edition on MusicBrainz.

        The clean edition's identifiers are removed from the album and its tracks, and so are
        the clean copies on other streaming services, so the album can be identified again. Copies in
        the library are always kept. An album stays as it is when it comes from a local source,
        as its identifiers may come from tags, when its own copy is not explicit or is itself
        the edition MusicBrainz labels clean, or when anything could not be looked up.

        :param album: The library album.
        :return: The library album, as stored afterwards.
        """
        if not album.mbid or not (musicbrainz := self.musicbrainz):
            return album
        local_provs = cast("set[str]", get_global_cache_value("non_streaming_providers") or set())
        if any(mapping.provider_instance in local_provs for mapping in album.provider_mappings):
            return album
        try:
            # the refresh that links the album right after asks for the same aggregate
            async with (
                self.mass.cache.handle_refresh(True),
                musicbrainz.aggregate_answer(
                    MediaType.ALBUM, musicbrainz.aggregate_evidence(album)
                ),
            ):
                release = await musicbrainz.get_release_details(album.mbid)
            if not is_clean_release(release):
                return album
            # everything is looked up first, so a failure leaves the album untouched
            if not (link := await self._clean_edition_link(album, release)):
                return album
        except (MusicAssistantError, aiohttp.ClientError, TimeoutError) as err:
            self.logger.debug(
                "Album %s could not be checked for a clean edition right now: %s", album.name, err
            )
            return album
        # an error from here on ends the refresh, which would go on with a half unlinked album
        await self._remove_clean_edition(album, link)
        self.logger.info(
            'Album "%s" is explicit and was unlinked from its clean edition %s',
            album.name,
            release.id,
        )
        return await self.mass.music.albums.get_library_item(album.item_id)

    async def _update_artist_metadata(  # noqa: PLR0915
        self, artist: Artist, force_refresh: bool = False
    ) -> None:
        """Get/update rich metadata for an artist."""
        # collect metadata from all (online) music + metadata providers
        # NOTE: we only do/allow this every REFRESH_INTERVAL
        language_outdated = self._description_language_outdated(artist.metadata)
        needs_refresh = (
            time() - (artist.metadata.last_refresh or 0)
        ) > REFRESH_INTERVAL or language_outdated
        if not (force_refresh or needs_refresh):
            return

        self.logger.debug("Updating metadata for Artist %s", artist.name)
        unique_keys: set[str] = set()

        # The bio is re-derived from the providers on every refresh. Each source's
        # metadata is collected with its rank and its description excluded from the
        # field merge; _apply_fresh_values picks the bio and the values that win below.
        sources: list[tuple[int, MediaItemMetadata]] = []
        source_missing = False

        # collect (local) metadata from all local providers
        local_provs = get_global_cache_value("non_streaming_providers")
        if TYPE_CHECKING:
            local_provs = cast("set[str]", local_provs)

        # collect metadata from all [music] providers
        # note that we sort the providers by priority so that we always
        # prefer local providers over online providers
        for prov_mapping in sorted(
            artist.provider_mappings, key=lambda x: x.priority, reverse=True
        ):
            prov = self.mass.get_provider(
                prov_mapping.provider_instance, provider_type=MusicProvider
            )
            if prov is None:
                # a music source that is set up but unreachable has no say this time
                source_missing |= self._music_source_unreachable(prov_mapping.provider_instance)
                continue
            # prefer domain for streaming providers as the catalog is the same across instances
            prov_key = prov.domain if prov.is_streaming_provider else prov.instance_id
            if prov_key in unique_keys:
                continue
            unique_keys.add(prov_key)
            with suppress(MediaNotFoundError):
                prov_item = await self.mass.music.artists.get_provider_item(
                    prov_mapping.item_id,
                    prov_mapping.provider_instance,
                    force_refresh=force_refresh,
                )
                # a provider miss hands back the stored library item, which is not fresh
                if prov_item.provider != "library":
                    sources.append((_music_source_rank(prov), prov_item.metadata))
                merge_metadata(artist.metadata, _without_description(prov_item.metadata))

        # The musicbrainz ID is mandatory for all metadata lookups
        merge_mbid: str | None = None
        reliable = bool(artist.mbid)
        retry_soon = False
        if not artist.mbid:
            try:
                found = await self._get_artist_mbid(artist, force_refresh=force_refresh)
            except _TEMPORARY_ERRORS as err:
                found = None
                retry_soon = True
                self.logger.debug(
                    "Artist %s could not be identified on MusicBrainz right now: %s",
                    artist.name,
                    err,
                )
            if found:
                artist.mbid, by_name = found
                merge_mbid = None if by_name else artist.mbid
                reliable = not by_name
        # a failed identification leaves the MusicBrainz lookup marker unset for a later retry
        if not retry_soon:
            own_mbid = artist.mbid
            retry_soon = await self._link_artist_to_musicbrainz(
                artist, follow_merged=reliable, force_refresh=force_refresh
            )
            if own_mbid and artist.mbid != own_mbid:
                # the id an artist merged on MusicBrainz led to is as reliable as the old one
                merge_mbid = artist.mbid

        # don't merge online genres on top of source-supplied ones; propagation-derived
        # genres also count as a local source so they survive metadata refreshes
        prefer_local_genres = self.config.get_value(CONF_PREFER_LOCAL_GENRES) and (
            bool(artist.metadata.genres)
            or await self.mass.music.genres.has_derived_genre_mappings(
                MediaType.ARTIST, artist.item_id
            )
        )

        # collect metadata from all [metadata] providers, the online ones only when enabled
        # TODO: Utilize a global (cloud) cache for metadata lookups to save on API calls
        online_enabled = bool(self.config.get_value(CONF_ENABLE_ONLINE_METADATA) and artist.mbid)
        # a local provider's images replace the stored ones instead of filling gaps
        local_images: dict[str, list[MediaItemImage]] = {}
        for provider in self.providers:
            if ProviderFeature.ARTIST_METADATA not in provider.supported_features:
                continue
            if not (online_enabled or provider.is_local):
                continue
            try:
                # a forced refresh asks the provider again, rather than reading a cached result
                async with self.mass.cache.handle_refresh(force_refresh):
                    metadata = await provider.get_artist_metadata(artist)
            except _TEMPORARY_ERRORS as err:
                retry_soon = True
                self.logger.debug(
                    "Metadata for Artist %s is not available from provider %s right now: %s",
                    artist.name,
                    provider.name,
                    err,
                )
                continue
            except Exception as err:
                self.logger.warning(
                    "Error fetching metadata for Artist %s from provider %s: %s",
                    artist.name,
                    provider.name,
                    err,
                    exc_info=err if self.logger.isEnabledFor(10) else None,
                )
                continue
            if provider.is_local:
                _drop_provider_images(artist.metadata, provider.instance_id)
                local_images[provider.instance_id] = list(metadata.images or []) if metadata else []
            if metadata:
                if (
                    provider.is_local
                    and metadata.genres
                    and self.config.get_value(CONF_PREFER_LOCAL_GENRES)
                ):
                    prefer_local_genres = True
                if prefer_local_genres and not provider.is_local:
                    metadata = replace(metadata, genres=None)
                sources.append((_metadata_source_rank(provider), metadata))
                merge_metadata(artist.metadata, _without_description(metadata))
                self.logger.debug(
                    "Fetched metadata for Artist %s on provider %s",
                    artist.name,
                    provider.name,
                )
        replacements = self._apply_fresh_values(
            artist.metadata,
            sources,
            _ARTIST_FIELDS,
            self._replaces_stored_values(artist, force_refresh, retry_soon or source_missing),
            language_outdated,
        )
        if replacements or local_images:
            await self.mass.music.artists.replace_metadata(
                artist.item_id, replacements, local_images
            )

        # update final item in library database
        # set timestamp, used to determine when this function was last called
        artist.metadata.last_refresh = _refresh_timestamp(
            retry_soon, self.language_changed if language_outdated else 0
        )
        await self.mass.music.artists.update_item_in_library(artist.item_id, artist)
        # an id a name search found may belong to a namesake, so only a reliable one merges
        if merge_mbid:
            await self.mass.music.artists.merge_library_artists_by_mbid(
                int(artist.item_id), merge_mbid
            )

    def _select_description(
        self,
        candidates: Sequence[tuple[str | None, str]],
        prev_description: str | None,
        prev_description_language: str | None,
    ) -> tuple[str | None, str | None]:
        """
        Return the chosen ``(description, language)`` for the item this refresh.

        :param candidates: ``(language, text)`` tuples in source order (local sources first,
            then music services, then the online metadata providers).
        :param prev_description: Description stored before this refresh.
        :param prev_description_language: Language of the description stored before this refresh.
        """
        pref = self.preferred_language
        # 1. first candidate in the user's preferred language
        for lang, text in candidates:
            if lang == pref:
                return text, lang
        # 2. keep a stored preferred-language bio rather than downgrade
        if prev_description is not None and prev_description_language == pref:
            return prev_description, prev_description_language
        # 3. English fallback, same priority order
        for lang, text in candidates:
            if lang == "en":
                return text, lang
        # 4. last resort: highest-priority bio in any (incl. unknown) language
        if candidates:
            lang, text = candidates[0]
            return text, lang
        return prev_description, prev_description_language

    def _apply_fresh_values(
        self,
        metadata: MediaItemMetadata,
        sources: list[tuple[int, MediaItemMetadata]],
        field_names: Sequence[str],
        replace_stored: bool,
        language_outdated: bool = False,
    ) -> dict[str, Any]:
        """
        Set the description and the fresh values of a refresh on an item's metadata.

        Of each field, the first source in rank order with a value wins.

        :param metadata: The item's stored metadata, with the sources' values other than the
            description merged in.
        :param sources: ``(rank, metadata)`` of each source of the refresh.
        :param field_names: The single-value fields the refresh may write over the stored ones.
        :param replace_stored: Whether the values of every source replace the stored ones,
            else only those of a local metadata provider.
        :param language_outdated: Whether the stored description is in a language the user
            changed away from, so one in the preferred language may replace it.
        :return: The values to write over the stored ones.
        """
        sources = sorted(sources, key=itemgetter(0))
        # a local text without a language counts as written in the user's language
        candidates = [
            (
                rank,
                source.description_language
                or (self.preferred_language if rank < _MUSIC_SERVICE else None),
                source.description,
            )
            for rank, source in sources
            if source.description
        ]
        prev_description = (metadata.description, metadata.description_language)
        description, language = self._select_description(
            [(lang, text) for _, lang, text in candidates], *prev_description
        )
        winner = next(
            (rank for rank, lang, text in candidates if (lang, text) == (language, description)),
            None,
        )
        replacements: dict[str, Any] = {}
        # a run that only fills gaps keeps a stored description, unless a local metadata
        # provider supplies one or the stored one is in a language the user changed away from
        if winner is not None and (
            replace_stored
            or winner == _LOCAL_METADATA
            or metadata.description is None
            or (language_outdated and language == self.preferred_language)
        ):
            if (description, language) != prev_description:
                # a library update keeps a stored description, so a new one is written explicitly
                replacements |= {"description": description, "description_language": language}
            metadata.description, metadata.description_language = description, language
        fresh = MediaItemMetadata()
        for rank, source in sources:
            if replace_stored or rank == _LOCAL_METADATA:
                # an empty text is no value, so a later source can still supply one
                values = {name: getattr(source, name) for name in field_names}
                merge_metadata(
                    fresh,
                    MediaItemMetadata(**{k: v for k, v in values.items() if v != ""}),
                )
        # stored dates no source supplies complete a fresh life span
        merge_metadata(fresh, MediaItemMetadata(life_span=metadata.life_span))
        for name in field_names:
            value = getattr(fresh, name)
            if value is not None and value != getattr(metadata, name):
                setattr(metadata, name, value)
                replacements[name] = value
        return replacements

    def _replaces_stored_values(
        self, item: Artist | Album | Track, force_refresh: bool, source_failed: bool
    ) -> bool:
        """
        Return whether a refresh may write its values over the stored ones of an item.

        :param item: The item being refreshed.
        :param force_refresh: Whether the refresh is forced.
        :param source_failed: Whether a source could not be reached during the refresh.
        """
        if force_refresh and source_failed:
            self.logger.info(
                "Update metadata of %s only filled in missing information, as a source "
                "could not be reached; try again later",
                item.name,
            )
        return force_refresh and not source_failed

    def _description_language_outdated(self, metadata: MediaItemMetadata) -> bool:
        """Return whether an item's description is in a language the user changed away from."""
        return bool(
            metadata.description
            and metadata.description_language
            and metadata.description_language != self.preferred_language
            and (metadata.last_refresh or 0) < self.language_changed
        )

    def _music_source_unreachable(self, provider_instance: str) -> bool:
        """
        Return whether a music source that is not loaded is set up and switched on.

        :param provider_instance: The instance id of the music source.
        """
        return bool(
            self.mass.config.get_raw_provider_config_value(provider_instance, "enabled", False)
        )

    async def _update_album_metadata(  # noqa: PLR0915
        self, album: Album, force_refresh: bool = False
    ) -> None:
        """Get/update rich metadata for an album."""
        # collect metadata from all (online) music + metadata providers
        # NOTE: we only do/allow this every REFRESH_INTERVAL
        language_outdated = self._description_language_outdated(album.metadata)
        needs_refresh = (
            time() - (album.metadata.last_refresh or 0)
        ) > REFRESH_INTERVAL or language_outdated
        if not (force_refresh or needs_refresh):
            return

        self.logger.debug("Updating metadata for Album %s", album.name)
        sources: list[tuple[int, MediaItemMetadata]] = []
        source_missing = False

        # collect metadata from all [music] providers
        # note that we sort the providers by priority so that we always
        # prefer local providers over online providers
        unique_keys: set[str] = set()
        for prov_mapping in sorted(album.provider_mappings, key=lambda x: x.priority, reverse=True):
            prov = self.mass.get_provider(
                prov_mapping.provider_instance, provider_type=MusicProvider
            )
            if prov is None:
                # a music source that is set up but unreachable has no say this time
                source_missing |= self._music_source_unreachable(prov_mapping.provider_instance)
                continue
            # prefer domain for streaming providers as the catalog is the same across instances
            prov_key = prov.domain if prov.is_streaming_provider else prov.instance_id
            if prov_key in unique_keys:
                continue
            unique_keys.add(prov_key)
            with suppress(MediaNotFoundError):
                prov_item = await self.mass.music.albums.get_provider_item(
                    prov_mapping.item_id,
                    prov_mapping.provider_instance,
                    force_refresh=force_refresh,
                )
                # a provider miss hands back the stored library item, which is not fresh
                if prov_item.provider != "library":
                    sources.append((_music_source_rank(prov), prov_item.metadata))
                album.metadata.update(_without_description(prov_item.metadata))
                # backfill identifiers (e.g. barcode) missing on a sparse library add
                album.external_ids.update(prov_item.external_ids)
                if not album.artists and prov_item.artists:
                    album.artists = UniqueList(prov_item.artists)
                if album.year is None and prov_item.year:
                    album.year = prov_item.year
                if album.album_type == AlbumType.UNKNOWN:
                    album.album_type = prov_item.album_type

        # identify the album on MusicBrainz before the metadata providers need its id
        retry_soon = await self._link_album_to_musicbrainz(album, force_refresh=force_refresh)

        # don't merge online genres on top of source-supplied ones; propagation-derived
        # genres also count as a local source so they survive metadata refreshes
        prefer_local_genres = self.config.get_value(CONF_PREFER_LOCAL_GENRES) and (
            bool(album.metadata.genres)
            or await self.mass.music.genres.has_derived_genre_mappings(
                MediaType.ALBUM, album.item_id
            )
        )

        # collect metadata from all (online) [metadata] providers
        # TODO: Utilize a global (cloud) cache for metadata lookups to save on API calls
        if self.config.get_value(CONF_ENABLE_ONLINE_METADATA):
            for provider in self.providers:
                if ProviderFeature.ALBUM_METADATA not in provider.supported_features:
                    continue
                try:
                    # a forced refresh asks the provider again, rather than reading a cached result
                    async with self.mass.cache.handle_refresh(force_refresh):
                        metadata = await provider.get_album_metadata(album)
                except _TEMPORARY_ERRORS as err:
                    retry_soon = True
                    self.logger.debug(
                        "Metadata for Album %s is not available from provider %s right now: %s",
                        album.name,
                        provider.name,
                        err,
                    )
                    continue
                except Exception as err:
                    self.logger.warning(
                        "Error fetching metadata for Album %s from provider %s: %s",
                        album.name,
                        provider.name,
                        err,
                        exc_info=err if self.logger.isEnabledFor(10) else None,
                    )
                    continue
                if metadata:
                    if prefer_local_genres:
                        metadata = replace(metadata, genres=None)
                    sources.append((_metadata_source_rank(provider), metadata))
                    album.metadata.update(_without_description(metadata))
                    self.logger.debug(
                        "Fetched metadata for Album %s on provider %s",
                        album.name,
                        provider.name,
                    )
        if replacements := self._apply_fresh_values(
            album.metadata,
            sources,
            _ALBUM_FIELDS,
            self._replaces_stored_values(album, force_refresh, retry_soon or source_missing),
            language_outdated,
        ):
            await self.mass.music.albums.replace_metadata(album.item_id, replacements)
        # update final item in library database
        # set timestamp, used to determine when this function was last called
        album.metadata.last_refresh = _refresh_timestamp(
            retry_soon, self.language_changed if language_outdated else 0
        )
        await self.mass.music.albums.update_item_in_library(album.item_id, album)

    async def _update_track_metadata(  # noqa: PLR0915
        self, track: Track, force_refresh: bool = False
    ) -> None:
        """Get/update rich metadata for a track."""
        # collect metadata from all (online) music + metadata providers
        # NOTE: we only do/allow this every REFRESH_INTERVAL
        language_outdated = self._description_language_outdated(track.metadata)
        needs_refresh = (
            time() - (track.metadata.last_refresh or 0)
        ) > REFRESH_INTERVAL or language_outdated
        if not (force_refresh or needs_refresh):
            return

        self.logger.debug("Updating metadata for Track %s", track.name)
        sources: list[tuple[int, MediaItemMetadata]] = []
        source_missing = False
        local_source_has_lyrics = False

        prev_lyrics = (
            track.metadata.lyrics,
            track.metadata.lrc_lyrics,
            track.metadata.word_lyrics,
        )
        if force_refresh:
            # drop the stored lyrics so they are looked up again
            track.metadata.lyrics = None
            track.metadata.lrc_lyrics = None
            track.metadata.word_lyrics = None

        # collect metadata from all [music] providers
        # note that we sort the providers by priority so that we always
        # prefer local providers over online providers
        unique_keys: set[str] = set()
        for prov_mapping in sorted(track.provider_mappings, key=lambda x: x.priority, reverse=True):
            prov = self.mass.get_provider(
                prov_mapping.provider_instance, provider_type=MusicProvider
            )
            if prov is None:
                # a music source that is set up but unreachable has no say this time
                source_missing |= self._music_source_unreachable(prov_mapping.provider_instance)
                continue
            # prefer domain for streaming providers as the catalog is the same across instances
            prov_key = prov.domain if prov.is_streaming_provider else prov.instance_id
            if prov_key in unique_keys:
                continue
            unique_keys.add(prov_key)
            with suppress(MediaNotFoundError):
                prov_item = await self.mass.music.tracks.get_provider_item(
                    prov_mapping.item_id,
                    prov_mapping.provider_instance,
                    force_refresh=force_refresh,
                )
                # a provider miss hands back the stored library item, which is not fresh
                if prov_item.provider != "library":
                    sources.append((_music_source_rank(prov), prov_item.metadata))
                    local_source_has_lyrics |= not prov.is_streaming_provider and bool(
                        prov_item.metadata.lyrics
                        or prov_item.metadata.lrc_lyrics
                        or prov_item.metadata.word_lyrics
                    )
                track.metadata.update(_without_description(prov_item.metadata))
                # a provider's full track carries the ISRCs its album listing may leave out
                for id_type, value in prov_item.external_ids:
                    if id_type == ExternalID.ISRC and is_valid_isrc(value):
                        track.add_external_id(ExternalID.ISRC, value)

        # identify the track on MusicBrainz before the metadata providers need its id
        retry_soon = await self._link_track_to_musicbrainz(track, force_refresh=force_refresh)

        # don't merge online genres on top of source-supplied ones
        prefer_local_genres = self.config.get_value(CONF_PREFER_LOCAL_GENRES) and bool(
            track.metadata.genres
        )

        # collect metadata from all [metadata] providers
        # Only fetch metadata from these sources if force_refresh is set OR
        # if the track needs a refresh (based on REFRESH_INTERVAL) AND
        # online metadata is enabled.
        if (force_refresh or needs_refresh) and self.config.get_value(CONF_ENABLE_ONLINE_METADATA):
            for provider in self.providers:
                if ProviderFeature.TRACK_METADATA not in provider.supported_features:
                    continue
                if local_source_has_lyrics and provider.supported_features <= _LYRICS_ONLY:
                    continue

                try:
                    # a forced refresh asks the provider again, rather than reading a cached result
                    async with self.mass.cache.handle_refresh(force_refresh):
                        metadata = await provider.get_track_metadata(track)
                except _TEMPORARY_ERRORS as err:
                    retry_soon = True
                    self.logger.debug(
                        "Metadata for Track %s is not available from provider %s right now: %s",
                        track.name,
                        provider.name,
                        err,
                    )
                    continue
                except Exception as err:
                    self.logger.warning(
                        "Error fetching metadata for Track %s from provider %s: %s",
                        track.name,
                        provider.name,
                        err,
                        exc_info=err if self.logger.isEnabledFor(10) else None,
                    )
                    continue
                if metadata:
                    if local_source_has_lyrics:
                        metadata = replace(metadata, lyrics=None, lrc_lyrics=None, word_lyrics=None)
                    if prefer_local_genres:
                        metadata = replace(metadata, genres=None)
                    sources.append((_metadata_source_rank(provider), metadata))
                    track.metadata.update(_without_description(metadata))
                    self.logger.debug(
                        "Fetched metadata for Track %s on provider %s",
                        track.name,
                        provider.name,
                    )
        if force_refresh and not (
            track.metadata.lyrics or track.metadata.lrc_lyrics or track.metadata.word_lyrics
        ):
            # finding no lyrics says nothing about the stored ones, so they are kept
            (
                track.metadata.lyrics,
                track.metadata.lrc_lyrics,
                track.metadata.word_lyrics,
            ) = prev_lyrics
        elif force_refresh:
            # Keep the stored word document only when the refreshed line/plain
            # lyrics are unchanged; otherwise they describe different lyrics.
            if (
                track.metadata.word_lyrics is None
                and prev_lyrics[2] is not None
                and track.metadata.lyrics == prev_lyrics[0]
                and track.metadata.lrc_lyrics == prev_lyrics[1]
            ):
                track.metadata.word_lyrics = prev_lyrics[2]
            # the library keeps stored lyrics on an update, so the refreshed ones are written over
            await self.mass.music.tracks.replace_metadata(
                track.item_id,
                {
                    "lyrics": track.metadata.lyrics,
                    "lrc_lyrics": track.metadata.lrc_lyrics,
                    "word_lyrics": track.metadata.word_lyrics,
                },
            )
        if replacements := self._apply_fresh_values(
            track.metadata,
            sources,
            _TRACK_FIELDS,
            self._replaces_stored_values(track, force_refresh, retry_soon or source_missing),
            language_outdated,
        ):
            await self.mass.music.tracks.replace_metadata(track.item_id, replacements)
        # set timestamp, used to determine when this function was last called
        track.metadata.last_refresh = _refresh_timestamp(
            retry_soon, self.language_changed if language_outdated else 0
        )
        # update final item in library database
        await self.mass.music.tracks.update_item_in_library(track.item_id, track)

    async def _update_playlist_metadata(
        self, playlist: Playlist, force_refresh: bool = False
    ) -> None:
        """Get/update rich metadata for a playlist."""
        # collect metadata from the playlist tracks and the metadata providers
        # NOTE: we only do/allow this every REFRESH_INTERVAL
        needs_refresh = (time() - (playlist.metadata.last_refresh or 0)) > REFRESH_INTERVAL
        if not (force_refresh or needs_refresh):
            return
        self.logger.debug("Updating metadata for Playlist %s", playlist.name)
        playlist.metadata.genres = set()
        playlist_genres: dict[str, int] = {}
        # retrieve metadata for the playlist from the tracks (such as genres etc.)
        # TODO: retrieve style/mood ?
        async for track in self.mass.music.playlists.iter_tracks(
            playlist.item_id, playlist.provider
        ):
            if track.metadata.genres:
                genres = track.metadata.genres
            elif (
                isinstance(track, Track)
                and track.album
                and isinstance(track.album, Album)
                and track.album.metadata.genres
            ):
                genres = track.album.metadata.genres
            else:
                genres = set()
            for genre in genres:
                if genre not in playlist_genres:
                    playlist_genres[genre] = 0
                playlist_genres[genre] += 1
            await asyncio.sleep(0)  # yield to eventloop

        playlist_genres_filtered = {genre for genre, count in playlist_genres.items() if count > 5}
        playlist_genres_filtered = set(list(playlist_genres_filtered)[:8])
        playlist.metadata.genres.update(playlist_genres_filtered)

        # Collect metadata from metadata providers (e.g. playlist_metadata)
        for provider in self.providers:
            if ProviderFeature.PLAYLIST_METADATA not in provider.supported_features:
                continue
            try:
                if prov_metadata := await provider.get_playlist_metadata(playlist):
                    playlist.metadata.update(prov_metadata)
                    self.logger.debug(
                        "Retrieved playlist metadata from provider %s for %s",
                        provider.name,
                        playlist.name,
                    )
            except MusicAssistantError as err:
                self.logger.warning(
                    "Error retrieving playlist metadata from provider %s for %s: %s",
                    provider.name,
                    playlist.name,
                    err,
                    exc_info=err if self.logger.isEnabledFor(10) else None,
                )
        # set timestamp, used to determine when this function was last called
        playlist.metadata.last_refresh = int(time())
        # update final item in library database
        await self.mass.music.playlists.update_item_in_library(
            playlist.item_id, playlist, overwrite=True
        )

    async def _update_audiobook_metadata(
        self, audiobook: Audiobook, force_refresh: bool = False
    ) -> None:
        """Get/update rich metadata for an audiobook."""
        # collect metadata from all (online) music + metadata providers
        # NOTE: we only do/allow this every REFRESH_INTERVAL
        needs_refresh = (time() - (audiobook.metadata.last_refresh or 0)) > REFRESH_INTERVAL
        if not (force_refresh or needs_refresh):
            return

        self.logger.debug("Updating metadata for Audiobook %s", audiobook.name)

        # collect metadata from all [music] providers
        # note that we sort the providers by priority so that we always
        # prefer local providers over online providers
        unique_keys: set[str] = set()
        prov_images: UniqueList[MediaItemImage] | None = None
        collection_sources: list[Audiobook] = []
        source_missing = False
        for prov_mapping in sorted(
            audiobook.provider_mappings, key=lambda x: x.priority, reverse=True
        ):
            prov = self.mass.get_provider(
                prov_mapping.provider_instance, provider_type=MusicProvider
            )
            if prov is None:
                # a music source that is set up but unreachable has no say this time
                source_missing |= self._music_source_unreachable(prov_mapping.provider_instance)
                continue
            # prefer domain for streaming providers as the catalog is the same across instances
            prov_key = prov.domain if prov.is_streaming_provider else prov.instance_id
            if prov_key in unique_keys:
                continue
            unique_keys.add(prov_key)
            with suppress(MediaNotFoundError):
                prov_item = await self.mass.music.audiobooks.get_provider_item(
                    prov_mapping.item_id, prov_mapping.provider_instance
                )
                if prov_images is None and prov_item.metadata.images:
                    prov_images = prov_item.metadata.images
                # a provider miss hands back the stored library item, which is not fresh
                if prov_item.provider != "library" and prov_item.metadata.collections is not None:
                    collection_sources.append(prov_item)
                audiobook.metadata.update(prov_item.metadata)
                if audiobook.publisher is None and prov_item.publisher:
                    audiobook.publisher = prov_item.publisher
                if not audiobook.authors and prov_item.authors:
                    audiobook.authors = prov_item.authors
                if not audiobook.narrators and prov_item.narrators:
                    audiobook.narrators = prov_item.narrators
                if not audiobook.duration and prov_item.duration:
                    audiobook.duration = prov_item.duration

        # no way to select a cover for audiobooks, so replace rather than merge the
        # images to keep it in sync with the provider; revisit if a picker is added
        if prov_images is not None:
            audiobook.metadata.images = prov_images
        # replaced as well, or a book moved to another series stays in the old one
        if collection_sources and not source_missing:
            # as stored, since the audiobook leaves out what the current user may not see
            stored = await self.mass.music.audiobooks._get_stored_metadata(int(audiobook.item_id))
            collections = stored.collections
            series_found = False
            for prov_item in collection_sources:
                collections = merge_collections(
                    collections, prov_item, replace_series=not series_found
                )
                # the folders of an account say nothing about the series
                series_found |= any(
                    x.provider_instance is None for x in prov_item.metadata.collections or ()
                )
            audiobook.metadata.collections = collections
            if collections != (stored.collections or []):
                await self.mass.music.audiobooks.replace_metadata(
                    audiobook.item_id, {"collections": collections}
                )

        # update final item in library database
        # set timestamp, used to determine when this function was last called
        audiobook.metadata.last_refresh = int(time())
        await self.mass.music.audiobooks.update_item_in_library(audiobook.item_id, audiobook)

    async def _update_podcast_metadata(self, podcast: Podcast, force_refresh: bool = False) -> None:
        """Get/update rich metadata for a podcast."""
        # collect metadata from all (online) music + metadata providers
        # NOTE: we only do/allow this every REFRESH_INTERVAL
        needs_refresh = (time() - (podcast.metadata.last_refresh or 0)) > REFRESH_INTERVAL
        if not (force_refresh or needs_refresh):
            return

        self.logger.debug("Updating metadata for Podcast %s", podcast.name)

        # collect metadata from all [music] providers
        # note that we sort the providers by priority so that we always
        # prefer local providers over online providers
        unique_keys: set[str] = set()
        prov_images: UniqueList[MediaItemImage] | None = None
        episode_count = 0
        for prov_mapping in sorted(
            podcast.provider_mappings, key=lambda x: x.priority, reverse=True
        ):
            prov = self.mass.get_provider(
                prov_mapping.provider_instance, provider_type=MusicProvider
            )
            if prov is None:
                continue
            # prefer domain for streaming providers as the catalog is the same across instances
            prov_key = prov.domain if prov.is_streaming_provider else prov.instance_id
            if prov_key in unique_keys:
                continue
            unique_keys.add(prov_key)
            with suppress(MediaNotFoundError):
                prov_item = await self.mass.music.podcasts.get_provider_item(
                    prov_mapping.item_id, prov_mapping.provider_instance
                )
                if prov_images is None and prov_item.metadata.images:
                    prov_images = prov_item.metadata.images
                podcast.metadata.update(prov_item.metadata)
                if podcast.publisher is None and prov_item.publisher:
                    podcast.publisher = prov_item.publisher
                episode_count = max(episode_count, prov_item.total_episodes or 0)

        # no way to select a cover for podcasts, so replace rather than merge the
        # images to keep it in sync with the provider; revisit if a picker is added
        if prov_images is not None:
            podcast.metadata.images = prov_images
        # the details a refresh reads may be cached, so only the sync lowers the count
        if episode_count > (podcast.total_episodes or 0):
            podcast.total_episodes = episode_count

        # update final item in library database
        # set timestamp, used to determine when this function was last called
        podcast.metadata.last_refresh = int(time())
        await self.mass.music.podcasts.update_item_in_library(podcast.item_id, podcast)

    async def _link_artist_to_musicbrainz(
        self, artist: Artist, follow_merged: bool = True, force_refresh: bool = False
    ) -> bool:
        """
        Fill in an artist's Discogs id and link it to the music providers MusicBrainz knows.

        :param artist: The library artist to link.
        :param follow_merged: Give an artist MusicBrainz merged into another the other's id; not
            for an id only a name search found, which may belong to a namesake.
        :param force_refresh: Whether to ask MusicBrainz again rather than read a cached answer.
        :return: Whether the lookup failed temporarily, which makes the item due for a refresh
            again soon.
        """
        if not (musicbrainz := self.musicbrainz):
            return False
        # the Various Artists entity is nobody's discography, so it is not linked anywhere
        if artist.mbid and artist.mbid != VARIOUS_ARTISTS_MBID:
            try:
                # a forced refresh asks MusicBrainz again, rather than reading a cached result
                async with (
                    self.mass.cache.handle_refresh(force_refresh),
                    musicbrainz.aggregate_answer(
                        MediaType.ARTIST, musicbrainz.aggregate_evidence(artist)
                    ),
                ):
                    details = await musicbrainz.get_artist_details(artist.mbid)
                if follow_merged:
                    # MusicBrainz answers a merged artist's old id with the artist it was merged into
                    await self._follow_merged_id(artist, details.id)
                entity_type, life_span = artist_type_and_life_span(details)
                merge_metadata(
                    artist.metadata,
                    MediaItemMetadata(artist_entity_type=entity_type, life_span=life_span),
                )
                urls = relation_urls(details.relations)
                if not artist.get_external_id(ExternalID.DISCOGS) and (
                    discogs := discogs_external_id(urls, MediaType.ARTIST)
                ):
                    artist.add_external_id(*discogs)
                if self.link_providers_via_musicbrainz:
                    await self.mass.music.artists.link_musicbrainz_mappings(artist, urls)
            except _TEMPORARY_ERRORS as err:
                self.logger.debug(
                    "Artist %s could not be looked up on MusicBrainz right now: %s",
                    artist.name,
                    err,
                )
                return True
            except MediaNotFoundError:
                # an item removed from the library meanwhile ends the whole update
                raise
            except Exception as err:
                self.logger.warning(
                    "Error linking Artist %s through MusicBrainz: %s",
                    artist.name,
                    err,
                    exc_info=err if self.logger.isEnabledFor(10) else None,
                )
                return False
        artist.metadata.last_musicbrainz_lookup = int(time())
        return False

    async def _link_album_to_musicbrainz(self, album: Album, force_refresh: bool = False) -> bool:
        """
        Identify an album on MusicBrainz, fill in what it knows and link it and its tracks.

        :param album: The library album to link.
        :param force_refresh: Whether to ask MusicBrainz again rather than read a cached answer.
        :return: Whether the lookup failed temporarily, which makes the item due for a refresh
            again soon.
        """
        if not (musicbrainz := self.musicbrainz):
            return False
        try:
            db_tracks = await self.mass.music.albums.get_library_album_tracks(album.item_id)
            explicit = is_explicit_album(album, db_tracks)
            edition: MusicBrainzBarcodeRelease | None = None
            async with musicbrainz.aggregate_answer(
                MediaType.ALBUM, musicbrainz.aggregate_evidence(album)
            ):
                # a forced refresh asks MusicBrainz again, rather than reading a cached result
                async with self.mass.cache.handle_refresh(force_refresh):
                    release = await musicbrainz.resolve_release(
                        album, library_track_count=len(db_tracks) or None, explicit=explicit
                    )
                    if release is not None and db_tracks:
                        edition = await musicbrainz.digital_edition(
                            release, len(db_tracks), explicit=explicit
                        )
                if (
                    release is not None
                    and album.mbid
                    and album.mbid.casefold() != release.id.casefold()
                ):
                    await self._follow_merged_release(musicbrainz, album, release.id, force_refresh)
            if release is None:
                self.logger.debug("Album %s was not found on MusicBrainz", album.name)
            else:
                urls = relation_urls(release.relations)
                _fill_album_from_release(album, release, urls)
                link_providers = self.link_providers_via_musicbrainz
                if link_providers:
                    await self.mass.music.albums.link_musicbrainz_mappings(album, urls)
                    if edition is not None:
                        # the release group's single digital edition is the album too
                        await self.mass.music.albums.link_musicbrainz_mappings(
                            album, relation_urls(edition.relations)
                        )
                await self.mass.music.albums.link_album_tracks(
                    album, db_tracks, release, link_providers=link_providers
                )
        except _TEMPORARY_ERRORS as err:
            self.logger.debug(
                "Album %s could not be looked up on MusicBrainz right now: %s", album.name, err
            )
            return True
        except Exception as err:
            # an album removed from the library meanwhile ends the whole update, a track of
            # it merged away meanwhile does not
            if isinstance(err, MediaNotFoundError) and not await self._in_library(album):
                raise
            self.logger.warning(
                "Error linking Album %s through MusicBrainz: %s",
                album.name,
                err,
                exc_info=err if self.logger.isEnabledFor(10) else None,
            )
            return False
        album.metadata.last_musicbrainz_lookup = int(time())
        return False

    async def _link_track_to_musicbrainz(self, track: Track, force_refresh: bool = False) -> bool:
        """
        Identify a track on MusicBrainz, fill in its recording id and ISRCs and link it.

        :param track: The library track to link.
        :param force_refresh: Whether to ask MusicBrainz again rather than read a cached answer.
        :return: Whether the lookup failed temporarily, which makes the item due for a refresh
            again soon.
        """
        if not (musicbrainz := self.musicbrainz):
            return False
        try:
            if not track.mbid and await self._take_recording_from_album_releases(
                musicbrainz, track, force_refresh
            ):
                # lined up like the album's other tracks, which get no lookup of their own
                track.metadata.last_musicbrainz_lookup = int(time())
                return False
            # a forced refresh asks MusicBrainz again, rather than reading a cached result
            async with self.mass.cache.handle_refresh(force_refresh):
                recording = await musicbrainz.resolve_recording(track)
            if recording is None:
                self.logger.debug("Track %s was not found on MusicBrainz", track.name)
            else:
                fill_track_from_recording(track, recording)
                await self.mass.music.tracks.merge_recording_duplicates(track)
                if self.link_providers_via_musicbrainz:
                    await self.mass.music.tracks.link_musicbrainz_mappings(
                        track, relation_urls(recording.relations)
                    )
        except _TEMPORARY_ERRORS as err:
            self.logger.debug(
                "Track %s could not be looked up on MusicBrainz right now: %s", track.name, err
            )
            return True
        except MediaNotFoundError:
            # an item removed from the library meanwhile ends the whole update
            raise
        except Exception as err:
            self.logger.warning(
                "Error linking Track %s through MusicBrainz: %s",
                track.name,
                err,
                exc_info=err if self.logger.isEnabledFor(10) else None,
            )
            return False
        track.metadata.last_musicbrainz_lookup = int(time())
        return False

    async def _follow_merged_release(
        self, musicbrainz: MusicbrainzProvider, album: Album, release_id: str, force_refresh: bool
    ) -> None:
        """
        Give an album the release its stored release was merged into on MusicBrainz.

        A stored release MusicBrainz does not answer for is kept, as the MusicBrainz mirror may
        not have it yet.

        :param musicbrainz: The MusicBrainz provider.
        :param album: The library album, stored with the new id.
        :param release_id: The id of the release the album was identified as.
        :param force_refresh: Whether to ask MusicBrainz again rather than read a cached answer.
        """
        try:
            # the identify step looked the stored release up first, so this reads its answer
            # again, except on a forced refresh, whose fresh answer may not be cached yet
            async with self.mass.cache.handle_refresh(force_refresh):
                stored = await musicbrainz.get_release_details(album.mbid or "")
        except InvalidDataError:
            return
        await self._follow_merged_id(album, stored.id)

    async def _follow_merged_id(self, item: Album | Artist, mbid: str) -> None:
        """
        Give a library item the MusicBrainz id its own MusicBrainz id now leads to.

        MusicBrainz answers the id of an item merged into another with that other item.

        :param item: The library item, stored with the new id.
        :param mbid: The id of the item MusicBrainz answered with.
        """
        if not item.mbid or item.mbid.casefold() == mbid.casefold():
            return
        self.logger.debug(
            '%s "%s" was merged on MusicBrainz, %s now leads to %s',
            item.media_type.value,
            item.name,
            item.mbid,
            mbid,
        )
        await self._store_musicbrainz_id(item, mbid)

    async def _follow_musicbrainz_relink(
        self, musicbrainz: MusicbrainzProvider, artist: Artist, details: MusicBrainzArtist
    ) -> str | None:
        """Move an artist to the MusicBrainz artist its own links now lead to and return its id."""
        explained = await self._linked_items(relation_urls(details.relations), MediaType.ARTIST)
        unexplained = {
            mapping
            for mapping in artist.provider_mappings
            if (mapping.provider_domain, mapping.item_id) not in explained
        }
        # a page the stored artist lists that is in the library backs the stored artist, so one
        # page MusicBrainz files elsewhere does not move an artist that is right
        if not unexplained or any(
            mapping.in_library for mapping in artist.provider_mappings - unexplained
        ):
            return None
        lookup = replace(artist, provider_mappings=unexplained, external_ids=set())
        identified = await self._identify_artist(musicbrainz, lookup, [], [], True)
        if (
            not identified
            or identified.by_name
            or identified.artist.id.casefold() == details.id.casefold()
        ):
            return None
        if self.link_providers_via_musicbrainz:
            # the old artist's pages on other services, which a library update would add back
            for mapping in artist.provider_mappings - unexplained:
                await self.mass.music.artists.remove_provider_mapping(
                    artist.item_id, mapping.provider_instance, mapping.item_id
                )
                artist.provider_mappings.discard(mapping)
        self.logger.info(
            'Artist "%s" moved on MusicBrainz from %s to %s',
            artist.name,
            details.id,
            identified.artist.id,
        )
        await self._store_musicbrainz_id(artist, identified.artist.id, drop_discogs=True)
        return identified.artist.id

    async def _linked_items(
        self, urls: Iterable[str], media_type: MediaType
    ) -> set[tuple[str, str]]:
        """Return the (provider domain, item id) pairs MusicBrainz URLs lead to."""
        # one link at a time, as a service with two links would otherwise be left out
        return {
            (mapping.provider_domain, mapping.item_id)
            for url in urls
            for mapping in await provider_mappings_from_urls(self.mass, [url], media_type, set())
        }

    async def _clean_edition_link(
        self, album: Album, release: MusicBrainzRelease
    ) -> _CleanEditionLink | None:
        """
        Return what an explicit album has from its clean edition, None when nothing is to undo.

        :param album: The library album linked to the release.
        :param release: The release, which MusicBrainz labels clean.
        """
        urls = relation_urls(release.relations)
        linked = await self._linked_items(urls, MediaType.ALBUM)
        own = [mapping for mapping in album.provider_mappings if mapping.in_library]
        if any((mapping.provider_domain, mapping.item_id) in linked for mapping in own):
            return None
        album_ids = {(ExternalID.MB_ALBUM, release.id)}
        if album.mbid:
            # the stored id is an older one when the release was merged on MusicBrainz
            album_ids.add((ExternalID.MB_ALBUM, album.mbid))
        if release.release_group:
            album_ids.add((ExternalID.MB_RELEASEGROUP, release.release_group.id))
        if release.barcode:
            album_ids.add((ExternalID.BARCODE, release.barcode))
        if release.asin:
            album_ids.add((ExternalID.ASIN, release.asin))
        if discogs := discogs_external_id(urls, MediaType.ALBUM):
            album_ids.add(discogs)
        # the stored flags do not tell, as a refresh may have taken them from the clean copy
        own_copies = [await self._fetch_album_copy(mapping) for mapping in own]
        if not any(is_explicit_album(copy.album, copy.tracks) for copy in own_copies):
            return None
        barcode = normalize_external_ids({(ExternalID.BARCODE, release.barcode or "")})
        own_album_ids = _normalized_ids(copy.album for copy in own_copies)
        if own_album_ids & barcode:
            return None
        # a copy the release does not link, found by barcode or a search, can be clean as well
        clean_copies = [
            copy
            for mapping in album.provider_mappings
            if not mapping.in_library
            and (copy := await self._fetch_album_copy(mapping))
            and (
                (mapping.provider_domain, mapping.item_id) in linked
                or _normalized_ids([copy.album]) & barcode
                or copy.marked_clean
            )
        ]
        clean_tracks = [track for copy in clean_copies for track in copy.tracks]
        own_tracks = [track for copy in own_copies for track in copy.tracks]
        track_ids: set[tuple[ExternalID, str]] = set()
        for medium in release.media:
            for track in medium.tracks or ():
                if recording := track.recording:
                    track_ids.add((ExternalID.MB_RECORDING, recording.id))
                    track_ids.update((ExternalID.ISRC, isrc) for isrc in recording.isrcs or ())
        return _CleanEditionLink(
            album_copies=[copy.mapping for copy in clean_copies],
            track_copies={
                (mapping.provider_domain, mapping.item_id)
                for track in clean_tracks
                for mapping in track.provider_mappings
            },
            album_ids=(
                normalize_external_ids(album_ids)
                | _normalized_ids(copy.album for copy in clean_copies)
            )
            - own_album_ids,
            track_ids=(normalize_external_ids(track_ids) | _normalized_ids(clean_tracks))
            - _normalized_ids(own_tracks),
            own_tracks={
                (mapping.provider_domain, mapping.item_id): track
                for track in own_tracks
                for mapping in track.provider_mappings
            },
        )

    async def _fetch_album_copy(self, mapping: ProviderMapping) -> _AlbumCopy:
        """Return a copy of an album as its service has it, with all its tracks."""
        provider = cast(
            "MusicProvider", self.mass.music.resolve_visible_provider(mapping.provider_instance)
        )
        return _AlbumCopy(
            mapping,
            await provider.get_album(mapping.item_id),
            await provider.get_album_tracks(mapping.item_id),
        )

    async def _remove_clean_edition(self, album: Album, link: _CleanEditionLink) -> None:
        """Remove what a library album and its tracks have from the clean edition."""
        tracks = self.mass.music.tracks
        for track in await self.mass.music.albums.get_library_album_tracks(album.item_id):
            clean_copies = {
                mapping
                for mapping in track.provider_mappings
                if not mapping.in_library
                and (mapping.provider_domain, mapping.item_id) in link.track_copies
            }
            # removing a track's only copy would remove the track itself
            if clean_copies != track.provider_mappings:
                own_track = next(
                    (
                        link.own_tracks[key]
                        for x in track.provider_mappings - clean_copies
                        if (key := (x.provider_domain, x.item_id)) in link.own_tracks
                    ),
                    None,
                )
                for mapping in clean_copies:
                    await tracks.remove_provider_mapping(
                        track.item_id, mapping.provider_instance, mapping.item_id, own_track
                    )
                await tracks.remove_external_ids(
                    track.item_id, link.track_ids & normalize_external_ids(track.external_ids)
                )
        for mapping in link.album_copies:
            await self.mass.music.albums.remove_provider_mapping(
                album.item_id, mapping.provider_instance, mapping.item_id
            )
        # the release id goes last, so a refresh after an interrupted removal finishes it
        await self.mass.music.albums.remove_external_ids(album.item_id, link.album_ids)

    async def _drop_online_metadata(self, artist: Artist) -> None:
        """Remove the biography, links and online metadata provider images of an artist."""
        provider_images: dict[str, list[MediaItemImage]] = {}
        for provider in self.providers:
            if not provider.is_local:
                # an image names its provider by domain or by instance, depending on the provider
                provider_images[provider.domain] = []
                provider_images[provider.instance_id] = []
        await self.mass.music.artists.replace_metadata(
            artist.item_id,
            {"links": None, "description": None, "description_language": None},
            provider_images,
        )

    async def _store_musicbrainz_id(
        self, item: Album | Artist, mbid: str, drop_discogs: bool = False
    ) -> None:
        """Store a library item with a MusicBrainz id in place of the one it has."""
        previous = set(item.external_ids)
        item.mbid = mbid
        if drop_discogs:
            item.external_ids -= {x for x in item.external_ids if x[0] == ExternalID.DISCOGS}
        # a library update would add the new id next to the old one, so the ids stored now are
        # written with only the MusicBrainz id swapped, keeping any added meanwhile
        controller = self.mass.music.get_controller(item.media_type)
        stored = (await controller.get_library_item(item.item_id)).external_ids
        await controller.set_external_ids(
            item.item_id,
            (set(stored) - (previous - item.external_ids)) | (item.external_ids - previous),
        )

    async def _in_library(self, item: MediaItemType) -> bool:
        """Return whether the given library item still exists in the library."""
        try:
            await self.mass.music.get_controller(item.media_type).get_library_item(item.item_id)
        except MediaNotFoundError:
            return False
        return True

    async def _get_artist_mbid(
        self, artist: Artist, force_refresh: bool = False
    ) -> tuple[str, bool] | None:
        """Fetch the artist's MusicBrainz id and whether only its name identified it."""
        if artist.mbid:
            return artist.mbid, False
        if compare_strings(artist.name, VARIOUS_ARTISTS_NAME):
            return VARIOUS_ARTISTS_MBID, True

        if not (musicbrainz := self.musicbrainz):
            return None
        # the artist's own streaming service links cost neither a database read nor a
        # provider request, so they are tried on their own first
        if identified := await self._identify_artist(musicbrainz, artist, [], [], force_refresh):
            return identified.artist.id, identified.by_name
        # the library's own albums and tracks carry the MusicBrainz ids, barcodes and ISRCs
        # the lookup keys on, so those come before anything a provider has to be asked for
        ref_albums = _identifying_first(
            await self.mass.music.artists.albums(artist.item_id, artist.provider, limit=None)
        )
        library_tracks = await self.mass.music.artists.tracks(
            artist.item_id, artist.provider, limit=None
        )
        ref_tracks = _identifying_first(library_tracks)
        if identified := await self._identify_artist(
            musicbrainz, artist, ref_albums, ref_tracks, force_refresh
        ):
            return identified.artist.id, identified.by_name
        # last resort for library items without identifiers: the artist's top tracks
        tried = {track.uri for track in ref_tracks}
        # a metadata provider's ranking is matched against the library tracks below, so this
        # listing is narrowed to the music providers and never falls back to a metadata provider
        if ranking := self._ranking_music_providers(artist):
            top_tracks = _identifying_first(
                [
                    track
                    for track in (
                        await self.mass.music.artists.get_library_artist_toptracks(
                            artist.item_id, provider_filter=ranking
                        )
                    ).items
                    if track.uri not in tried
                ]
            )
            if top_tracks and (
                identified := await self._identify_artist(
                    musicbrainz, artist, ref_albums, top_tracks, force_refresh
                )
            ):
                return identified.artist.id, identified.by_name
            tried.update(track.uri for track in top_tracks)
        if titles := await self._top_track_titles(artist):
            popular = _identifying_first(_tracks_named(library_tracks, titles, tried))
            if popular and (
                identified := await self._identify_artist(
                    musicbrainz, artist, ref_albums, popular, force_refresh
                )
            ):
                return identified.artist.id, identified.by_name
            # a title search matches the artist by name only
            async with self.mass.cache.handle_refresh(force_refresh):
                mb_artist = await musicbrainz.get_artist_by_track_titles(artist.name, titles)
            if mb_artist:
                return mb_artist.id, True

        # lookup failed
        ref_albums_str = "/".join(x.name for x in ref_albums) or "none"
        ref_tracks_str = "/".join(x.name for x in ref_tracks) or "none"
        self.logger.debug(
            "Unable to get musicbrainz ID for artist %s (albums: %s, tracks: %s)",
            artist.name,
            ref_albums_str,
            ref_tracks_str,
        )
        return None

    async def _identify_artist(
        self,
        musicbrainz: MusicbrainzProvider,
        artist: Artist,
        ref_albums: Sequence[Album],
        ref_tracks: Sequence[Track],
        force_refresh: bool,
    ) -> IdentifiedArtist | None:
        """Identify an artist on MusicBrainz, asking again when the refresh is forced."""
        async with self.mass.cache.handle_refresh(force_refresh):
            return await musicbrainz.identify_artist(artist, ref_albums, ref_tracks)

    def _ranking_music_providers(self, artist: Artist) -> list[str]:
        """Return the visible instances of the artist's music providers that rank its top tracks."""
        # a refresh started by a user may only ask the sources that user can see
        user = get_current_user()
        visible = visible_music_sources(self.mass, user) if user else None
        ranking: list[str] = []
        for mapping in artist.provider_mappings:
            if visible is not None and mapping.provider_instance not in visible:
                continue
            provider = self.mass.get_provider(
                mapping.provider_instance, provider_type=MusicProvider
            )
            if (
                provider
                and ProviderFeature.ARTIST_TOPTRACKS in provider.supported_features
                and mapping.provider_instance not in ranking
            ):
                ranking.append(mapping.provider_instance)
        return ranking

    async def _top_track_titles(self, artist: Artist) -> list[str]:
        """Return the artist's top track titles from the first metadata or plugin provider with any."""
        for provider in self.mass.get_providers_supporting_feature(
            ProviderFeature.ARTIST_TOPTRACKS, priority=(ProviderType.METADATA, ProviderType.PLUGIN)
        ):
            try:
                titles = await cast("MusicDiscoveryMixin", provider).get_artist_toptrack_titles(
                    artist, MAX_TOP_TRACK_TITLES
                )
            except MusicAssistantError as err:
                self.logger.debug(
                    "Unable to get top track titles for artist %s from %s: %s",
                    artist.name,
                    provider.name,
                    err,
                )
                continue
            if titles:
                return titles
        return []

    async def _take_recording_from_album_releases(
        self, musicbrainz: MusicbrainzProvider, track: Track, force_refresh: bool
    ) -> bool:
        """Return whether the release of an identified album gave the track its recording."""
        albums = await self.mass.music.tracks.get_library_track_albums(
            track.item_id, in_library_only=False
        )
        for album in sorted(albums, key=lambda x: int(x.item_id)):
            if not album.mbid:
                continue
            # the track comes last, so another track of its recording is merged into it
            db_tracks = sorted(
                await self.mass.music.albums.get_library_album_tracks(album.item_id),
                key=lambda x: x.item_id == track.item_id,
            )
            linked = db_tracks[-1]
            # a track of the album looked up before this one has lined them all up already
            if not linked.mbid:
                unnamed = [x for x in db_tracks if not x.mbid]
                # a forced refresh asks MusicBrainz again, rather than reading a cached result
                async with self.mass.cache.handle_refresh(force_refresh):
                    release = await musicbrainz.resolve_release(album)
                if release is not None:
                    await self.mass.music.albums.link_album_tracks(
                        album, db_tracks, release, link_providers=False
                    )
                if self.link_providers_via_musicbrainz and any(x.mbid for x in unnamed):
                    # the album's providers are only asked for their tracklist once the release
                    # names a track; read again, as lining up may have merged tracks
                    db_tracks = await self.mass.music.albums.get_library_album_tracks(album.item_id)
                    await self.mass.music.albums.link_album_tracks(album, db_tracks, None)
                    linked = next(x for x in db_tracks if x.item_id == track.item_id)
            if linked.mbid:
                # the caller stores its own copy of the track afterwards
                track.external_ids.update(linked.external_ids)
                track.provider_mappings.update(linked.provider_mappings)
                track.date_added = linked.date_added
                return True
        return False


def _normalized_ids(items: Iterable[Album | Track]) -> set[tuple[ExternalID, str]]:
    """Return the external ids of the given items, in the form the library stores them."""
    return {x for item in items for x in normalize_external_ids(item.external_ids)}


def _fill_album_from_release(
    album: Album, release: MusicBrainzRelease, urls: Iterable[str]
) -> None:
    """
    Fill an album's identifiers, year and type in from its MusicBrainz release.

    Values the album already carries are kept.

    :param album: The library album to fill in.
    :param release: The MusicBrainz release the album is.
    :param urls: The release's URLs on MusicBrainz (its URL relations).
    """
    if not album.mbid:
        album.mbid = release.id
    release_group = release.release_group
    if release_group and not album.get_external_id(ExternalID.MB_RELEASEGROUP):
        album.add_external_id(ExternalID.MB_RELEASEGROUP, release_group.id)
    if (
        release.barcode
        and is_valid_barcode(release.barcode)
        and not album.get_external_id(ExternalID.BARCODE)
    ):
        album.add_external_id(ExternalID.BARCODE, release.barcode)
    if release.asin and not album.get_external_id(ExternalID.ASIN):
        album.add_external_id(ExternalID.ASIN, release.asin)
    if not album.get_external_id(ExternalID.DISCOGS) and (
        discogs := discogs_external_id(urls, MediaType.ALBUM)
    ):
        album.add_external_id(*discogs)
    if album.year is None:
        # the release group dates the album, a reissue's own date only stands in for it
        date = (release_group.first_release_date if release_group else None) or release.date or ""
        if date[:4].isdigit():
            album.year = int(date[:4])
    if album.album_type == AlbumType.UNKNOWN and release_group:
        album.album_type = MusicbrainzProvider.album_type_from_release_group(release_group)


def _identifying_first[ItemT: Album | Track](items: Sequence[ItemT]) -> list[ItemT]:
    """
    Return the few reference items that identify an artist best on MusicBrainz.

    :param items: Albums or tracks of the artist.
    """

    # a MusicBrainz id resolves in one request, a barcode or ISRC in two; anything else
    # needs a name search
    def _rank(item: ItemT) -> int:
        id_types = {id_type for id_type, _ in item.external_ids}
        if id_types & _MUSICBRAINZ_ID_TYPES:
            return 0
        if id_types & {ExternalID.BARCODE, ExternalID.ISRC}:
            return 1
        return 2

    return sorted(items, key=_rank)[:MAX_MUSICBRAINZ_REF_ITEMS]


def _tracks_named(
    tracks: Sequence[Track], titles: Sequence[str], skip_uris: set[str | None]
) -> list[Track]:
    """
    Return the tracks whose name matches one of the titles, in the order of the titles.

    :param tracks: Tracks of the artist.
    :param titles: Track titles to look for.
    :param skip_uris: Uris of tracks to leave out.
    """
    named: list[Track] = []
    seen = set(skip_uris)
    for title in titles:
        for track in tracks:
            if track.uri in seen:
                continue
            if compare_strings(track.name, title, True) or compare_strings(
                track.name, title, False
            ):
                named.append(track)
                seen.add(track.uri)
    return named


def _music_source_rank(provider: MusicProvider) -> int:
    """Return the source rank of a music provider."""
    return _MUSIC_SERVICE if provider.is_streaming_provider else _LOCAL_MUSIC


def _metadata_source_rank(provider: MetadataProvider) -> int:
    """Return the source rank of a metadata provider."""
    return _LOCAL_METADATA if provider.is_local else _ONLINE_METADATA


def _without_description(metadata: MediaItemMetadata) -> MediaItemMetadata:
    """Return a copy of metadata without its description, which a refresh selects apart."""
    return replace(metadata, description=None, description_language=None)


def _drop_provider_images(metadata: MediaItemMetadata, provider_instance_id: str) -> None:
    """Remove the images of a provider from metadata (in-place)."""
    if metadata.images:
        metadata.images = (
            UniqueList(img for img in metadata.images if img.provider != provider_instance_id)
            or None
        )


def _refresh_timestamp(retry_soon: bool, not_before: int = 0) -> int:
    """
    Return the last_refresh stamp of a refresh that finishes now.

    :param retry_soon: Whether a metadata provider failed temporarily, which makes the
        item due again after REFRESH_RETRY_INTERVAL rather than REFRESH_INTERVAL.
    :param not_before: The earliest stamp to return, so a refresh after a language change
        counts as done for that change even when it is due again soon.
    """
    now = int(time())
    return max(now - REFRESH_INTERVAL + REFRESH_RETRY_INTERVAL if retry_soon else now, not_before)
