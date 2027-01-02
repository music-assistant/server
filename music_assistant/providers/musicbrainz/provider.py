"""MusicBrainz metadata provider implementation."""

from __future__ import annotations

import asyncio
import math
import re
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from itertools import zip_longest
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

from mashumaro.exceptions import InvalidFieldValue, MissingField
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    AlbumType,
    ArtistEntityType,
    ConfigEntryType,
    ExternalID,
    LinkType,
    MediaType,
)
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemLink,
    MediaItemMetadata,
    Track,
    UniqueList,
)
from music_assistant_models.media_items.metadata import LifeSpan

from music_assistant.constants import VARIOUS_ARTISTS_MBID, VARIOUS_ARTISTS_NAME
from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.provider_proxy.aggregate import AggregateEvidence
from music_assistant.helpers.compare import (
    compare_album_name,
    compare_strings,
    compare_track_title,
)
from music_assistant.helpers.external_ids import (
    external_id_lookup_values,
    is_valid_barcode,
    is_valid_isrc,
    normalize_external_id,
)
from music_assistant.helpers.uri import canonical_mapping_url, share_url_provider
from music_assistant.helpers.util import parse_title_and_version
from music_assistant.models.metadata_provider import MetadataProvider

from .api_client import AggregateMissError, MusicBrainzAPIClient, url_relation_ids
from .constants import (
    DISCOGRAPHY_MAX_PAGES,
    DISCOGRAPHY_PRIMARY_TYPES,
    DISCOGRAPHY_RELEASE_GROUP_STATUS,
    DISCOGRAPHY_RELEASE_MAX_PAGES,
    LUCENE_SPECIAL,
    MAX_BARCODE_DETAIL_FETCHES,
    MAX_NAME_SEARCH_DETAIL_FETCHES,
    MAX_REF_ITEMS,
    MAX_REVERSE_URL_LOOKUPS,
    MAX_TRACK_LIST_DETAIL_FETCHES,
    MIN_FIRST_RELEASE_CORRECTION_YEARS,
    MUSICBRAINZ_WEB_URL,
    PRIMARY_TYPE_MAPPING,
    RECORDING_LENGTH_TOLERANCE_MS,
    RELEASE_BROWSE_MAX_PAGES,
    RELEASE_GROUP_BROWSE_LIMIT,
    REVERSE_URL_DOMAINS,
    REVERSE_URL_HOSTS,
    SECONDARY_TYPE_MAPPING,
    SOCIAL_HOST_MAPPING,
    SUPPORTED_FEATURES,
    URL_RELATION_ENTITY,
    URL_RELATION_TYPE_MAPPING,
)
from .models import (
    MusicBrainzArtist,
    MusicBrainzArtistCredit,
    MusicBrainzBarcodeRelease,
    MusicBrainzRecording,
    MusicBrainzRelation,
    MusicBrainzRelease,
    MusicBrainzReleaseGroup,
    MusicBrainzReleaseLinks,
    MusicBrainzTag,
    MusicBrainzTrack,
    release_year,
)
from .recommendations import MusicBrainzRecommendationManager

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Sequence

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import (
        BrowseFolder,
        ItemMapping,
        MediaItemType,
        RecommendationFolder,
    )
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

# Config keys
CONF_RECOMMENDATION_DAYS = "recommendation_days"


class IdentifiedArtist(NamedTuple):
    """An artist identified on MusicBrainz and whether only its name identified it."""

    artist: MusicBrainzArtist
    by_name: bool


class TrackToMatch(NamedTuple):
    """A track to find on a MusicBrainz release, with what is known of it."""

    title: str
    duration: float | None = None  # in seconds
    disc_number: int | None = None
    track_number: int | None = None


class ReleaseTrack(NamedTuple):
    """A track of a MusicBrainz release and the position of the medium it is on."""

    track: MusicBrainzTrack
    medium_position: int


class ReleaseMatch(NamedTuple):
    """The MusicBrainz release a set of tracks makes up and the release track each one is."""

    release: MusicBrainzRelease
    tracks: tuple[ReleaseTrack, ...]  # in the order of the given tracks
    # whether no other edition of the release group may fit the tracks as well
    edition_certain: bool


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return MusicbrainzProvider(mass, manifest, config, SUPPORTED_FEATURES)


class MusicbrainzProvider(MetadataProvider):
    """The Musicbrainz Metadata provider."""

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        return (
            ConfigEntry(
                key=CONF_RECOMMENDATION_DAYS,
                type=ConfigEntryType.INTEGER,
                default_value=3,
                range=(1, 15),
                advanced=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self.cache = self.mass.cache
        self._api_client = MusicBrainzAPIClient(self.mass)
        self._recommendations = MusicBrainzRecommendationManager(self)

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        await super().loaded_in_mass()
        # Warm the recommendation cache in the background so the discover page is never
        # blocked by the (rate-limited) initial MusicBrainz library scan.
        self._recommendations.schedule_refresh()

    async def unload(self, is_removed: bool = False) -> None:
        """Handle unload/close of the provider."""
        self._recommendations.cancel()

    @property
    def rate_limited(self) -> bool:
        """Whether MusicBrainz is currently holding requests back with a rate limit."""
        return self._api_client.throttler.cooldown_remaining > 0

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Return MusicBrainz recommendation folders (artist birthdays/memorials and group founded/disbanded)."""
        return await self._recommendations.get_recommendations()

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """Get items for a MusicBrainz recommendation folder."""
        return await self._recommendations.get_recommendation_items(item_id)

    async def resolve_artist(
        self, artist: Artist, ref_albums: Sequence[Album], ref_tracks: Sequence[Track]
    ) -> MusicBrainzArtist | None:
        """
        Identify an artist on MusicBrainz, see :meth:`identify_artist`.

        :param artist: The artist to identify.
        :param ref_albums: Albums of the artist to identify it through.
        :param ref_tracks: Tracks of the artist to identify it through.
        :return: The artist with aliases, tags, genres and URL relations, or None if not found.
        """
        identified = await self.identify_artist(artist, ref_albums, ref_tracks)
        return identified.artist if identified else None

    async def identify_artist(
        self, artist: Artist, ref_albums: Sequence[Album], ref_tracks: Sequence[Track]
    ) -> IdentifiedArtist | None:
        """
        Identify an artist on MusicBrainz.

        The artist's own MusicBrainz id wins outright. Otherwise its streaming service
        links, the reference items' MusicBrainz ids, barcodes and ISRCs and finally a name
        search are tried, in that order, each bounded to a few requests.

        :param artist: The artist to identify.
        :param ref_albums: Albums of the artist to identify it through.
        :param ref_tracks: Tracks of the artist to identify it through.
        :return: The artist with aliases, tags, genres and URL relations, and whether only
            its name identified it, or None if not found.
        """
        async with self.aggregate_answer(MediaType.ARTIST, self.aggregate_evidence(artist)):
            if not (found := await self._find_artist_mbid(artist, ref_albums, ref_tracks)):
                return None
            mbid, by_name, url = found
            with suppress(InvalidDataError):
                details = await self.get_artist_details(mbid)
                if url and not _artist_names_match(details, artist.name):
                    # the id is still used, as a name differs for many legitimate reasons, but
                    # a streaming link MusicBrainz relates to the wrong artist looks just like this
                    self.logger.info(
                        "MusicBrainz relates %s to the artist '%s' (%s/artist/%s), whose name "
                        "differs from '%s'. The link may be wrong. If so, correct it on "
                        "MusicBrainz, then refresh the artist.",
                        url,
                        details.name,
                        MUSICBRAINZ_WEB_URL,
                        details.id,
                        artist.name,
                    )
                return IdentifiedArtist(details, by_name)
        return None

    async def resolve_release(
        self,
        album: Album,
        library_track_count: int | None = None,
        *,
        explicit: bool = False,
        aggregate_only: bool = False,
    ) -> MusicBrainzRelease | None:
        """
        Identify the exact MusicBrainz release (edition) of an album.

        The album's MusicBrainz release id wins outright. Otherwise its streaming service
        links, its barcodes and finally its release group are tried, in that order; a
        release group only identifies the album when it holds a single official digital
        edition (of the given track count). An album without a release group that none of
        these identify is searched by title and primary artist, and only taken when its
        track count matches too.

        :param album: The album to identify.
        :param library_track_count: Number of tracks the album has in the library, to tell
            the editions of a release group apart. Without it an album is never searched
            by name.
        :param explicit: Whether the album's tracks tell it is explicit. An album that is, by
            its tracks or its own flag, is never taken for an edition MusicBrainz labels clean
            on the strength of its release group or name.
        :param aggregate_only: Only read the provider proxy's aggregate and MA's own cache,
            never MusicBrainz itself; a lookup that needs more, or the provider proxy being
            switched off, yields None.
        :return: The release with tracklist, labels and URL relations, or None if no single
            release could be identified.
        """
        if aggregate_only and not self.mass.provider_proxy.active:
            return None
        try:
            async with self.aggregate_answer(
                MediaType.ALBUM, self.aggregate_evidence(album), aggregate_only=aggregate_only
            ):
                return await self._identify_release(
                    album, library_track_count, explicit or bool(album.metadata.explicit)
                )
        except AggregateMissError:
            return None

    async def resolve_release_by_tracks(
        self, album_name: str, artist_name: str | None, tracks: Sequence[TrackToMatch]
    ) -> ReleaseMatch | None:
        """
        Identify the MusicBrainz release that is exactly the given tracks.

        The album is searched by name, artist and track count. A release is only taken when
        its whole track list pairs with the tracks: titles, and the disc numbers, track
        numbers and lengths the tracks carry. When fitting releases belong to several
        release groups, or more release groups go by the name than can be checked, none is
        taken. Costs one search and a few release lookups at most.

        None means MusicBrainz has no match. When MusicBrainz cannot be asked (offline, rate
        limited, retries exhausted) the error of the request is raised instead.

        :param album_name: Name of the album the tracks are presumed to be.
        :param artist_name: Name of the album's primary artist, if known.
        :param tracks: Every track of the album.
        :return: The release, the release track each given track is and whether the edition
            is certain, or None if no single release group is these tracks.
        """
        if not album_name or not tracks:
            return None
        search_album = re.sub(LUCENE_SPECIAL, r"\\\1", album_name)
        query = f'release:"{search_album}" AND tracks:{len(tracks)}'
        if artist_name:
            search_artist = re.sub(LUCENE_SPECIAL, r"\\\1", artist_name)
            query += f' AND artist:"{search_artist}"'
        hits = await self._release_search_hits(query, album_name, artist_name, len(tracks))
        editions_by_group: dict[str, list[MusicBrainzBarcodeRelease]] = {}
        for hit in sorted(hits, key=_edition_rank):
            editions_by_group.setdefault(hit.release_group.id, []).append(hit)
        # an album by the name that is never checked may be the one the tracks are
        if not editions_by_group or len(editions_by_group) > MAX_TRACK_LIST_DETAIL_FETCHES:
            return None
        # the likeliest edition of every release group first, then their further editions
        to_check = [
            edition
            for editions in zip_longest(*editions_by_group.values())
            for edition in editions
            if edition is not None
        ][:MAX_TRACK_LIST_DETAIL_FETCHES]
        checked_ids = {edition.id for edition in to_check}
        # the edition of an album is only certain when each of its editions is compared
        fully_checked = {
            group_id
            for group_id, editions in editions_by_group.items()
            if all(edition.id in checked_ids for edition in editions)
        }
        matched_group: str | None = None
        fitting: list[tuple[MusicBrainzRelease, list[ReleaseTrack]]] = []
        for edition in to_check:
            group_id = edition.release_group.id
            if group_id == matched_group and group_id not in fully_checked:
                # the album is found and its edition stays uncertain: nothing left to learn
                continue
            try:
                release = await self.get_release_details(edition.id)
            except InvalidDataError:
                # an edition that cannot be read may be the tracks as well
                return None
            if (paired := await asyncio.to_thread(pair_release_tracks, release, tracks)) is None:
                continue
            if matched_group not in (None, group_id):
                # releases of two albums by the name fit, so the tracks identify neither
                return None
            matched_group = group_id
            fitting.append((release, paired))
        if not fitting:
            return None
        release, paired = fitting[0]
        return ReleaseMatch(
            release, tuple(paired), len(fitting) == 1 and matched_group in fully_checked
        )

    async def resolve_recording(
        self, track: Track, *, aggregate_only: bool = False
    ) -> MusicBrainzRecording | None:
        """
        Identify the MusicBrainz recording of a track.

        The track's own MusicBrainz recording id wins outright. Otherwise its streaming
        service links, its ISRCs and finally a name search are tried, in that order.

        :param track: The track to identify.
        :param aggregate_only: Only read the provider proxy's aggregate and MA's own cache,
            never MusicBrainz itself; a lookup that needs more, or the provider proxy being
            switched off, yields None.
        :return: The recording with ISRCs, artist credits, genres and URL relations, or
            None if not found.
        """
        if aggregate_only and not self.mass.provider_proxy.active:
            return None
        try:
            async with self.aggregate_answer(
                MediaType.TRACK, self.aggregate_evidence(track), aggregate_only=aggregate_only
            ):
                return await self._identify_recording(track)
        except AggregateMissError:
            return None

    def aggregate_evidence(self, item: Artist | Album | Track) -> AggregateEvidence:
        """
        Return the identifiers MA's own lookup of an item uses, in its order.

        :param item: The artist, album or track to look up.
        """
        if isinstance(item, Artist):
            if mbid := item.mbid or (
                VARIOUS_ARTISTS_MBID if compare_strings(item.name, VARIOUS_ARTISTS_NAME) else None
            ):
                return AggregateEvidence(mbid=mbid)
            return AggregateEvidence(urls=tuple(self._reverse_lookup_urls(item)))
        if isinstance(item, Album):
            barcodes = _external_ids(item, ExternalID.BARCODE, is_valid_barcode)[:MAX_REF_ITEMS]
            return AggregateEvidence(
                mbid=item.get_external_id(ExternalID.MB_ALBUM),
                release_group=item.get_external_id(ExternalID.MB_RELEASEGROUP),
                urls=tuple(self._reverse_lookup_urls(item)),
                barcodes=tuple(_barcode_as_searched(barcode) for barcode in barcodes),
            )
        isrcs = _external_ids(item, ExternalID.ISRC, is_valid_isrc)[:MAX_REF_ITEMS]
        return AggregateEvidence(
            mbid=item.mbid,
            urls=tuple(self._reverse_lookup_urls(item)),
            isrcs=tuple(normalize_external_id(ExternalID.ISRC, isrc) for isrc in isrcs),
        )

    @asynccontextmanager
    async def aggregate_answer(
        self,
        kind: MediaType,
        evidence: AggregateEvidence,
        *,
        aggregate_only: bool = False,
        group_listing: bool = True,
    ) -> AsyncGenerator[None]:
        """
        Answer the MusicBrainz requests within the block from the provider proxy's aggregate.

        The aggregate is asked for once, on the first lookup of the item's evidence or of its
        own MusicBrainz id that MA's own cache does not answer, and is shared by a block within
        it for the same item. While the provider proxy is switched off, requests go to
        MusicBrainz as usual.

        :param kind: ARTIST, ALBUM or TRACK.
        :param evidence: The item's identifiers, see :meth:`aggregate_evidence`.
        :param aggregate_only: Raise AggregateMissError for a request neither the aggregate
            nor MA's own cache answers, instead of asking MusicBrainz.
        :param group_listing: Whether an album's aggregate includes the first page of its release
            group's releases.
        """
        if not self.mass.provider_proxy.active:
            if aggregate_only:
                async with self._api_client.aggregate_only():
                    yield
            else:
                yield
            return
        async with self._api_client.aggregate_scope(
            kind,
            evidence,
            self._linked_service_domains(),
            aggregate_only,
            group_listing=group_listing,
        ):
            yield

    async def digital_edition(
        self, release: MusicBrainzRelease, library_track_count: int, *, explicit: bool = False
    ) -> MusicBrainzBarcodeRelease | None:
        """
        Return the single official digital edition of a release's group with a track count.

        MusicBrainz itself is never asked: the group's releases are read from the provider
        proxy's aggregate or MA's own cache only, so this yields None while the provider proxy
        is switched off.

        :param release: The release, with its release group.
        :param library_track_count: Number of tracks the album has in the library.
        :param explicit: Whether the album is explicit, which rules out the clean editions.
        :return: The edition with its URL relations, or None when the group has no single
            such edition or its releases are not at hand.
        """
        if not self.mass.provider_proxy.active or not release.release_group:
            return None
        try:
            async with self._api_client.aggregate_only():
                releases = await self.browse_releases_by_release_group(release.release_group.id)
        except AggregateMissError:
            return None
        editions = _official_digital_editions(releases, library_track_count, explicit)
        return editions[0] if len(editions) == 1 else None

    @staticmethod
    def album_type_from_release_group(release_group: MusicBrainzReleaseGroup) -> AlbumType:
        """
        Return the album type a MusicBrainz release group describes.

        :param release_group: The release group, with its primary and secondary types.
        """
        secondary_types = release_group.secondary_types or []
        for mb_type, album_type in SECONDARY_TYPE_MAPPING.items():
            if mb_type in secondary_types:
                return album_type
        return PRIMARY_TYPE_MAPPING.get(release_group.primary_type or "", AlbumType.UNKNOWN)

    async def search(
        self, artistname: str, albumname: str, trackname: str, trackversion: str | None = None
    ) -> tuple[MusicBrainzArtist, MusicBrainzReleaseGroup, MusicBrainzRecording] | None:
        """
        Search MusicBrainz details by providing the artist, album and track name.

        NOTE: The MusicBrainz objects returned are simplified objects without the optional data.
        """
        trackname, trackversion = parse_title_and_version(trackname, trackversion)
        searchartist = re.sub(LUCENE_SPECIAL, r"\\\1", artistname)
        searchalbum = re.sub(LUCENE_SPECIAL, r"\\\1", albumname)
        searchtracks: list[str] = []
        if trackversion:
            searchtracks.append(f"{trackname} ({trackversion})")
        searchtracks.append(trackname)
        # the version is sometimes appended to the title and sometimes stored
        # in disambiguation, so we try both
        results_by_title: dict[str, Any] = {}
        for strict in (True, False):
            for searchtrack in searchtracks:
                # the loose pass compares what the strict pass fetched
                if searchtrack not in results_by_title:
                    searchstr = re.sub(LUCENE_SPECIAL, r"\\\1", searchtrack)
                    query = f'"{searchstr}" AND artist:"{searchartist}" AND release:"{searchalbum}"'
                    results_by_title[searchtrack] = await self._api_client.get_data(
                        "recording", query=query
                    )
                result = results_by_title[searchtrack]
                if not result or "recordings" not in result:
                    continue
                for item in result["recordings"]:
                    # compare track title
                    if not compare_strings(item["title"], searchtrack, strict):
                        continue
                    # compare track version if needed
                    if (
                        trackversion
                        and trackversion not in searchtrack
                        and not compare_strings(item.get("disambiguation"), trackversion, strict)
                    ):
                        continue
                    # match (primary) track artist
                    artist_match: MusicBrainzArtist | None = None
                    for artist in item["artist-credit"]:
                        if compare_strings(artist["artist"]["name"], artistname, strict):
                            artist_match = MusicBrainzArtist.from_raw(artist["artist"])
                        else:
                            for alias in artist["artist"].get("aliases", []):
                                if compare_strings(alias["name"], artistname, strict):
                                    artist_match = MusicBrainzArtist.from_raw(artist["artist"])
                    if not artist_match:
                        continue
                    # match album/release
                    album_match: MusicBrainzReleaseGroup | None = None
                    for release in item["releases"]:
                        if compare_strings(release["title"], albumname, strict) or compare_strings(
                            release["release-group"]["title"], albumname, strict
                        ):
                            album_match = MusicBrainzReleaseGroup.from_raw(release["release-group"])
                            break
                    else:
                        continue
                    # if we reach this point, we got a match on recording,
                    # artist and release group
                    recording = MusicBrainzRecording.from_raw(item)
                    return (artist_match, album_match, recording)

        return None

    async def get_artist_details(self, artist_id: str) -> MusicBrainzArtist:
        """Get (full) Artist details by providing a MusicBrainz artist id."""
        endpoint = f"artist/{artist_id}?inc=aliases+tags+genres+url-rels"
        if result := await self._api_client.get_data(endpoint):
            if "id" not in result:
                result["id"] = artist_id
            try:
                return MusicBrainzArtist.from_raw(result)
            except MissingField as err:
                raise InvalidDataError from err
        msg = "Invalid MusicBrainz Artist ID provided"
        raise InvalidDataError(msg)

    async def resolve_artists_from_mbids(
        self, mbids: tuple[str, ...]
    ) -> list[tuple[str, str, str] | None]:
        """
        Look up canonical artist names for a sequence of MusicBrainz artist IDs.

        Transient failures (MusicBrainz unreachable, retries exhausted) are left
        to propagate so the caller can retry later rather than persist degraded
        data; only a genuinely unresolvable MBID yields ``None``.

        :param mbids: MusicBrainz artist IDs to look up.
        :return: One entry per input MBID, in the same order, as a
            ``(name, mbid, sort_name)`` tuple. ``None`` at a position means
            that MBID could not be resolved.
        """
        results: list[tuple[str, str, str] | None] = []
        for mbid in mbids:
            try:
                artist = await self.get_artist_details(mbid)
                results.append((artist.name, mbid, artist.sort_name))
            except InvalidDataError as err:
                self.logger.warning("Failed to lookup MusicBrainz artist %s: %s", mbid, err)
                results.append(None)
        return results

    async def get_artist_metadata(self, artist: Artist) -> MediaItemMetadata | None:
        """Surface MusicBrainz artist type, life span, and URL relations."""
        if not artist.mbid:
            return None
        try:
            details = await self.get_artist_details(artist.mbid)
        except InvalidDataError:
            return None
        artist_entity_type, life_span = artist_type_and_life_span(details)
        links = self._links_from_relations(details.relations)
        genres = _genre_names(details.genres)
        if not artist_entity_type and not life_span and not links and not genres:
            return None
        return MediaItemMetadata(
            links=links,
            genres=genres,
            artist_entity_type=artist_entity_type,
            life_span=life_span,
        )

    async def get_album_metadata(self, album: Album) -> MediaItemMetadata | None:
        """Surface MusicBrainz genres, label, release date and links of an album's release."""
        if not album.mbid:
            return None
        try:
            release = await self.get_release_details(album.mbid)
        except InvalidDataError:
            return None
        genres = _genre_names(
            release.release_group.genres if release.release_group else None, release.genres
        )
        label = next((info.label.name for info in release.label_info or () if info.label), None)
        release_date = _release_datetime(release.date)
        links = self._links_from_relations(release.relations)
        if not genres and not label and not release_date and not links:
            return None
        return MediaItemMetadata(
            genres=genres, label=label, release_date=release_date, links=links or None
        )

    async def get_track_metadata(self, track: Track) -> MediaItemMetadata | None:
        """Surface MusicBrainz genres and first release date of a track's recording."""
        if not track.mbid:
            return None
        try:
            recording = await self.get_recording_details(track.mbid)
        except InvalidDataError:
            return None
        genres = _genre_names(recording.genres)
        release_date = _release_datetime(recording.first_release_date)
        if not genres and not release_date:
            return None
        return MediaItemMetadata(genres=genres, release_date=release_date)

    async def get_recording_details(self, recording_id: str) -> MusicBrainzRecording:
        """Get Recording details by providing a MusicBrainz Recording Id."""
        if result := await self._api_client.get_data(
            f"recording/{recording_id}?inc=artists+releases+isrcs+url-rels+genres"
        ):
            if "id" not in result:
                result["id"] = recording_id
            try:
                return MusicBrainzRecording.from_raw(result)
            except MissingField as err:
                raise InvalidDataError from err
        msg = "Invalid MusicBrainz recording ID provided"
        raise InvalidDataError(msg)

    async def get_recordings_by_isrc(self, isrc: str) -> list[MusicBrainzRecording]:
        """
        Get the recordings MusicBrainz has on file for an ISRC.

        :param isrc: ISRC of the recording, with or without separators.
        :return: Recordings tagged with this ISRC, or empty list if not found.
        """
        if not is_valid_isrc(isrc):
            return []
        safe_isrc = normalize_external_id(ExternalID.ISRC, isrc)
        result = await self._api_client.get_data(
            f"isrc/{safe_isrc}?inc=isrcs+artist-credits+url-rels"
        )
        if not result or not (recordings := result.get("recordings")):
            return []
        parsed: list[MusicBrainzRecording] = []
        for recording in recordings:
            # a single malformed entry should not sink the recordings we did parse
            with suppress(MissingField):
                parsed.append(MusicBrainzRecording.from_raw(recording))
        return parsed

    async def get_release_year_by_isrc(self, isrc: str) -> int | None:
        """
        Get the year a recording was first released, by ISRC.

        :param isrc: ISRC of the recording, with or without separators.
        :return: The earliest known release year, or None if MusicBrainz does not know it.
        """
        if not is_valid_isrc(isrc):
            return None
        # the isrc resource omits the first release date, a recording search carries it
        safe_isrc = normalize_external_id(ExternalID.ISRC, isrc)
        result = await self._api_client.get_data(
            "recording", query=f"isrc:{safe_isrc}", limit="100"
        )
        recordings = (result or {}).get("recordings") or []
        # a truncated result may miss the oldest recording, so it cannot date the song
        if result and result.get("count", len(recordings)) > len(recordings):
            return None
        # one ISRC can cover several recordings, the oldest one dates the song
        years = [
            year
            for recording in recordings
            if (year := release_year(recording.get("first-release-date"))) is not None
        ]
        return min(years, default=None)

    async def get_release_details(self, album_id: str) -> MusicBrainzRelease:
        """Get Release/Album details by providing a MusicBrainz Album id."""
        endpoint = (
            f"release/{album_id}?inc=artist-credits+aliases+labels+release-groups"
            "+recordings+isrcs+url-rels+genres"
        )
        if result := await self._api_client.get_data(endpoint):
            if "id" not in result:
                result["id"] = album_id
            try:
                return MusicBrainzRelease.from_raw(result)
            except (MissingField, InvalidFieldValue) as err:
                raise InvalidDataError from err
        msg = "Invalid MusicBrainz Album ID provided"
        raise InvalidDataError(msg)

    async def get_releases_by_barcode(self, barcode: str) -> list[MusicBrainzBarcodeRelease]:
        """
        Get the releases MusicBrainz has on file for a barcode/UPC.

        The result is complete: a truncated page or a release entry that cannot be parsed
        raises :class:`InvalidDataError` so the caller abstains instead of mistaking a
        partial release/group set for the whole set.

        :param barcode: Album barcode (UPC/EAN/GTIN), with or without separators.
        :return: Releases carrying this barcode, or an empty list if none are found.
        """
        if not is_valid_barcode(barcode):
            return []
        # a UPC-12 and its zero-padded EAN-13/GTIN forms are the same physical barcode,
        # so query every compatible form to also resolve a provider's shorter/longer notation
        barcodes = [
            value
            for value in external_id_lookup_values(ExternalID.BARCODE, barcode)
            if value.isdigit()
        ]
        query = " OR ".join(f"barcode:{value}" for value in barcodes)
        # a barcode identifies a single physical product, so one generously-sized page
        # returns every release carrying it
        result = await self._api_client.get_data("release", query=query, limit="100")
        if not result or not (releases := result.get("releases")):
            return []
        if result.get("count", len(releases)) > len(releases):
            msg = "MusicBrainz barcode result is truncated"
            raise InvalidDataError(msg)
        parsed: list[MusicBrainzBarcodeRelease] = []
        for release in releases:
            try:
                parsed.append(MusicBrainzBarcodeRelease.from_raw(release))
            except (MissingField, InvalidFieldValue) as err:
                # dropping a malformed row would make the release/group set look complete
                # when it is not, so the whole lookup is treated as unusable
                msg = "MusicBrainz barcode result has an unparsable release"
                raise InvalidDataError(msg) from err
        return parsed

    async def browse_releases_by_release_group(
        self, release_group_id: str, complete: bool = True
    ) -> list[MusicBrainzBarcodeRelease]:
        """
        Get the releases (editions) of a MusicBrainz release group.

        :param release_group_id: MusicBrainz release group id.
        :param complete: Whether only the whole set of releases is of use: a group with more
            releases than fit on one page then yields none at all. Otherwise the first few
            pages of a heavily reissued group are returned.
        :return: The group's releases with their status, media and URL relations, or an
            empty list when the group is unknown.
        """
        listing: list[dict[str, Any]] = []
        release_count = 0
        for page in range(1 if complete else RELEASE_BROWSE_MAX_PAGES):
            params = {
                "release-group": release_group_id,
                "inc": "url-rels+media+release-groups",
                "limit": str(RELEASE_GROUP_BROWSE_LIMIT),
            }
            # the first page is requested as a complete browse requests it, so both share
            # one cache entry
            if page:
                params["offset"] = str(page * RELEASE_GROUP_BROWSE_LIMIT)
            result = await self._api_client.get_data("release", **params)
            if not result or not (releases := result.get("releases")):
                break
            listing.extend(releases)
            release_count = result.get("release-count", len(listing))
            if len(listing) >= release_count:
                break
        # a partial listing cannot tell a group's editions apart, so it is no answer at all
        if complete and release_count > len(listing):
            return []
        editions: list[MusicBrainzBarcodeRelease] = []
        for entry in listing:
            try:
                editions.append(MusicBrainzBarcodeRelease.from_raw(entry))
            except (MissingField, InvalidFieldValue) as err:
                # a complete listing with a hole in it is a partial one
                if complete:
                    return []
                self.logger.debug("Skipping malformed release %s: %s", entry.get("id"), err)
        return editions

    async def browse_release_groups_by_artist(
        self, artist_mbid: str
    ) -> list[MusicBrainzReleaseGroup]:
        """
        Get the discography of a MusicBrainz artist: the albums, EPs and singles credited to it.

        Release groups that only hold bootleg or promotional releases are left out, and so are
        the ones typed as anything but a compilation, soundtrack or live release (a remix,
        demo or mixtape, for instance).

        :param artist_mbid: MusicBrainz artist id.
        :return: The artist's release groups, the most recently released first and undated
            ones last. A catalog-sized discography is cut off after a thousand groups.
        """
        release_groups: list[MusicBrainzReleaseGroup] = []
        for page in range(DISCOGRAPHY_MAX_PAGES):
            result = await self._api_client.get_browse_data(
                "release-group",
                artist=artist_mbid,
                limit=str(RELEASE_GROUP_BROWSE_LIMIT),
                offset=str(page * RELEASE_GROUP_BROWSE_LIMIT),
                **{"release-group-status": DISCOGRAPHY_RELEASE_GROUP_STATUS},
            )
            if not result or not (listing := result.get("release-groups")):
                break
            for entry in listing:
                try:
                    release_group = MusicBrainzReleaseGroup.from_raw(entry)
                except (MissingField, InvalidFieldValue) as err:
                    # a single malformed entry should not sink the rest of the discography
                    self.logger.debug(
                        "Skipping malformed release group %s: %s", entry.get("id"), err
                    )
                    continue
                if release_group.primary_type in DISCOGRAPHY_PRIMARY_TYPES and all(
                    secondary_type in SECONDARY_TYPE_MAPPING
                    for secondary_type in release_group.secondary_types or []
                ):
                    release_groups.append(release_group)
            offset = result.get("release-group-offset", page * RELEASE_GROUP_BROWSE_LIMIT)
            if offset + len(listing) >= result.get("release-group-count", 0):
                break
        # a date sorts after the empty string, so undated groups end up last
        release_groups.sort(key=lambda group: group.first_release_date or "", reverse=True)
        return release_groups

    @use_cache(86400 * 7)  # a discography picks up new releases within a week
    async def browse_release_links_by_artist(
        self, artist_mbid: str
    ) -> list[MusicBrainzReleaseLinks]:
        """
        Get the official releases credited to a MusicBrainz artist that link to a music service.

        Results are cached for 7 days.

        :param artist_mbid: MusicBrainz artist id.
        :return: Those releases with their links. Of a much released artist, only the first
            hundred releases added to MusicBrainz and the most recently added ones are browsed,
            a thousand in all.
        """

        def request_page(page: int) -> Awaitable[Any]:
            # each page is used once, to build the cached result
            return self._api_client.fetch_data(
                "release",
                artist=artist_mbid,
                status="official",
                inc="url-rels+media+release-groups",
                limit=str(RELEASE_GROUP_BROWSE_LIMIT),
                offset=str(page * RELEASE_GROUP_BROWSE_LIMIT),
            )

        result = await request_page(0)
        if not result or not (first_page := result.get("releases")):
            return []
        page_count = math.ceil(result.get("release-count", 0) / RELEASE_GROUP_BROWSE_LIMIT)
        # MusicBrainz lists the releases in the order they were added; past the cap the most
        # recent ones are browsed, as they carry most of the links to the streaming services
        later_pages = range(max(1, page_count - DISCOGRAPHY_RELEASE_MAX_PAGES + 1), page_count)
        listing: list[dict[str, Any]] = list(first_page)
        for page_result in await asyncio.gather(*(request_page(page) for page in later_pages)):
            listing.extend((page_result or {}).get("releases") or [])
        linked: list[MusicBrainzReleaseLinks] = []
        for entry in listing:
            # a much released artist has a thousand releases to parse
            await asyncio.sleep(0)
            try:
                release = MusicBrainzBarcodeRelease.from_raw(entry)
            except (MissingField, InvalidFieldValue) as err:
                self.logger.debug("Skipping malformed release %s: %s", entry.get("id"), err)
                continue
            if (links := release_links(release)).urls:
                linked.append(links)
        return linked

    async def get_releasegroup_details(self, releasegroup_id: str) -> MusicBrainzReleaseGroup:
        """Get ReleaseGroup details by providing a MusicBrainz ReleaseGroup id."""
        endpoint = f"release-group/{releasegroup_id}?inc=artists+aliases"
        if result := await self._api_client.get_data(endpoint):
            if "id" not in result:
                result["id"] = releasegroup_id
            try:
                return MusicBrainzReleaseGroup.from_raw(result)
            except MissingField as err:
                raise InvalidDataError from err
        msg = "Invalid MusicBrainz ReleaseGroup ID provided"
        raise InvalidDataError(msg)

    async def get_artist_details_by_album(
        self, artistname: str, ref_album: Album
    ) -> MusicBrainzArtist | None:
        """
        Get musicbrainz artist details by providing the artist name and a reference album.

        MusicBrainzArtist object that is returned does not contain the optional data.
        """
        result: MusicBrainzRelease | MusicBrainzReleaseGroup | None = None
        if mb_id := ref_album.get_external_id(ExternalID.MB_RELEASEGROUP):
            with suppress(InvalidDataError):
                result = await self.get_releasegroup_details(mb_id)
        elif mb_id := ref_album.get_external_id(ExternalID.MB_ALBUM):
            with suppress(InvalidDataError):
                result = await self.get_release_details(mb_id)
        else:
            return None
        if not (result and result.artist_credit):
            return None
        return _matching_artist_credit(result.artist_credit, artistname)

    async def get_artist_details_by_track(
        self, artistname: str, ref_track: Track
    ) -> MusicBrainzArtist | None:
        """
        Get musicbrainz artist details by providing the artist name and a reference track.

        MusicBrainzArtist object that is returned does not contain the optional data.
        """
        if not ref_track.mbid:
            return None
        result = None
        with suppress(InvalidDataError):
            result = await self.get_recording_details(ref_track.mbid)
        if not (result and result.artist_credit):
            return None
        return _matching_artist_credit(result.artist_credit, artistname)

    async def get_mbid_by_url(self, resource_url: str, media_type: MediaType) -> str | None:
        """
        Get the MusicBrainz id of the artist, release or recording a URL is linked to.

        :param resource_url: Public URL of the item on a streaming service, in the exact
            form MusicBrainz stores it (see :func:`canonical_provider_url`).
        :param media_type: Kind of entity to look for: ARTIST, ALBUM or TRACK.
        :return: The MusicBrainz id, or None when the URL is unknown or linked to several
            entities of that kind.
        """
        mbids = await self.get_mbids_by_url(resource_url, media_type)
        # a URL linked to several entities identifies none of them
        return mbids[0] if len(mbids) == 1 else None

    async def get_mbids_by_url(self, resource_url: str, media_type: MediaType) -> list[str]:
        """
        Get the MusicBrainz ids of all artists, releases or recordings a URL is linked to.

        :param resource_url: Public URL of the item on a streaming service, in the exact
            form MusicBrainz stores it (see :func:`canonical_provider_url`).
        :param media_type: Kind of entity to look for: ARTIST, ALBUM or TRACK.
        :return: The MusicBrainz ids, sorted; empty when MusicBrainz does not know the URL.
        """
        entity = URL_RELATION_ENTITY[media_type]
        result = await self._api_client.get_url_data(resource=resource_url, inc=f"{entity}-rels")
        return sorted(url_relation_ids(result, entity))

    async def get_release_group_by_track_name(
        self, artist_name: str, track_name: str
    ) -> tuple[MusicBrainzArtist, list[MusicBrainzReleaseGroup]] | None:
        """
        Find release groups for a track by searching MusicBrainz recordings.

        Returns matching release groups sorted by release date,
        prioritizing the earliest original recording to find the correct releases.

        :param artist_name: Artist name to search for.
        :param track_name: Track name to search for.
        :returns: Tuple of (artist, release_groups) or None.
        """
        if not (result := await self._search_release_groups_by_track_name(artist_name, track_name)):
            return None
        artist, release_groups = result
        return (MusicBrainzArtist.from_raw(artist), [rg for rg, _ in release_groups])

    async def get_release_year_by_track_name(self, artist_name: str, track_name: str) -> int | None:
        """
        Get the year a song was first released, by artist and track name.

        Weaker evidence than :meth:`get_release_year_by_isrc`, which identifies the exact
        recording: this matches on name and only counts studio albums, soundtracks and
        singles named after the song, so an ambiguous or unknown name yields no year
        rather than a guess.
        Costs up to two MusicBrainz requests.

        :param artist_name: Name of the track's primary artist.
        :param track_name: Name of the track.
        :return: The earliest known release year, or None if MusicBrainz does not know it.
        """
        result = await self._search_release_groups_by_track_name(artist_name, track_name)
        if not result or not (release_groups := result[1]):
            return None
        # the release groups are sorted oldest first, and undated ones sort last
        searched_year = release_year(release_groups[0][1])
        # the release found already dates the song, so a lookup that fails costs this song
        # precision rather than the year the search already supplied
        first_release_year: int | None = None
        with suppress(Exception):
            first_release_year = await self._earliest_first_release_year(
                [release_group.id for release_group, _ in release_groups]
            )
        if first_release_year is None:
            return searched_year
        if searched_year is None:
            return first_release_year
        if searched_year - first_release_year > MIN_FIRST_RELEASE_CORRECTION_YEARS:
            return first_release_year
        return searched_year

    async def get_artist_by_track_titles(
        self, artist_name: str, track_titles: Sequence[str]
    ) -> MusicBrainzArtist | None:
        """
        Identify an artist on MusicBrainz by the titles of tracks it is credited on.

        The titles are searched in the given order until a recording with that title credits
        the artist. A title recorded by several artists of that name identifies none of them.
        Costs one MusicBrainz request per title searched.

        MusicBrainzArtist object that is returned does not contain the optional data.

        :param artist_name: Name of the artist.
        :param track_titles: Titles of the artist's tracks, the most telling first.
        :return: The credited artist, or None if no title identifies it.
        """
        search_artist = re.sub(LUCENE_SPECIAL, r"\\\1", artist_name)
        for title in track_titles:
            search_title = re.sub(LUCENE_SPECIAL, r"\\\1", title)
            # a wide page so a namesake credited further down is still seen by the guard below
            result = await self._api_client.get_data(
                "recording", query=f'"{search_title}" AND artist:"{search_artist}"', limit="100"
            )
            hits = (result or {}).get("recordings", [])
            # an exact title anywhere in the results beats a near one higher up
            for strict in (True, False):
                credited: dict[str, MusicBrainzArtist] = {}
                for hit in hits:
                    if not compare_strings(hit.get("title") or "", title, strict):
                        continue
                    recording: MusicBrainzRecording | None = None
                    with suppress(MissingField, InvalidFieldValue):
                        recording = MusicBrainzRecording.from_raw(hit)
                    if recording and (
                        mb_artist := _matching_artist_credit(recording.artist_credit, artist_name)
                    ):
                        credited.setdefault(mb_artist.id, mb_artist)
                if len(credited) == 1:
                    return next(iter(credited.values()))
                if credited:
                    # namesakes who both recorded the title, so the next title has to decide
                    break
        return None

    @staticmethod
    def _link_type_for_relation(relation: MusicBrainzRelation) -> LinkType | None:
        if link_type := URL_RELATION_TYPE_MAPPING.get(relation.type):
            return link_type
        if relation.type == "social network" and relation.url:
            url_lower = relation.url.resource.lower()
            for host, link_type in SOCIAL_HOST_MAPPING:
                if host in url_lower:
                    return link_type
        return None

    def _links_from_relations(
        self, relations: Iterable[MusicBrainzRelation] | None
    ) -> set[MediaItemLink]:
        """Return the links among an entity's current URL relations that have a known type."""
        links: set[MediaItemLink] = set()
        for relation in relations or ():
            if (
                relation.url
                and not relation.ended
                and (link_type := self._link_type_for_relation(relation))
            ):
                links.add(MediaItemLink(type=link_type, url=relation.url.resource))
        return links

    async def _search_release_groups_by_track_name(
        self, artist_name: str, track_name: str
    ) -> tuple[dict[str, Any], list[tuple[MusicBrainzReleaseGroup, str]]] | None:
        """
        Search recordings by artist and track name and aggregate their release groups.

        :param artist_name: Artist name to search for.
        :param track_name: Track name to search for.
        :return: Tuple of (raw artist, release groups with their earliest release date sorted
            oldest first), or None when no recording matched. The release groups are empty
            when the matched recordings carry no studio album, soundtrack or same-named single.
        """
        search_artist = re.sub(LUCENE_SPECIAL, r"\\\1", artist_name)
        search_track = re.sub(LUCENE_SPECIAL, r"\\\1", track_name)
        result = await self._api_client.get_data(
            "recording",
            query=f'"{search_track}" AND artist:"{search_artist}"',
            limit="100",
        )
        if not result or "recordings" not in result:
            return None

        # Collect all matching recordings with their artist and first-release-date
        matches: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        for strict in (True, False):
            for item in result["recordings"]:
                if not compare_strings(item["title"], track_name, strict):
                    continue
                for artist_credit in item.get("artist-credit", []):
                    artist = artist_credit.get("artist", {})
                    artist_matches = compare_strings(artist.get("name", ""), artist_name, strict)
                    if not artist_matches:
                        for alias in artist.get("aliases", []):
                            if compare_strings(alias.get("name", ""), artist_name, strict):
                                artist_matches = True
                                break
                    if artist_matches:
                        first_release = item.get("first-release-date", "") or ""
                        matches.append((item, artist, first_release))
                        break
            if matches:
                break

        if not matches:
            return None

        # Sort by first-release-date to find the earliest (likely original studio recording)
        matches.sort(key=lambda x: x[2] if x[2] else "9999")

        # Aggregate release groups from ALL matching recordings
        # This ensures we find albums even if the first recording only has singles
        all_release_groups: dict[str, tuple[MusicBrainzReleaseGroup, str]] = {}
        for recording, _, _ in matches:
            for rg, release_date in self._get_release_groups_with_dates(recording, track_name):
                rg_id = rg.id
                if rg_id in all_release_groups:
                    existing_rg, existing_date = all_release_groups[rg_id]
                    if release_date and (not existing_date or release_date < existing_date):
                        if not rg.barcode:
                            rg.barcode = existing_rg.barcode
                        all_release_groups[rg_id] = (rg, release_date)
                    elif rg.barcode and not existing_rg.barcode:
                        existing_rg.barcode = rg.barcode
                else:
                    all_release_groups[rg_id] = (rg, release_date)

        if not all_release_groups:
            # Fall back to the earliest recording (for artist lookup at least)
            return (matches[0][1], [])
        # Sort by release date
        sorted_groups = sorted(all_release_groups.values(), key=lambda x: x[1] if x[1] else "9999")
        return (matches[0][1], sorted_groups)

    def _get_release_groups_with_dates(
        self, recording: dict[str, Any], track_name: str
    ) -> list[tuple[MusicBrainzReleaseGroup, str]]:
        """
        Collect release groups for a recording with their release dates.

        Filters out compilations, live and other rereleases, including the compilations
        credited to Various Artists rather than tagged as such. Soundtracks are kept,
        since a song written for a film is first released on one.
        For singles, only includes those where the title matches the track name.
        Returns list of (release_group, release_date) tuples for singles and studio albums.

        :param recording: MusicBrainz recording dict.
        :param track_name: Track name to match against single titles.
        """
        releases = recording.get("releases", [])
        if not releases:
            return []

        # Collect release groups with their earliest release date, deduplicating by ID
        seen: dict[str, tuple[MusicBrainzReleaseGroup, str]] = {}

        for release in releases:
            # Skip bootleg and pseudo-releases
            release_status = release.get("status", "")
            if release_status in ("Bootleg", "Pseudo-Release"):
                continue

            # Plenty of hits compilations carry no Compilation secondary type, so they pass
            # for studio albums. Their releases are credited to Various Artists, which an
            # album or single of one artist never is.
            if _is_various_artists_release(release):
                continue

            rg = release.get("release-group", {})
            rg_id = rg.get("id")
            if not rg_id:
                continue

            primary_type = rg.get("primary-type")
            secondary_types = rg.get("secondary-types", [])

            # Only include singles and studio albums (no compilations, live, etc.)
            if primary_type not in ("Album", "Single"):
                continue
            # A song written for a film or musical is first released on its soundtrack, which
            # MusicBrainz types as an album with a Soundtrack secondary type. Any other
            # secondary type, alongside Soundtrack or not, means the release group is not
            # where the song came out.
            if secondary_types and secondary_types != ["Soundtrack"]:
                continue

            # For singles, only include if the title matches the track name
            # (avoid B-sides and bonus tracks on unrelated singles)
            if primary_type == "Single":
                if not compare_strings(rg.get("title", ""), track_name, strict=False):
                    continue

            release_date = release.get("date", "") or ""
            barcode = release.get("barcode") or None

            # Keep the earliest release date per release group
            if rg_id in seen:
                existing_rg, existing_date = seen[rg_id]
                if release_date and (not existing_date or release_date < existing_date):
                    mb_rg = MusicBrainzReleaseGroup.from_raw(rg)
                    mb_rg.barcode = barcode or existing_rg.barcode
                    seen[rg_id] = (mb_rg, release_date)
                elif barcode and not existing_rg.barcode:
                    existing_rg.barcode = barcode
            else:
                mb_rg = MusicBrainzReleaseGroup.from_raw(rg)
                mb_rg.barcode = barcode
                seen[rg_id] = (mb_rg, release_date)

        return list(seen.values())

    async def _earliest_first_release_year(self, release_group_ids: list[str]) -> int | None:
        """
        Get the year the oldest of the given release groups was first released.

        :param release_group_ids: MusicBrainz release group IDs to look up.
        :return: The earliest known first release year, or None if MusicBrainz knows none.
        """
        # a recording search never yields more than a handful of release groups, so one
        # query covers them all
        safe_ids = (re.sub(LUCENE_SPECIAL, r"\\\1", rg_id) for rg_id in release_group_ids)
        result = await self._api_client.get_data(
            "release-group",
            query=f"rgid:({' OR '.join(safe_ids)})",
            limit="100",
        )
        if not result:
            return None
        years = [
            year
            for release_group in result.get("release-groups", [])
            if (year := release_year(release_group.get("first-release-date"))) is not None
        ]
        return min(years, default=None)

    async def _find_artist_mbid(
        self, artist: Artist, ref_albums: Sequence[Album], ref_tracks: Sequence[Track]
    ) -> tuple[str, bool, str | None] | None:
        """Find an artist's MusicBrainz id, whether only its name found it and the link used."""
        if artist.mbid:
            return artist.mbid, False, None
        if compare_strings(artist.name, VARIOUS_ARTISTS_NAME):
            return VARIOUS_ARTISTS_MBID, True, None
        for url in self._reverse_lookup_urls(artist):
            if mbid := await self.get_mbid_by_url(url, MediaType.ARTIST):
                return mbid, False, url
        # the artist credits of reference items MusicBrainz knows by id
        for ref_album in _first(ref_albums, _has_mb_release_id):
            if mb_artist := await self.get_artist_details_by_album(artist.name, ref_album):
                return mb_artist.id, False, None
        for ref_track in _first(ref_tracks, lambda track: bool(track.mbid)):
            if mb_artist := await self.get_artist_details_by_track(artist.name, ref_track):
                return mb_artist.id, False, None
        # the artist credits of reference items MusicBrainz knows by barcode or ISRC
        for ref_album in _first(ref_albums, _has_barcode):
            barcode = _external_ids(ref_album, ExternalID.BARCODE, is_valid_barcode)[0]
            releases: list[MusicBrainzBarcodeRelease] = []
            with suppress(InvalidDataError):
                releases = await self.get_releases_by_barcode(barcode)
            for release in releases:
                if mb_artist := _matching_artist_credit(release.artist_credit or [], artist.name):
                    return mb_artist.id, False, None
        for ref_track in _first(ref_tracks, _has_isrc):
            isrc = _external_ids(ref_track, ExternalID.ISRC, is_valid_isrc)[0]
            for recording in await self.get_recordings_by_isrc(isrc):
                if mb_artist := _matching_artist_credit(recording.artist_credit, artist.name):
                    return mb_artist.id, False, None
        # last resort: a name search on a reference track
        for ref_track in _first(ref_tracks, lambda track: track.album is not None):
            if ref_track.album and (
                result := await self.search(
                    artist.name, ref_track.album.name, ref_track.name, ref_track.version
                )
            ):
                return result[0].id, True, None
        return None

    async def _release_by_barcode(self, barcode: str, album: Album) -> MusicBrainzRelease | None:
        """Return the release carrying a barcode that is the given album, if any."""
        try:
            candidates = await self.get_releases_by_barcode(barcode)
        except InvalidDataError:
            return None
        # regional variants of one product share its barcode; the official worldwide
        # digital one is the edition the streaming services carry
        candidates.sort(key=_edition_rank)
        # a release group holds the editions of one album, so a barcode found in only one
        # names the album and needs just its title or one of its artists to confirm it,
        # while a barcode shared by different albums needs the title and first artist
        one_album = len({candidate.release_group.id for candidate in candidates}) == 1
        matches = _shares_title_or_artist if one_album else release_matches_album
        for candidate in candidates[:MAX_BARCODE_DETAIL_FETCHES]:
            with suppress(InvalidDataError):
                release = await self.get_release_details(candidate.id)
                if matches(release, album):
                    return release
        return None

    async def _release_by_release_group(
        self, release_group_id: str, library_track_count: int | None, explicit: bool
    ) -> MusicBrainzRelease | None:
        """Return the official digital edition of a release group, if it has exactly one."""
        editions = _official_digital_editions(
            await self.browse_releases_by_release_group(release_group_id),
            library_track_count,
            explicit,
        )
        if len(editions) != 1:
            return None
        with suppress(InvalidDataError):
            return await self.get_release_details(editions[0].id)
        return None

    async def _release_by_name(
        self, album: Album, track_count: int, explicit: bool
    ) -> MusicBrainzRelease | None:
        """Return the release a name search finds as the given album, if it is unambiguous."""
        if not album.artists:
            return None
        artist_name = album.artists[0].name
        search_album = re.sub(LUCENE_SPECIAL, r"\\\1", album.name)
        search_artist = re.sub(LUCENE_SPECIAL, r"\\\1", artist_name)
        candidates = await self._release_search_hits(
            f'release:"{search_album}" AND artist:"{search_artist}"',
            album.name,
            artist_name,
            track_count,
        )
        # editions of one album share its release group; hits in several groups are
        # different albums by the same name, which a name alone cannot tell apart
        if len({candidate.release_group.id for candidate in candidates}) != 1:
            return None
        if explicit:
            candidates = [x for x in candidates if not is_clean_release(x)]
        candidates.sort(key=_edition_rank)
        for candidate in candidates[:MAX_NAME_SEARCH_DETAIL_FETCHES]:
            with suppress(InvalidDataError):
                release = await self.get_release_details(candidate.id)
                if (
                    compare_album_name(release.title, album.name)
                    and _credits_primary_artist(release.artist_credit, artist_name)
                    and sum(medium.track_count for medium in release.media) == track_count
                ):
                    return release
        return None

    async def _release_search_hits(
        self, query: str, album_name: str, artist_name: str | None, track_count: int
    ) -> list[MusicBrainzBarcodeRelease]:
        """Return the releases a search finds of the album, none when the search is incomplete."""
        result = await self._api_client.get_data("release", query=query, limit="100")
        releases = (result or {}).get("releases") or []
        # the hits are only known to be unambiguous when every one of them is seen
        if result and result.get("count", len(releases)) > len(releases):
            return []
        hits: list[MusicBrainzBarcodeRelease] = []
        for raw_release in releases:
            try:
                hit = MusicBrainzBarcodeRelease.from_raw(raw_release)
            except MissingField, InvalidFieldValue:
                return []
            if (
                compare_album_name(hit.title or "", album_name)
                and _track_count(hit) == track_count
                and (not artist_name or _credits_primary_artist(hit.artist_credit, artist_name))
            ):
                hits.append(hit)
        return hits

    async def _recording_by_isrc(self, isrc: str, track: Track) -> MusicBrainzRecording | None:
        """Return the recording carrying an ISRC that is the given track, if any."""
        recordings = await self.get_recordings_by_isrc(isrc)
        # an ISRC is occasionally reused, so the recording must also match the track's
        # length and title; the title may differ when the ISRC names a single recording,
        # as the credited artist is still checked below
        sole_recording = len(recordings) == 1 and bool(track.artists)
        candidates = [
            recording
            for recording in recordings
            if _length_matches(recording, track)
            and (sole_recording or compare_strings(recording.title, track.name, strict=False))
        ]
        if not candidates:
            return None
        # a reused or misassigned ISRC is told apart by the credited artist, so a track that
        # names its artists only takes a recording crediting one of them
        chosen = (
            candidates[0]
            if not track.artists
            else next(
                (
                    recording
                    for recording in candidates
                    if any(
                        _matching_artist_credit(recording.artist_credit, artist.name)
                        for artist in track.artists
                    )
                ),
                None,
            )
        )
        if chosen is None:
            return None
        with suppress(InvalidDataError):
            return await self.get_recording_details(chosen.id)
        return None

    async def _identify_release(
        self, album: Album, library_track_count: int | None, explicit: bool
    ) -> MusicBrainzRelease | None:
        """Identify the exact MusicBrainz release of an album, see :meth:`resolve_release`."""
        if mbid := album.get_external_id(ExternalID.MB_ALBUM):
            with suppress(InvalidDataError):
                return await self.get_release_details(mbid)
        for url in self._reverse_lookup_urls(album):
            if mbid := await self.get_mbid_by_url(url, MediaType.ALBUM):
                with suppress(InvalidDataError):
                    return await self.get_release_details(mbid)
        for barcode in _external_ids(album, ExternalID.BARCODE, is_valid_barcode)[:MAX_REF_ITEMS]:
            if release := await self._release_by_barcode(barcode, album):
                return release
        if release_group_id := album.get_external_id(ExternalID.MB_RELEASEGROUP):
            return await self._release_by_release_group(
                release_group_id, library_track_count, explicit
            )
        if library_track_count:
            return await self._release_by_name(album, library_track_count, explicit)
        return None

    async def _identify_recording(self, track: Track) -> MusicBrainzRecording | None:
        """Identify the MusicBrainz recording of a track, see :meth:`resolve_recording`."""
        if mbid := track.mbid:
            with suppress(InvalidDataError):
                return await self.get_recording_details(mbid)
        for url in self._reverse_lookup_urls(track):
            if mbid := await self.get_mbid_by_url(url, MediaType.TRACK):
                with suppress(InvalidDataError):
                    return await self.get_recording_details(mbid)
        for isrc in _external_ids(track, ExternalID.ISRC, is_valid_isrc)[:MAX_REF_ITEMS]:
            if recording := await self._recording_by_isrc(isrc, track):
                return recording
        if track.album and track.artists:
            result = await self.search(
                track.artists[0].name, track.album.name, track.name, track.version
            )
            if result:
                with suppress(InvalidDataError):
                    return await self.get_recording_details(result[2].id)
        return None

    def _linked_service_domains(self) -> list[str]:
        """Return the domains of the loaded streaming providers MusicBrainz links items to."""
        loaded = {
            provider.domain
            for provider in self.mass.music.providers
            if provider.is_streaming_provider
        }
        return [domain for domain in REVERSE_URL_DOMAINS if domain in loaded]

    @staticmethod
    def _reverse_lookup_urls(item: Artist | Album | Track) -> list[str]:
        """
        Return the streaming service URLs to reverse-look up an item by, a few at most.

        The canonical URL of one mapping per provider comes first (so no single provider
        crowds out the others), then the remaining mappings' own URLs.
        """
        mappings = sorted(
            item.provider_mappings, key=lambda mapping: (mapping.provider_domain, mapping.item_id)
        )
        urls: list[str] = []
        for domain in REVERSE_URL_DOMAINS:
            if not (mapping := next((m for m in mappings if m.provider_domain == domain), None)):
                continue
            if domain == "qobuz" and not mapping.url:
                # a performer without a Qobuz page has its name as id and no URL
                continue
            if url := canonical_mapping_url(mapping, item.media_type):
                urls.append(url)
                # the mapping's own URL is the same item in a form MusicBrainz may not store
                mappings.remove(mapping)
        for mapping in mappings:
            url = mapping.url or ""
            if is_public_catalog_url(url) and url not in urls:
                urls.append(url)
        return urls[:MAX_REVERSE_URL_LOOKUPS]


def relation_urls(relations: Iterable[MusicBrainzRelation] | None) -> list[str]:
    """
    Return the URLs of the current URL relations of a MusicBrainz entity, without duplicates.

    :param relations: URL relations as carried by an artist, release or recording.
    """
    urls: list[str] = []
    for relation in relations or ():
        if relation.url and not relation.ended and relation.url.resource not in urls:
            urls.append(relation.url.resource)
    return urls


def release_links(release: MusicBrainzBarcodeRelease) -> MusicBrainzReleaseLinks:
    """
    Return a release's links to albums on the music services, with what ranks its edition.

    :param release: The release as a barcode search or a release browse lists it.
    """
    return MusicBrainzReleaseLinks(
        id=release.id,
        release_group_id=release.release_group.id,
        digital=is_digital_release(release),
        country=release.country,
        date=release.date,
        urls=[
            url
            for url in relation_urls(release.relations)
            if share_url_provider(url, MediaType.ALBUM)
        ],
    )


def artist_type_and_life_span(
    details: MusicBrainzArtist,
) -> tuple[ArtistEntityType | None, LifeSpan | None]:
    """
    Return the artist type and life span a MusicBrainz artist carries, None for what is unknown.

    :param details: The artist as MusicBrainz returns it.
    """
    artist_entity_type: ArtistEntityType | None = None
    if details.type:
        entity_type = ArtistEntityType(details.type.lower())
        if entity_type != ArtistEntityType.UNKNOWN:
            artist_entity_type = entity_type
    life_span: LifeSpan | None = None
    if details.life_span:
        life_span = LifeSpan(
            begin=details.life_span.begin,
            end=details.life_span.end,
            ended=details.life_span.ended,
        )
    return artist_entity_type, life_span


def is_digital_release(release: MusicBrainzBarcodeRelease) -> bool:
    """
    Return whether a MusicBrainz release has a digital medium.

    :param release: The release as a barcode search or a release group browse lists it.
    """
    return any(medium.format == "Digital Media" for medium in release.media)


def is_clean_release(release: MusicBrainzRelease | MusicBrainzBarcodeRelease) -> bool:
    """
    Return whether MusicBrainz labels a release as the clean edition of an album.

    :param release: The release, with its disambiguation.
    """
    # "edited" and "censored" are left out, as they mostly describe a tracklist or an artwork
    return bool(re.search(r"\bclean\b", release.disambiguation or "", re.IGNORECASE))


def is_public_catalog_url(url: str) -> bool:
    """
    Return whether a URL points at a public catalog host MusicBrainz links to as given.

    :param url: The URL of a MusicBrainz URL relation or of a provider mapping.
    """
    if not url.startswith(("http://", "https://")):
        return False
    host = urlsplit(url).netloc.lower()
    return any(host == public or host.endswith(f".{public}") for public in REVERSE_URL_HOSTS)


def release_matches_album(release: MusicBrainzRelease, album: Album) -> bool:
    """
    Return whether a MusicBrainz release is the given album, by title and primary artist.

    :param release: The release, with its artist credits.
    :param album: The album as a music provider or the library has it.
    """
    if not compare_album_name(release.title, album.name):
        return False
    if not album.artists:
        return True
    if not release.artist_credit:
        return False
    # MusicBrainz credits a compilation to Various Artists whatever the provider says
    primary_credit = release.artist_credit[0]
    return primary_credit.artist.id == VARIOUS_ARTISTS_MBID or bool(
        _matching_artist_credit([primary_credit], album.artists[0].name)
    )


def recording_matches_track(recording: MusicBrainzRecording, track: Track) -> bool:
    """
    Return whether a MusicBrainz recording is the given track, by title and credited artist.

    :param recording: The recording, with its artist credits.
    :param track: The track as a music provider or the library has it.
    """
    if not compare_track_title(recording.title, track.name) and not compare_strings(
        recording.title, track.name, strict=False
    ):
        return False
    if not track.artists or not recording.artist_credit:
        return True
    return any(
        _matching_artist_credit(recording.artist_credit, artist.name) for artist in track.artists
    )


def pair_release_tracks(
    release: MusicBrainzRelease, tracks: Sequence[TrackToMatch]
) -> list[ReleaseTrack] | None:
    """
    Return the release track each of the given tracks is, when the release is exactly them.

    Each track pairs with a release track of the same title and of the disc number, track
    number and length the track carries; a title the release repeats is told apart by those.
    A track number counts from the start of its disc or of the whole release.

    :param release: The release, with its track list.
    :param tracks: Every track of the album, in any order.
    :return: The release track of each track, in the order of the tracks, or None when the
        release holds other tracks or the tracks pair with it in more than one way.
    """
    # a release lookup lists a medium's pregap and data tracks apart from its tracks.
    # The list is in release order: a place in it is a position on the whole release
    release_tracks = [
        ReleaseTrack(track, medium.position) for medium in release.media for track in medium.tracks
    ]
    if len(release_tracks) != len(tracks):
        return None
    pairing = _unique_pairing([_fitting_release_tracks(track, release_tracks) for track in tracks])
    return None if pairing is None else [release_tracks[index] for index in pairing]


def _matching_artist_credit(
    artist_credits: Sequence[MusicBrainzArtistCredit], artist_name: str
) -> MusicBrainzArtist | None:
    """Return the credited artist whose name or alias matches, an exact match preferred."""
    for strict in (True, False):
        for artist_credit in artist_credits:
            if compare_strings(artist_credit.artist.name, artist_name, strict):
                return artist_credit.artist
            for alias in artist_credit.artist.aliases or []:
                if compare_strings(alias.name, artist_name, strict):
                    return artist_credit.artist
    return None


def _shares_title_or_artist(release: MusicBrainzRelease, album: Album) -> bool:
    """Return whether a release has the album's title or credits any of its artists."""
    if compare_album_name(release.title, album.name):
        return True
    return any(
        _matching_artist_credit(release.artist_credit or [], artist.name)
        for artist in album.artists
    )


def _artist_names_match(mb_artist: MusicBrainzArtist, artist_name: str) -> bool:
    """Return whether a MusicBrainz artist goes by the given name, ignoring a leading 'The'."""
    names = [mb_artist.name, *(alias.name for alias in mb_artist.aliases or [])]
    wanted = _without_leading_the(artist_name)
    return any(compare_strings(_without_leading_the(name), wanted, strict=False) for name in names)


def _without_leading_the(name: str) -> str:
    """Return a name without a leading 'The'."""
    return re.sub(r"^the\s+", "", name.strip(), flags=re.IGNORECASE)


def _credits_primary_artist(
    artist_credits: Sequence[MusicBrainzArtistCredit] | None, artist_name: str
) -> bool:
    """Return whether the first artist credit of a release is the given artist."""
    if not artist_credits:
        return False
    return bool(_matching_artist_credit(artist_credits[:1], artist_name))


def _edition_rank(release: MusicBrainzBarcodeRelease) -> tuple[bool, bool, bool, str]:
    """Return the sort key ranking a barcode's releases, the likeliest edition first."""
    return (
        release.status != "Official",
        not is_digital_release(release),
        release.country not in ("XW", "XE"),
        release.date or "9999",
    )


def _official_digital_editions(
    releases: Iterable[MusicBrainzBarcodeRelease],
    library_track_count: int | None,
    explicit: bool,
) -> list[MusicBrainzBarcodeRelease]:
    """
    Return a release group's official digital editions that an album can be.

    :param releases: The releases of the group.
    :param library_track_count: Only return the editions with this many tracks, if given.
    :param explicit: Whether the album is explicit, which rules out the clean editions.
    """
    return [
        release
        for release in releases
        if release.status == "Official"
        and is_digital_release(release)
        and (library_track_count is None or _track_count(release) == library_track_count)
        and not (explicit and is_clean_release(release))
    ]


def _barcode_as_searched(barcode: str) -> str:
    """Return a barcode in the form whose search covers the values MA's own search covers."""
    # MA's search leaves out a barcode written with separators, but covers its normal form
    return barcode if barcode.isdigit() else normalize_external_id(ExternalID.BARCODE, barcode)


def _track_count(release: MusicBrainzBarcodeRelease) -> int:
    """Return the number of tracks over all media of a release."""
    return sum(medium.track_count for medium in release.media)


def _length_matches(recording: MusicBrainzRecording, track: Track) -> bool:
    """Return whether a recording's length is close enough to the track's duration."""
    if recording.length is None or not track.duration:
        return True
    return abs(recording.length - track.duration * 1000) <= RECORDING_LENGTH_TOLERANCE_MS


def _fitting_release_tracks(
    track: TrackToMatch, release_tracks: Sequence[ReleaseTrack]
) -> set[int]:
    """Return the indexes of the release tracks a track can be, the closest titles only."""
    fitting = [
        index
        for index, release_track in enumerate(release_tracks)
        if _position_and_length_fit(track, release_track, index + 1)
    ]
    # the title itself first, then one that differs by its version only, then a near miss
    for titles_match in (
        compare_strings,
        compare_track_title,
        partial(compare_strings, strict=False),
    ):
        if matched := {
            index
            for index in fitting
            if titles_match(release_tracks[index].track.title, track.title)
        }:
            return matched
    return set()


def _position_and_length_fit(
    track: TrackToMatch, release_track: ReleaseTrack, release_position: int
) -> bool:
    """Return whether a release track has the disc number, track number and length of a track."""
    if track.disc_number and track.disc_number != release_track.medium_position:
        return False
    # files of a set of discs are numbered per disc or on from the first to the last
    if track.track_number and track.track_number not in (
        release_track.track.position,
        release_position,
    ):
        return False
    length = release_track.track.length
    if length is None and release_track.track.recording:
        length = release_track.track.recording.length
    if length is None or not track.duration:
        return True
    return abs(length - track.duration * 1000) <= RECORDING_LENGTH_TOLERANCE_MS


def _unique_pairing(candidates: Sequence[set[int]]) -> list[int] | None:
    """Return the only way to give each entry its own of as many candidates, None if not one."""
    remaining = [set(entry_candidates) for entry_candidates in candidates]
    pairing: dict[int, int] = {}
    # each pair taken is the only one left to its entry or to its candidate, so a pairing
    # that completes this way is the only one there is
    while len(pairing) < len(remaining):
        open_entries = [entry for entry in range(len(remaining)) if entry not in pairing]
        forced = next(
            (
                (entry, next(iter(remaining[entry])))
                for entry in open_entries
                if len(remaining[entry]) == 1
            ),
            None,
        )
        if forced is None:
            holders: dict[int, list[int]] = {}
            for entry in open_entries:
                for candidate in remaining[entry]:
                    holders.setdefault(candidate, []).append(entry)
            forced = next(
                (
                    (entries[0], candidate)
                    for candidate, entries in holders.items()
                    if len(entries) == 1
                ),
                None,
            )
        if forced is None:
            return None
        entry, candidate = forced
        pairing[entry] = candidate
        for other in open_entries:
            remaining[other].discard(candidate)
    return [pairing[entry] for entry in range(len(remaining))]


def _external_ids(
    item: Artist | Album | Track, id_type: ExternalID, is_valid: Callable[[str], bool]
) -> list[str]:
    """Return the valid external ids of a type an item carries, in a stable order."""
    return sorted(
        {value for kind, value in item.external_ids if kind == id_type and is_valid(value)}
    )


def _has_mb_release_id(album: Album) -> bool:
    """Return whether an album carries a MusicBrainz release or release group id."""
    return bool(
        album.get_external_id(ExternalID.MB_RELEASEGROUP)
        or album.get_external_id(ExternalID.MB_ALBUM)
    )


def _has_barcode(album: Album) -> bool:
    """Return whether an album carries a valid barcode."""
    return bool(_external_ids(album, ExternalID.BARCODE, is_valid_barcode))


def _has_isrc(track: Track) -> bool:
    """Return whether a track carries a valid ISRC."""
    return bool(_external_ids(track, ExternalID.ISRC, is_valid_isrc))


def _first[ItemT](items: Sequence[ItemT], predicate: Callable[[ItemT], bool]) -> list[ItemT]:
    """Return the first few items that satisfy the predicate, as many as one lookup leg spends."""
    return [item for item in items if predicate(item)][:MAX_REF_ITEMS]


def _is_various_artists_release(release: dict[str, Any]) -> bool:
    """
    Return whether a MusicBrainz release is credited to Various Artists.

    :param release: MusicBrainz release dict from a recording search.
    """
    # MusicBrainz always credits the Various Artists entity by id, while its display name is
    # localized and other artists are named after it, so only the id identifies it.
    return any(
        (credit.get("artist") or {}).get("id") == VARIOUS_ARTISTS_MBID
        for credit in release.get("artist-credit") or ()
    )


def _release_datetime(release_date: str | None) -> datetime | None:
    """
    Return a MusicBrainz date as a datetime, when it is a full date.

    :param release_date: MusicBrainz date, as a year, year-month or full date.
    :return: The date, or None if it is absent or not precise to the day.
    """
    if not release_date or len(release_date) != len("YYYY-MM-DD"):
        return None
    try:
        return datetime.fromisoformat(release_date).replace(tzinfo=UTC)
    except ValueError:
        return None


def _genre_names(*genre_lists: Sequence[MusicBrainzTag] | None) -> set[str] | None:
    """
    Return the names of MusicBrainz genres, or None when there are none.

    :param genre_lists: Genres as carried by an artist, release group, release or recording.
    """
    return {genre.name for genres in genre_lists for genre in genres or ()} or None
