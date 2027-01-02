"""Manage MediaItems of type Audiobook."""

from __future__ import annotations

from datetime import UTC, datetime
from json import loads as json_loads
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from music_assistant_models.auth import Scope
from music_assistant_models.enums import (
    ArtistType,
    MediaType,
    ProviderFeature,
    SortDirection,
    SortField,
)
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    AudiobookSummary,
    ItemMapping,
    ItemMappingSummary,
    MediaCollection,
    MediaItemCollection,
    ProviderMapping,
    UniqueList,
)

from music_assistant.constants import (
    DB_TABLE_ARTISTS,
    DB_TABLE_AUDIOBOOK_ARTISTS,
    DB_TABLE_AUDIOBOOKS,
    DB_TABLE_MEDIA_PROGRESS,
    DB_TABLE_PROVIDER_MAPPINGS,
)
from music_assistant.controllers.music.constants import (
    MATCH_SEARCH_LIMIT,
    RESUME_POSITION_TOLERANCE_SECONDS,
)
from music_assistant.controllers.music.helpers import (
    ResumePoint,
    is_only_source,
    select_resume_point,
)
from music_assistant.controllers.music.listing_cache import Listing
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.compare import (
    compare_audiobook,
    compare_media_item,
    loose_compare_strings,
)
from music_assistant.helpers.database import UNSET
from music_assistant.helpers.datetime import from_utc_timestamp, utc_timestamp
from music_assistant.helpers.json import serialize_to_json
from music_assistant.helpers.util import parse_optional_bool
from music_assistant.models.music_provider import MusicProvider

from .base import AudiobookSyncDetails, MediaControllerBase

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from music_assistant_models.auth import User

    from music_assistant import MusicAssistant


class AudiobooksController(MediaControllerBase[Audiobook]):
    """Controller managing MediaItems of type Audiobook."""

    db_table = DB_TABLE_AUDIOBOOKS
    media_type = MediaType.AUDIOBOOK
    item_cls = Audiobook
    summary_item_cls = AudiobookSummary

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        super().__init__(mass)
        # register (extra) api handlers
        api_base = self.api_base
        self.mass.register_api_command(
            f"music/{api_base}/audiobook_versions", self.versions, required_scope=Scope.LIBRARY_READ
        )

    @property
    def base_query(self) -> tuple[str, dict[str, Any]]:
        """
        Return the base SELECT query for audiobooks and its bound query params.

        The media progress table is joined to hydrate per-user resume info (fully_played,
        resume_position_ms). When a session user is present the join is scoped to that
        user, so multi-user installs don't surface each other's resume state.
        """
        params: dict[str, Any] = {}
        # scope the playlog lookup to the session user (if any) and pick at most one
        # row (the most recent) so the join can never fan out the result set
        playlog_user_clause = ""
        if session_user := get_current_user():
            playlog_user_clause = "AND p2.userid = :playlog_userid "
            params["playlog_userid"] = session_user.user_id
        query = f"""
        SELECT
            audiobooks.*,
            {self._external_ids_query()} AS external_ids,
            {self._favorite_query()} AS favorite,
            {self._provider_mappings_query()} AS provider_mappings,
            (SELECT JSON_GROUP_ARRAY(
                json_object(
                 'item_id', artists.item_id,
                 'provider', 'library',
                 'name', artists.name,
                 'sort_name', artists.sort_name,
                 'media_type', 'artist',
                 'artist_type', artists.artist_type
            ))
            FROM artists JOIN audiobook_artists on audiobook_artists.audiobook_id = audiobooks.item_id WHERE artists.item_id = audiobook_artists.artist_id) AS audiobook_artists,
            playlog.fully_played AS fully_played,
            playlog.seconds_played AS seconds_played,
            playlog.seconds_played * 1000 as resume_position_ms
            FROM audiobooks
            LEFT JOIN {DB_TABLE_MEDIA_PROGRESS} AS playlog ON playlog.id = (
                SELECT p2.id FROM {DB_TABLE_MEDIA_PROGRESS} AS p2
                WHERE p2.item_id = CAST(audiobooks.item_id AS TEXT)
                AND p2.media_type = 'audiobook'
                {playlog_user_clause}ORDER BY p2.timestamp DESC LIMIT 1)
            """
        return query, params

    @property
    def summary_query(self) -> tuple[str, dict[str, Any]]:
        """
        Return the slim SELECT query used for audiobook summary listings.

        Joins the media progress table the same way as the base query to hydrate the
        per-user resume info (fully_played, resume_position_ms).
        """
        params: dict[str, Any] = {}
        playlog_user_clause = ""
        if session_user := get_current_user():
            playlog_user_clause = "AND p2.userid = :playlog_userid "
            params["playlog_userid"] = session_user.user_id
        artists_query = self._artist_mappings_summary_query(
            DB_TABLE_AUDIOBOOK_ARTISTS, "audiobook_id", include_artist_type=True
        )
        query = f"""
        SELECT
            {self._summary_base_columns()},
            audiobooks.version,
            audiobooks.publisher,
            audiobooks.duration,
            audiobooks.authors,
            audiobooks.narrators,
            {self._provider_mappings_query()} AS provider_mappings,
            {artists_query} AS audiobook_artists,
            playlog.fully_played AS fully_played,
            playlog.seconds_played * 1000 as resume_position_ms
            FROM audiobooks
            LEFT JOIN {DB_TABLE_MEDIA_PROGRESS} AS playlog ON playlog.id = (
                SELECT p2.id FROM {DB_TABLE_MEDIA_PROGRESS} AS p2
                WHERE p2.item_id = CAST(audiobooks.item_id AS TEXT)
                AND p2.media_type = 'audiobook'
                {playlog_user_clause}ORDER BY p2.timestamp DESC LIMIT 1)
            """
        return query, params

    if TYPE_CHECKING:

        @overload
        async def library_items(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            order_by: str | None = None,
            provider: str | list[str] | None = None,
            genre: int | list[int] | None = None,
            played_only: bool = False,
            *,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            summary: bool = True,
            collapse_collections: Literal[False] = False,
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
            **kwargs: Any,
        ) -> list[Audiobook]: ...

        @overload
        async def library_items(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            order_by: str | None = None,
            provider: str | list[str] | None = None,
            genre: int | list[int] | None = None,
            played_only: bool = False,
            *,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            summary: bool = True,
            collapse_collections: Literal[True],
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
            **kwargs: Any,
        ) -> list[Audiobook] | list[Audiobook | MediaCollection[Audiobook]]: ...

        @overload
        async def library_items(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            order_by: str | None = None,
            provider: str | list[str] | None = None,
            genre: int | list[int] | None = None,
            played_only: bool = False,
            *,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            summary: bool = True,
            collapse_collections: bool,
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
            **kwargs: Any,
        ) -> list[Audiobook] | list[Audiobook | MediaCollection[Audiobook]]: ...

    async def library_items(  # noqa: PLR0913
        self,
        favorite: bool | None = None,
        search: str | None = None,
        limit: int = 500,
        offset: int = 0,
        order_by: str | None = None,
        provider: str | list[str] | None = None,
        genre: int | list[int] | None = None,
        played_only: bool = False,
        *,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        summary: bool = True,
        collapse_collections: bool = False,
        reachable_via: list[str] | None = None,
        random_seed: int | None = None,
        **kwargs: Any,
    ) -> list[Audiobook] | list[Audiobook | MediaCollection[Audiobook]]:
        """
        Get in-database audiobooks.

        :param favorite: Only include the current user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param limit: Maximum number of items to return.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param order_by: DEPRECATED - use sort_field and sort_direction instead.
        :param provider: Filter by provider instance ID (single string or list).
        :param genre: Filter by genre id(s).
        :param played_only: Only include audiobooks that have been played.
        :param sort_field: Sort field to use.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param summary: When True (default), return slim summary items containing only the
            fields needed for a list view. Set to False to get fully hydrated items.
        :param collapse_collections: Collapse available collections. Items in a collection won't
            be returned individually.
        :param reachable_via: Restrict results to items with a provider mapping reachable
            through one of these provider instance ids (OR semantics). See
            `MediaControllerBase.library_items` for the full semantics.
        """
        field, direction = self.resolve_sort(sort_field, sort_direction, order_by)
        reachable_via = self._resolve_reachable_via(reachable_via)
        if reachable_via is not None and not reachable_via:
            return []
        extra_query_params: dict[str, Any] = {}
        extra_query_parts: list[str] = []
        result = await self.get_library_items_by_query(
            favorite=favorite,
            search=search,
            genre_ids=genre,
            limit=limit,
            offset=offset,
            sort_field=field,
            sort_direction=direction,
            provider_filter=self._provider_filter_considering_reachability(provider, reachable_via),
            extra_query_parts=extra_query_parts,
            extra_query_params=extra_query_params,
            played_only=played_only,
            in_library_only=True,
            summary=summary,
            collapse_collections=collapse_collections,
            reachable_via=reachable_via,
            random_seed=random_seed,
        )
        if search and len(result) < 25 and not offset:
            # append author items to result
            extra_query_parts = [
                "WHERE audiobooks.authors LIKE :search or audiobooks.narrators LIKE :search",
            ]
            extra_query_params["search"] = f"%{search}%"
            existing_uris = {item.uri for item in result}
            author_matches = await self.get_library_items_by_query(
                favorite=favorite,
                search=None,
                genre_ids=genre,
                limit=limit,
                sort_field=field,
                sort_direction=direction,
                provider_filter=self._provider_filter_considering_reachability(
                    provider, reachable_via
                ),
                extra_query_parts=extra_query_parts,
                extra_query_params=extra_query_params,
                in_library_only=True,
                summary=summary,
                collapse_collections=collapse_collections,
                reachable_via=reachable_via,
                random_seed=random_seed,
            )
            # prevent duplicates (when the author is also in the title)
            return result + [x for x in author_matches if x.uri not in existing_uris]
        return result

    async def versions(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        limit: int | None = 500,
        offset: int = 0,
        random_seed: int | None = None,
    ) -> list[Audiobook]:
        """
        Return the versions of an audiobook on all providers, searched, sorted and paged.

        :param item_id: The audiobook id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param search: Only list the versions whose name contains this text.
        :param sort_field: Sort field, the order the providers list them in (ORIGINAL) when
            omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of versions to return; 0 returns them all.
        :param offset: Number of versions to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises InvalidDataError: When the sort field is not offered for versions.
        """
        return await self._versions_listing(
            item_id,
            provider_instance_id_or_domain,
            lambda provider_id: self._assemble_versions(item_id, provider_id),
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def match_provider(
        self, db_audiobook: Audiobook, provider: MusicProvider, strict: bool = True
    ) -> list[ProviderMapping]:
        """
        Try to find match on (streaming) provider for the provided (database) audiobook.

        This is used to link objects of different providers/qualities together.
        """
        self.logger.debug(
            "Trying to match audiobook %s on provider %s",
            db_audiobook.name,
            provider.name,
        )
        matches: list[ProviderMapping] = []
        author_name = db_audiobook.authors[0] if db_audiobook.authors else ""
        search_str = f"{author_name} - {db_audiobook.name}" if author_name else db_audiobook.name
        search_result = await self.search(
            search_str, provider.instance_id, limit=MATCH_SEARCH_LIMIT
        )
        for search_result_item in search_result:
            if not search_result_item.available:
                continue
            if not compare_media_item(db_audiobook, search_result_item, strict=strict):
                continue
            # we must fetch the full audiobook version, search results can be simplified objects
            prov_audiobook = await self.get_provider_item(
                search_result_item.item_id,
                search_result_item.provider,
                fallback=search_result_item,
            )
            if compare_audiobook(db_audiobook, prov_audiobook, strict=strict):
                # exact match
                matches.extend(prov_audiobook.provider_mappings)
        if not matches:
            self.logger.debug(
                "Could not find match for Audiobook %s on provider %s",
                db_audiobook.name,
                provider.name,
            )
        return matches

    async def match_providers(self, db_audiobook: Audiobook) -> None:
        """
        Try to find match on all (streaming) providers for the provided (database) audiobook.

        This is used to link objects of different providers/qualities together.
        """
        if db_audiobook.provider != "library":
            return  # Matching only supported for database items

        # try to find match on all providers
        cur_provider_domains = {x.provider_domain for x in db_audiobook.provider_mappings}
        for provider in self.mass.music.providers:
            if provider.domain in cur_provider_domains:
                continue
            if ProviderFeature.SEARCH not in provider.supported_features:
                continue
            if MediaType.AUDIOBOOK not in provider.supported_media_types:
                continue
            if not provider.is_streaming_provider:
                # matching on unique providers is pointless as they push (all) their content to MA
                continue
            if match := await self.match_provider(db_audiobook, provider):
                # 100% match, we update the db with the additional provider mapping(s)
                await self.add_provider_mappings(db_audiobook.item_id, match)
                cur_provider_domains.add(provider.domain)

    async def remove_item_from_library(self, item_id: str | int, recursive: bool = True) -> None:
        """Delete item from the library(database)."""
        db_id = int(item_id)  # ensure integer
        # remove the item before its relations so failed analysis cleanup leaves it intact
        await super().remove_item_from_library(item_id)
        # delete entry(s) from album artists table
        await self.mass.music.database.delete(DB_TABLE_AUDIOBOOK_ARTISTS, {"audiobook_id": db_id})

    async def _assemble_versions(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> Listing[Audiobook]:
        """Return all versions of an audiobook we can find on all providers."""
        audiobook = await self.get_provider_item(item_id, provider_instance_id_or_domain)
        search_query = audiobook.name

        async def _find_versions(provider: MusicProvider) -> list[Audiobook]:
            return [
                prov_item
                for prov_item in await self.search(search_query, provider.instance_id)
                if loose_compare_strings(audiobook.name, prov_item.name)
                # make sure that the 'base' version is NOT included
                and not audiobook.provider_mappings.intersection(prov_item.provider_mappings)
            ]

        return await self._gather_provider_versions(_find_versions)

    async def _add_library_item(self, item: Audiobook, overwrite_existing: bool = False) -> int:
        """Add a new record to the database."""
        # only serialize str narrators/ authors to db
        _authors = [author for author in item.authors if isinstance(author, str)]
        _narrators = [narrator for narrator in item.narrators if isinstance(narrator, str)]
        db_id = await self.mass.music.database.insert(
            self.db_table,
            {
                "name": item.name,
                "sort_name": item.sort_name,
                "version": item.version,
                "metadata": serialize_to_json(item.metadata),
                "publisher": item.publisher,
                "authors": serialize_to_json(_authors),
                "narrators": serialize_to_json(_narrators),
                "duration": item.duration,
                "search_name": create_safe_string(item.name, True, True),
                "search_sort_name": create_safe_string(item.sort_name or "", True, True),
                "timestamp_added": int(item.date_added.timestamp()) if item.date_added else UNSET,
            },
        )
        # update/set external id lookup table
        await self.set_external_ids(db_id, item.external_ids)
        # update/set provider_mappings table
        await self.set_provider_mappings(db_id, item.provider_mappings)
        self.logger.debug("added %s to database (id: %s)", item.name, db_id)
        await self._set_playlog(db_id, item)
        await self._set_artist_mappings(item, db_id)

        return db_id

    async def _set_artist_mappings(
        self, item: Audiobook, db_id: int, overwrite: bool = False
    ) -> None:
        # update artist mappings - the sync method in the provider model raises an exception
        # if not all entries are either of type str or Artist
        linked_ids: set[int] = set()
        updated_types: set[str] = set()
        for values, artist_type in (
            (item.authors, ArtistType.AUTHOR),
            (item.narrators, ArtistType.NARRATOR),
        ):
            if not values:
                # a role the update omits says nothing about its stored links
                continue
            updated_types.add(artist_type.value)
            for artist in values:
                if isinstance(artist, Artist):
                    # just to be sure
                    artist.artist_type = artist_type
                # a library item names its (already linked) artists as mappings
                elif not (isinstance(artist, ItemMapping) and artist.provider == "library"):
                    continue
                db_artist = await self._set_audiobook_author_narrator(db_id, artist=artist)
                linked_ids.add(int(db_artist.item_id))
        if not updated_types:
            return
        # links carry no role or source: without overwrite, only drop the links
        # the reporting provider owns, other providers of the book keep theirs
        # ownership is per artist, not per book: assumes one provider links a given
        # artist, which holds while Audiobookshelf is the only one sending links
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT {DB_TABLE_AUDIOBOOK_ARTISTS}.artist_id, {DB_TABLE_ARTISTS}.artist_type, "
            f"EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
            f"WHERE pm.media_type = '{MediaType.ARTIST.value}' "
            f"AND pm.item_id = {DB_TABLE_AUDIOBOOK_ARTISTS}.artist_id "
            "AND pm.provider_instance = :instance_id) AS reported "
            f"FROM {DB_TABLE_AUDIOBOOK_ARTISTS} JOIN {DB_TABLE_ARTISTS} "
            f"ON {DB_TABLE_ARTISTS}.item_id = {DB_TABLE_AUDIOBOOK_ARTISTS}.artist_id "
            "WHERE audiobook_id = :db_id",
            {"db_id": db_id, "instance_id": item.provider},
            limit=0,
        )
        stale_ids = [
            row["artist_id"]
            for row in rows
            if row["artist_id"] not in linked_ids
            # one artist row may serve as author and narrator, so an update
            # covering both roles owns every link
            and (len(updated_types) == 2 or row["artist_type"] in updated_types)
            and (overwrite or row["reported"])
        ]
        if stale_ids:
            await self.mass.music.database.delete(
                DB_TABLE_AUDIOBOOK_ARTISTS,
                query=f"WHERE audiobook_id = {db_id} "
                f"AND artist_id IN ({','.join(str(x) for x in stale_ids)})",
            )

    async def _set_audiobook_author_narrator(
        self, db_id: int, artist: Artist | ItemMapping, overwrite: bool = False
    ) -> ItemMapping:
        """Store Album Artist info."""
        db_artist: Artist | ItemMapping | None = None
        if artist.provider == "library":
            db_artist = artist
        elif existing := await self.mass.music.artists.get_library_item_by_prov_id(
            artist.item_id, artist.provider
        ):
            db_artist = existing

        if not db_artist or overwrite:
            # Convert ItemMapping to Artist if needed
            artist_to_add = (
                self.mass.music.artists.artist_from_item_mapping(artist)
                if isinstance(artist, ItemMapping)
                else artist
            )
            db_artist = await self.mass.music.artists.add_item_to_library(
                artist_to_add, overwrite_existing=overwrite
            )
        # write (or update) record in album_artists table
        await self.mass.music.database.insert_or_replace(
            DB_TABLE_AUDIOBOOK_ARTISTS,
            {
                "audiobook_id": db_id,
                "artist_id": int(db_artist.item_id),
            },
        )
        return ItemMapping.from_item(db_artist)

    async def _update_library_item(
        self,
        item_id: str | int,
        update: Audiobook,
        overwrite: bool = False,
        *,
        set_playlog: bool = True,
    ) -> None:
        """Update existing record in the database."""
        db_id = int(item_id)  # ensure integer
        cur_item = await self.get_library_item(db_id)
        stored_collections = cur_item.metadata.collections
        # plain names and collections are shared by all providers of the book,
        # so only a sole one replaces them
        sole_provider = is_only_source(update.provider, cur_item.provider_mappings)
        metadata = update.metadata if overwrite else cur_item.metadata.update(update.metadata)
        if not overwrite and update.metadata.images is not None:
            # audiobooks have no image picker, so keep the cover in sync with the
            # provider instead of accumulating merged entries
            metadata.images = update.metadata.images
        if not overwrite and update.metadata.collections is not None:
            # an empty list replaces them as well, to prevent stale collections
            metadata.collections = (
                update.metadata.collections
                if sole_provider or not stored_collections
                else stored_collections
            )
        cur_item.external_ids.update(update.external_ids)
        name = update.name if overwrite else cur_item.name
        sort_name = update.sort_name if overwrite else cur_item.sort_name or update.sort_name
        # only serialize str narrators/ authors to db
        _update_authors = [author for author in update.authors if isinstance(author, str)]
        _update_narrators = [narrator for narrator in update.narrators if isinstance(narrator, str)]
        _cur_authors = [author for author in cur_item.authors if isinstance(author, str)]
        _cur_narrators = [narrator for narrator in cur_item.narrators if isinstance(narrator, str)]
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {
                "name": name,
                "sort_name": sort_name,
                "version": update.version if overwrite else cur_item.version or update.version,
                "metadata": serialize_to_json(metadata),
                "publisher": cur_item.publisher or update.publisher,
                "authors": serialize_to_json(
                    _update_authors
                    if overwrite or (sole_provider and _update_authors)
                    else _cur_authors or _update_authors
                ),
                "narrators": serialize_to_json(
                    _update_narrators
                    if overwrite or (sole_provider and _update_narrators)
                    else _cur_narrators or _update_narrators
                ),
                "duration": update.duration if overwrite else cur_item.duration or update.duration,
                "search_name": create_safe_string(name, True, True),
                "search_sort_name": create_safe_string(sort_name or "", True, True),
                "timestamp_added": int(update.date_added.timestamp())
                if update.date_added
                else UNSET,
            },
        )
        # update/set external id lookup table
        await self.set_external_ids(
            db_id, update.external_ids if overwrite else cur_item.external_ids
        )
        # update/set provider_mappings table
        provider_mappings = (
            update.provider_mappings
            if overwrite
            else {*update.provider_mappings, *cur_item.provider_mappings}
        )
        await self.set_provider_mappings(db_id, provider_mappings, overwrite)
        self.logger.debug("updated %s in database: (id %s)", update.name, db_id)
        # setting the playlog drops the progress stored for the provider's own item, so only do
        # that when the update brings a resume point to replace it
        if set_playlog and ResumePoint.from_item(update) is not None:
            await self._set_playlog(db_id, update)
        await self._set_artist_mappings(update, db_id, overwrite=overwrite)

    async def _update_library_item_for_merge(self, item_id: int, update: Audiobook) -> None:
        """Merge audiobook model state without applying a source resume position."""
        await self._update_library_item(item_id, update, set_playlog=False)

    async def _set_playlog(self, db_id: int, media_item: Audiobook) -> None:
        """Update/set the playlog table for the given audiobook db item_id."""
        if user := await self._playlog_user(media_item.provider_mappings):
            user_ids = [user.user_id]
        else:
            # NOTE: if no user was found, we will alter the playlog for all users
            user_ids = [user.user_id for user in await self.mass.webserver.auth.list_users()]

        # cleanup provider specific entries for this item
        # we always prefer the library playlog entry
        for prov_mapping in media_item.provider_mappings:
            for user_id in user_ids:
                await self.mass.music.database.delete(
                    DB_TABLE_MEDIA_PROGRESS,
                    {
                        "media_type": self.media_type.value,
                        "item_id": prov_mapping.item_id,
                        "provider": prov_mapping.provider_instance,
                        "userid": user_id,
                    },
                )
        if (provider_point := ResumePoint.from_item(media_item)) is None:
            return
        # stamped when the provider recorded it, which orders the in progress items;
        # a time in the future counts as now
        timestamp = utc_timestamp()
        if provider_point.timestamp is not None:
            timestamp = min(provider_point.timestamp.timestamp(), timestamp)

        for user_id in user_ids:
            cur_entry = await self.mass.music.database.get_row(
                DB_TABLE_MEDIA_PROGRESS,
                {
                    "media_type": self.media_type.value,
                    "item_id": db_id,
                    "provider": "library",
                    "userid": user_id,
                },
            )
            seconds_played = int((media_item.resume_position_ms or 0) / 1000)
            # skip the user if nothing changed, or Music Assistant's own record wins
            if cur_entry and (
                (
                    parse_optional_bool(cur_entry["fully_played"]) == media_item.fully_played
                    and abs((cur_entry["seconds_played"] or 0) - seconds_played)
                    <= RESUME_POSITION_TOLERANCE_SECONDS
                )
                or select_resume_point(provider_point, ResumePoint.from_playlog_row(cur_entry))
                is not provider_point
            ):
                continue

            progress = {
                "item_id": db_id,
                "provider": "library",
                "media_type": media_item.media_type.value,
                "name": media_item.name,
                "image": serialize_to_json(media_item.image.to_dict())
                if media_item.image
                else None,
                "fully_played": media_item.fully_played,
                "seconds_played": seconds_played,
                "timestamp": timestamp,
                "userid": user_id,
            }
            # a started book that was finished in another app is a play, also when the sync
            # sees it before the provider reports it. Without a time from the provider,
            # it can be an old finish of a book that was started again. Providers also list
            # books nobody started, at the beginning.
            if (
                provider_point.timestamp is not None
                and cur_entry
                and cur_entry["seconds_played"]
                and await self.mass.music._record_completed_play(
                    {**progress, "artists": None, "queue_id": None, "user_initiated": False},
                    int(media_item.duration) or None,
                    user_is_resolved=user is not None,
                )
            ):
                await self.mass.music.database.execute_write(
                    f"UPDATE {self.db_table} SET play_count = play_count + 1, "
                    "last_played = MAX(COALESCE(last_played, 0), :timestamp) "
                    "WHERE item_id = :item_id",
                    {"timestamp": timestamp, "item_id": db_id},
                )
            await self.mass.music.database.insert(
                DB_TABLE_MEDIA_PROGRESS, progress, allow_replace=True
            )

    async def _authors_narrators(self, column: str) -> UniqueList[str]:
        """Return all available authors."""
        assert self.mass.music.database is not None  # for type checking
        rows = await self.mass.music.database.get_rows_from_query(
            query=f"SELECT DISTINCT {column} FROM {DB_TABLE_AUDIOBOOKS}"
        )
        result: set[str] = set()
        for row in rows:
            result.update(json_loads(row[column]))
        return UniqueList(sorted(result))

    async def _sync_details_query_parts(
        self, provider_mappings: Iterable[ProviderMapping]
    ) -> tuple[str, str, dict[str, Any]]:
        """Return extra (columns, joins, params) for the audiobooks sync-details query."""
        # the sync loop needs the stored authors/narrators (linked and plain)
        # plus the user-scoped resume state to detect changes on the provider side
        params: dict[str, Any] = {}
        # scope the playlog lookup to the user _set_playlog writes for (if any) and
        # pick at most one row (the most recent) so the join can never fan out
        playlog_user_clause = ""
        if user := await self._playlog_user(provider_mappings):
            playlog_user_clause = "AND p2.userid = :playlog_userid "
            params["playlog_userid"] = user.user_id
        extra_columns = f"""
            , (
                SELECT JSON_GROUP_ARRAY(json_array(
                    artists.item_id, artists.artist_type, pm.provider_instance, pm.provider_item_id
                ))
                FROM {DB_TABLE_AUDIOBOOK_ARTISTS}
                JOIN artists ON artists.item_id = audiobook_artists.artist_id
                JOIN provider_mappings pm ON pm.item_id = artists.item_id
                AND pm.media_type = '{MediaType.ARTIST.value}'
                WHERE audiobook_artists.audiobook_id = audiobooks.item_id
            ) AS artist_links
            , audiobooks.authors AS stored_authors
            , audiobooks.narrators AS stored_narrators
            , json_extract(audiobooks.metadata, '$.collections') AS stored_collections
            , json_extract(audiobooks.metadata, '$.description') IS NOT NULL AS has_description
            , audiobooks.duration > 0 AS has_duration
            , playlog.fully_played AS fully_played
            , playlog.seconds_played * 1000 AS resume_position_ms
            , playlog.timestamp AS resume_position_timestamp
        """
        extra_joins = (
            f"LEFT JOIN {DB_TABLE_MEDIA_PROGRESS} AS playlog ON playlog.id = ("
            f"SELECT p2.id FROM {DB_TABLE_MEDIA_PROGRESS} p2 "
            "WHERE p2.item_id = CAST(audiobooks.item_id AS TEXT) "
            "AND p2.media_type = 'audiobook' AND p2.provider = 'library' "
            f"{playlog_user_clause}ORDER BY p2.timestamp DESC LIMIT 1)"
        )
        return extra_columns, extra_joins, params

    async def _playlog_user(self, provider_mappings: Iterable[ProviderMapping]) -> User | None:
        """Return the user whose playlog a provider's progress goes to, None for all users."""
        if session_user := get_current_user():
            return session_user
        return await self.mass.music._get_user_for_provider(provider_mappings)

    def _parse_sync_details_row(self, db_row: Mapping[str, Any]) -> AudiobookSyncDetails:
        """Parse a raw sync-details db row into an AudiobookSyncDetails object."""
        resume_position_ms = db_row["resume_position_ms"]
        resume_position_timestamp = db_row["resume_position_timestamp"]
        return AudiobookSyncDetails(
            item_id=db_row["item_id"],
            date_added=datetime.fromtimestamp(db_row["timestamp_added"], tz=UTC),
            provider_mappings=self._parse_sync_details_mappings(db_row),
            images=self._parse_sync_details_images(db_row),
            rating=db_row["rating"],
            artist_links=frozenset(
                (int(artist_id), artist_type, inst, item_id)
                for artist_id, artist_type, inst, item_id in json_loads(db_row["artist_links"])
            ),
            authors=tuple(
                x for x in json_loads(db_row["stored_authors"] or "[]") if isinstance(x, str)
            ),
            narrators=tuple(
                x for x in json_loads(db_row["stored_narrators"] or "[]") if isinstance(x, str)
            ),
            collections=frozenset(
                MediaItemCollection.from_dict(collection)
                for collection in json_loads(db_row["stored_collections"] or "[]")
            ),
            has_description=bool(db_row["has_description"]),
            has_duration=bool(db_row["has_duration"]),
            fully_played=parse_optional_bool(db_row["fully_played"]),
            resume_position_ms=int(resume_position_ms) if resume_position_ms is not None else None,
            resume_position_timestamp=from_utc_timestamp(resume_position_timestamp)
            if resume_position_timestamp is not None
            else None,
        )

    def _parse_summary_row(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> AudiobookSummary:
        """Parse a raw summary db row into an AudiobookSummary object."""
        item = cast("AudiobookSummary", super()._parse_summary_row(db_row, hidden_sources))
        item.version = db_row["version"] or ""
        item.publisher = db_row["publisher"]
        item.duration = db_row["duration"] or 0
        item.fully_played = parse_optional_bool(db_row["fully_played"])
        item.resume_position_ms = db_row["resume_position_ms"]
        # authors/narrators: prefer the linked artist records (as slim mappings),
        # fall back to the plain string values stored on the audiobook itself
        authors: list[ItemMappingSummary] = []
        narrators: list[ItemMappingSummary] = []
        if raw_audiobook_artists := db_row["audiobook_artists"]:
            for artist in json_loads(raw_audiobook_artists):
                mapping = ItemMappingSummary(
                    media_type=MediaType.ARTIST,
                    item_id=str(artist["item_id"]),
                    provider="library",
                    name=artist["name"],
                    sort_name=artist["sort_name"],
                )
                if artist["artist_type"] == ArtistType.AUTHOR.value:
                    authors.append(mapping)
                elif artist["artist_type"] == ArtistType.NARRATOR.value:
                    narrators.append(mapping)
        item.authors = UniqueList(authors or json_loads(db_row["authors"] or "[]"))
        item.narrators = UniqueList(narrators or json_loads(db_row["narrators"] or "[]"))
        return item
