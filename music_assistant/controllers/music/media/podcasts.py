"""Manage MediaItems of type Podcast."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import nullcontext
from datetime import UTC, datetime
from json import loads as json_loads
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.auth import Scope
from music_assistant_models.enums import (
    ListingType,
    MediaType,
    ProviderFeature,
    SortDirection,
    SortField,
)
from music_assistant_models.errors import MediaNotFoundError, ProviderUnavailableError
from music_assistant_models.helpers import create_safe_string, create_uri
from music_assistant_models.media_items import (
    MediaItemTranscriptCue,
    Podcast,
    PodcastEpisode,
    PodcastSummary,
    ProviderMapping,
)

from music_assistant.constants import DB_TABLE_MEDIA_PROGRESS, DB_TABLE_PODCASTS
from music_assistant.controllers.music.constants import MATCH_SEARCH_LIMIT
from music_assistant.controllers.music.helpers import ResumePoint, select_resume_point
from music_assistant.controllers.music.listing import apply_listing, resolve_listing_sort
from music_assistant.controllers.music.listing_cache import Listing, cached_listing
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.audio import get_probed_duration
from music_assistant.helpers.compare import (
    compare_media_item,
    compare_podcast,
    loose_compare_strings,
)
from music_assistant.helpers.database import UNSET
from music_assistant.helpers.json import serialize_to_json
from music_assistant.models.music_provider import (
    PROVIDER_FETCH_ERRORS,
    MusicProvider,
    provider_fetch_log_level,
)

from .base import MediaControllerBase, PodcastSyncDetails

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from music_assistant_models.auth import User
    from music_assistant_models.media_items import ItemMapping, MediaItemType

    from music_assistant import MusicAssistant


class PodcastsController(MediaControllerBase[Podcast]):
    """Controller managing MediaItems of type Podcast."""

    db_table = DB_TABLE_PODCASTS
    media_type = MediaType.PODCAST
    item_cls = Podcast
    summary_item_cls = PodcastSummary

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        super().__init__(mass)
        # register (extra) api handlers
        api_base = self.api_base
        self.mass.register_api_command(
            f"music/{api_base}/podcast_episodes",
            self.episodes,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            f"music/{api_base}/podcast_episode",
            self.episode,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            f"music/{api_base}/podcast_episode_transcript",
            self.episode_transcript,
            required_scope=Scope.LIBRARY_READ,
        )
        self.mass.register_api_command(
            f"music/{api_base}/podcast_versions", self.versions, required_scope=Scope.LIBRARY_READ
        )
        self.mass.register_api_command(
            f"music/{api_base}/mark_older_episodes_played",
            self.mark_older_episodes_played,
            required_scope=Scope.LIBRARY_WRITE,
            allow_impersonation=True,
        )

    @property
    def summary_query(self) -> tuple[str, dict[str, Any]]:
        """Return the slim SELECT query used for podcast summary listings."""
        query = f"""
        SELECT
            {self._summary_base_columns()},
            podcasts.version,
            podcasts.publisher,
            podcasts.total_episodes,
            {self._provider_mappings_query()} AS provider_mappings
            FROM podcasts"""
        return query, {}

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
        reachable_via: list[str] | None = None,
        random_seed: int | None = None,
        **kwargs: Any,
    ) -> list[Podcast]:
        """
        Get in-database podcasts.

        :param favorite: Only include the current user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param limit: Maximum number of items to return.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param order_by: DEPRECATED - use sort_field and sort_direction instead.
        :param provider: Filter by provider instance ID (single string or list).
        :param genre: Filter by genre id(s).
        :param played_only: Only include podcasts that have been played.
        :param sort_field: Sort field to use.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param summary: When True (default), return slim summary items containing only the
            fields needed for a list view. Set to False to get fully hydrated items.
        :param reachable_via: Restrict results to items with a provider mapping reachable
            through one of these provider instance ids (OR semantics). See
            `MediaControllerBase.library_items` for the full semantics.
        """
        field, direction = self.resolve_sort(sort_field, sort_direction, order_by)
        reachable_via = self._resolve_reachable_via(reachable_via)
        if reachable_via is not None and not reachable_via:
            return []
        result = await self.get_library_items_by_query(
            favorite=favorite,
            search=search,
            genre_ids=genre,
            limit=limit,
            offset=offset,
            sort_field=field,
            sort_direction=direction,
            provider_filter=self._provider_filter_considering_reachability(provider, reachable_via),
            played_only=played_only,
            in_library_only=True,
            summary=summary,
            reachable_via=reachable_via,
            random_seed=random_seed,
        )
        if search and len(result) < 25 and not offset:
            # append publisher items to result
            extra_query_parts: list[str] = [
                "WHERE podcasts.publisher LIKE :search",
            ]
            extra_query_params: dict[str, Any] = {
                "search": f"%{search}%",
            }
            return result + await self.get_library_items_by_query(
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
                reachable_via=reachable_via,
                random_seed=random_seed,
            )
        return result

    async def episodes(  # noqa: PLR0913
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        fully_played: bool | None = None,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        limit: int | None = 500,
        offset: int = 0,
        exclude_item_id: str | None = None,
        random_seed: int | None = None,
        force_refresh: bool = False,
    ) -> list[PodcastEpisode]:
        """
        Return the episodes of a podcast, searched, sorted and paged.

        The whole podcast is fetched from its provider once and served from the cache for a
        while; the resume position and played state are the current user's.

        :param item_id: The podcast id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param fully_played: Only list the episodes the current user played to the end (True),
            or the ones not played to the end (False).
        :param search: Only list the episodes whose name contains this text.
        :param sort_field: Sort field, the newest episode first (POSITION) when omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of episodes to return; 0 returns them all.
        :param offset: Number of episodes to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param exclude_item_id: Episode item ID to omit from the listing.
        :param force_refresh: Fetch the episodes anew instead of serving them from a cache.
        :raises InvalidDataError: When the sort field is not offered for podcast episodes.
        """
        # an unsupported sort is rejected before the podcast is fetched
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.PODCAST_EPISODES, sort_field, sort_direction
        )
        strict = provider_instance_id_or_domain == "library"
        library_podcast, item_id, provider_instance_id_or_domain = await self._podcast_source(
            item_id, provider_instance_id_or_domain
        )
        provider = self.mass.music.resolve_visible_provider(provider_instance_id_or_domain, strict)
        if not isinstance(provider, MusicProvider):
            return []
        try:
            # a refresh assembles the listing anew and replaces the cached one
            async with self.mass.cache.handle_refresh(True) if force_refresh else nullcontext():
                episodes = await cached_listing(
                    self.mass,
                    ListingType.PODCAST_EPISODES,
                    create_uri(MediaType.PODCAST, provider.instance_id, item_id),
                    lambda: self._list_provider_podcast(item_id, provider),
                    item_type=PodcastEpisode,
                )
        except MediaNotFoundError:
            await self._mark_source_available(library_podcast, provider.instance_id, item_id, False)
            raise
        await self._mark_source_available(library_podcast, provider.instance_id, item_id, True)
        # the progress the user made, as Music Assistant recorded it, is filled in on every
        # request where it wins over what the provider reports, as it changes while listening
        await self._set_resume_positions(episodes, provider.instance_id)
        if fully_played is not None:
            episodes = [x for x in episodes if bool(x.fully_played) is fully_played]
        if exclude_item_id is not None:
            episodes = [x for x in episodes if x.item_id != exclude_item_id]
        return apply_listing(
            episodes,
            ListingType.PODCAST_EPISODES,
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def iter_episodes(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
    ) -> AsyncGenerator[PodcastEpisode]:
        """
        Yield all episodes of a podcast as its provider lists them, with the user's progress.

        :param item_id: The podcast id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        """
        strict = provider_instance_id_or_domain == "library"
        library_podcast, item_id, provider_instance_id_or_domain = await self._podcast_source(
            item_id, provider_instance_id_or_domain
        )
        listed = False
        try:
            # podcast episodes are not stored in the db/library
            # so we always need to fetch them from the provider
            async for episode in self._get_provider_podcast_episodes(
                item_id, provider_instance_id_or_domain, strict=strict
            ):
                if not listed:
                    listed = True
                    await self._mark_source_available(
                        library_podcast, provider_instance_id_or_domain, item_id, True
                    )
                yield episode
        except MediaNotFoundError:
            # a failure part way does not mean the provider lost the podcast
            if not listed:
                await self._mark_source_available(
                    library_podcast, provider_instance_id_or_domain, item_id, False
                )
            raise

    async def mark_older_episodes_played(
        self, item_id: str, provider_instance_id_or_domain: str, episode_id: str
    ) -> int:
        """
        Mark all episodes older than the given one as played, and return how many that were.

        :param item_id: The podcast id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param episode_id: The id of the episode on the provider, which itself is left as it is.
        :raises MediaNotFoundError: When the podcast does not list the episode.
        """
        episodes = await self.episodes(item_id, provider_instance_id_or_domain, limit=0)
        position = next((x.position for x in episodes if x.item_id == episode_id), None)
        if position is None:
            raise MediaNotFoundError(f"Episode {episode_id} not found in podcast {item_id}")
        # the newest episode has the highest position; episodes without one share position 0,
        # so none of them counts as older than another
        older: list[MediaItemType | ItemMapping] = [
            x for x in episodes if x.position < position and not x.fully_played
        ]
        await self.mass.music.mark_items_played(older)
        return len(older)

    async def episode(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
    ) -> PodcastEpisode:
        """Return single podcast episode by the given provider podcast id."""
        prov = self.mass.music.resolve_visible_provider(provider_instance_id_or_domain)
        if not isinstance(prov, MusicProvider):
            raise ProviderUnavailableError("Provider not found")
        episode = await prov.get_podcast_episode(item_id)
        await self.restore_resume_position(episode, prov.instance_id)
        await self._restore_probed_duration(episode)
        return episode

    async def episode_transcript(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
    ) -> tuple[str | None, list[MediaItemTranscriptCue] | None]:
        """
        Return a podcast episode's transcript as (readable text, timed cues).

        Returns (None, None) when no transcript is available for the episode.

        :param item_id: The provider episode id.
        :param provider_instance_id_or_domain: Provider the episode belongs to.
        """
        prov = self.mass.music.resolve_visible_provider(provider_instance_id_or_domain)
        if not isinstance(prov, MusicProvider):
            raise ProviderUnavailableError("Provider not found")
        return await prov.get_podcast_episode_transcript(item_id)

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
    ) -> list[Podcast]:
        """
        Return the versions of a podcast on all providers, searched, sorted and paged.

        :param item_id: The podcast id on the provider, or its library id.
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
        self, db_podcast: Podcast, provider: MusicProvider, strict: bool = True
    ) -> list[ProviderMapping]:
        """
        Try to find match on (streaming) provider for the provided (database) podcast.

        This is used to link objects of different providers/qualities together.
        """
        self.logger.debug(
            "Trying to match podcast %s on provider %s",
            db_podcast.name,
            provider.name,
        )
        matches: list[ProviderMapping] = []
        search_str = db_podcast.name
        search_result = await self.search(
            search_str, provider.instance_id, limit=MATCH_SEARCH_LIMIT
        )
        for search_result_item in search_result:
            if not search_result_item.available:
                continue
            if not compare_media_item(db_podcast, search_result_item, strict=strict):
                continue
            # we must fetch the full podcast version, search results can be simplified objects
            prov_podcast = await self.get_provider_item(
                search_result_item.item_id,
                search_result_item.provider,
                fallback=search_result_item,
            )
            if compare_podcast(db_podcast, prov_podcast, strict=strict):
                # exact match
                matches.extend(prov_podcast.provider_mappings)
        if not matches:
            self.logger.debug(
                "Could not find match for Podcast %s on provider %s",
                db_podcast.name,
                provider.name,
            )
        return matches

    async def match_providers(self, db_podcast: Podcast) -> None:
        """
        Try to find match on all (streaming) providers for the provided (database) podcast.

        This is used to link objects of different providers/qualities together.
        """
        if db_podcast.provider != "library":
            return  # Matching only supported for database items

        # try to find match on all providers
        cur_provider_domains = {x.provider_domain for x in db_podcast.provider_mappings}
        for provider in self.mass.music.providers:
            if provider.domain in cur_provider_domains:
                continue
            if ProviderFeature.SEARCH not in provider.supported_features:
                continue
            if MediaType.PODCAST not in provider.supported_media_types:
                continue
            if not provider.is_streaming_provider:
                # matching on unique providers is pointless as they push (all) their content to MA
                continue
            if match := await self.match_provider(db_podcast, provider):
                # 100% match, we update the db with the additional provider mapping(s)
                await self.add_provider_mappings(db_podcast.item_id, match)
                cur_provider_domains.add(provider.domain)

    async def restore_resume_position(
        self, episode: PodcastEpisode, provider_instance_id: str
    ) -> None:
        """
        Fill in the current user's resume position and played state for a single episode.

        :param episode: The episode to enrich with resume info.
        :param provider_instance_id: The provider instance the episode belongs to.
        """
        user: User | None = None
        if session_user := get_current_user():
            user = session_user
        elif provider_user := await self.mass.music._get_user_for_provider(
            provider_mappings_or_instance_id=provider_instance_id
        ):
            user = provider_user
        match: dict[str, Any] = {
            "provider": provider_instance_id,
            "media_type": MediaType.PODCAST_EPISODE,
            "item_id": episode.item_id,
        }
        if user is not None:
            match["userid"] = user.user_id
        # without a userid filter several users can hold a row, the newest one wins
        rows = await self.mass.music.database.get_rows(
            DB_TABLE_MEDIA_PROGRESS, match=match, order_by="timestamp DESC", limit=1
        )
        self._apply_resume_row(episode, rows[0] if rows else None)

    @staticmethod
    def episode_count_to_store(
        stored: int, provided: int | None, provider_mappings: Iterable[ProviderMapping]
    ) -> int:
        """
        Return the episode count to store for a library podcast.

        :param stored: The episode count the library holds now, 0 when unknown.
        :param provided: The episode count a music service gives, None or 0 when unknown.
        :param provider_mappings: The podcast's provider mappings.
        """
        if not provided:
            return stored
        # services count a podcast's episodes their own way: the highest count wins, so the
        # number does not flip between them; accounts on one service count as one
        if len({mapping.provider_domain for mapping in provider_mappings}) <= 1:
            return provided
        return max(stored, provided)

    async def _assemble_versions(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> Listing[Podcast]:
        """Return all versions of a podcast we can find on all providers."""
        podcast = await self.get_provider_item(item_id, provider_instance_id_or_domain)
        search_query = podcast.name

        async def _find_versions(provider: MusicProvider) -> list[Podcast]:
            return [
                prov_item
                for prov_item in await self.search(search_query, provider.instance_id)
                if loose_compare_strings(podcast.name, prov_item.name)
                # make sure that the 'base' version is NOT included
                and not podcast.provider_mappings.intersection(prov_item.provider_mappings)
            ]

        return await self._gather_provider_versions(_find_versions)

    async def _add_library_item(self, item: Podcast, overwrite_existing: bool = False) -> int:
        """Add a new record to the database."""
        db_id = await self.mass.music.database.insert(
            self.db_table,
            {
                "name": item.name,
                "sort_name": item.sort_name,
                "version": item.version,
                "metadata": serialize_to_json(item.metadata),
                "publisher": item.publisher,
                "total_episodes": item.total_episodes or 0,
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
        return db_id

    async def _update_library_item(
        self, item_id: str | int, update: Podcast, overwrite: bool = False
    ) -> None:
        """Update existing record in the database."""
        db_id = int(item_id)  # ensure integer
        cur_item = await self.get_library_item(db_id)
        metadata = update.metadata if overwrite else cur_item.metadata.update(update.metadata)
        if not overwrite and update.metadata.images is not None:
            # podcasts have no image picker, so keep the cover in sync with the
            # provider instead of accumulating merged entries
            metadata.images = update.metadata.images
        cur_item.external_ids.update(update.external_ids)
        name = update.name if overwrite else cur_item.name
        sort_name = update.sort_name if overwrite else cur_item.sort_name or update.sort_name
        provider_mappings = (
            update.provider_mappings
            if overwrite
            else {*update.provider_mappings, *cur_item.provider_mappings}
        )
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {
                "name": name,
                "sort_name": sort_name,
                "version": update.version if overwrite else cur_item.version or update.version,
                "metadata": serialize_to_json(metadata),
                "publisher": cur_item.publisher or update.publisher,
                "total_episodes": self.episode_count_to_store(
                    cur_item.total_episodes or 0,
                    update.total_episodes,
                    provider_mappings,
                ),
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
        await self.set_provider_mappings(db_id, provider_mappings, overwrite)
        self.logger.debug("updated %s in database: (id %s)", update.name, db_id)

    async def _podcast_source(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> tuple[Podcast | None, str, str]:
        """
        Return the library podcast asked for, the podcast id on its provider and that provider.

        The library podcast is None when the podcast is asked for by its provider id.

        :param item_id: The podcast id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :raises MediaNotFoundError: The podcast is not in the library, or the caller may use
            none of its providers.
        """
        library_podcast: Podcast | None = None
        # always check if we have a library item for this podcast (on the user's sources)
        if provider_instance_id_or_domain == "library":
            library_podcast = await self.get_visible_library_item_by_prov_id(item_id, "library")
            if not library_podcast:
                raise MediaNotFoundError(f"Podcast {item_id} not found in library")
            provider_instance_id_or_domain, item_id = self._select_provider_id(library_podcast)
        return library_podcast, item_id, provider_instance_id_or_domain

    async def _mark_source_available(
        self,
        library_podcast: Podcast | None,
        provider_instance_id: str,
        item_id: str,
        available: bool,
    ) -> None:
        """Mark the library podcast's mapping to the given provider id (un)available."""
        if library_podcast is None:
            return
        for mapping in library_podcast.provider_mappings:
            if (mapping.provider_instance, mapping.item_id) != (provider_instance_id, item_id):
                continue
            if available:
                await self.mass.music.mark_provider_mapping_available(library_podcast, mapping)
            else:
                await self.mass.music.mark_provider_mapping_unavailable(library_podcast, mapping)

    async def _get_provider_podcast_episodes(
        self, item_id: str, provider_instance_id_or_domain: str, strict: bool = False
    ) -> AsyncGenerator[PodcastEpisode]:
        """Return podcast episodes for the given provider podcast id."""
        prov = self.mass.music.resolve_visible_provider(provider_instance_id_or_domain, strict)
        if not isinstance(prov, MusicProvider):
            return

        # fetched in one query on first use instead of one per episode: a podcast can have
        # thousands of them
        resume_rows: dict[str, Mapping[str, Any]] | None = None

        # grab the episodes from the provider. Providers cache their own listing, so resume
        # info is applied here to keep per-user progress out of those caches
        async for item in prov.get_podcast_episodes(item_id):
            if resume_rows is None:
                resume_rows = await self._get_resume_rows(prov.instance_id)
            self._apply_resume_row(item, resume_rows.get(item.item_id))
            await self._restore_probed_duration(item)
            yield item
            await asyncio.sleep(0)  # yield to eventloop

    async def _list_provider_podcast(
        self, item_id: str, provider: MusicProvider
    ) -> Listing[PodcastEpisode]:
        """
        Return the episodes of a podcast, as far as its provider delivers them.

        The episodes carry the resume info their provider reports, none from the playlog. A
        provider failing part way leaves the listing incomplete; failing at once is raised.

        :param item_id: The podcast id on the provider.
        :param provider: The provider of the podcast.
        """
        episodes: list[PodcastEpisode] = []
        try:
            async for episode in provider.get_podcast_episodes(item_id):
                await self._restore_probed_duration(episode)
                episodes.append(episode)
                await asyncio.sleep(0)  # yield to eventloop
        except PROVIDER_FETCH_ERRORS as err:
            if not episodes:
                raise
            self.logger.log(
                provider_fetch_log_level(err),
                "Unable to fetch all episodes of podcast %s from provider %s: %s",
                item_id,
                provider.instance_id,
                err,
            )
            return Listing(episodes, complete=False)
        return Listing(episodes)

    async def _set_resume_positions(
        self, episodes: Sequence[PodcastEpisode], provider_instance_id: str
    ) -> None:
        """Fill in the current user's resume info, where it wins over what the provider reports."""
        if not episodes:
            return
        resume_rows = await self._get_resume_rows(provider_instance_id)
        for episode in episodes:
            self._apply_resume_row(episode, resume_rows.get(episode.item_id))

    async def _get_resume_rows(self, provider_instance_id: str) -> dict[str, Mapping[str, Any]]:
        """
        Return the playlog rows of a provider's episodes, by episode id.

        The rows are the current user's; without a user, the newest row of each episode.

        :param provider_instance_id: The provider instance the episodes belong to.
        """
        # Get user who initiated the query. Querying the userid as well is most useful
        # in a multi-user environment where a single instance provider is used.
        user: User | None = None
        if session_user := get_current_user():
            # this is the active session user that triggered the action
            user = session_user
        elif provider_user := await self.mass.music._get_user_for_provider(
            provider_mappings_or_instance_id=provider_instance_id
        ):
            # based on configured provider filter we can try to find a user
            user = provider_user
        match: dict[str, Any] = {
            "provider": provider_instance_id,
            "media_type": MediaType.PODCAST_EPISODE,
        }
        if user is not None:
            match["userid"] = user.user_id
        # limit=0 lifts get_rows' 500 row default, which combined with the ascending sort
        # would drop the newest rows - the part-played episodes this lookup is for. That
        # sort also picks the newest row per item_id in the map below, where without a
        # userid filter several users can hold one
        rows = await self.mass.music.database.get_rows(
            DB_TABLE_MEDIA_PROGRESS, match=match, order_by="timestamp", limit=0
        )
        return {row["item_id"]: row for row in rows}

    @staticmethod
    def _apply_resume_row(episode: PodcastEpisode, row: Mapping[str, Any] | None) -> None:
        """Fill in the resume info a playlog row holds, when it wins over the provider's."""
        if row is None:
            return
        playlog_point = ResumePoint.from_playlog_row(row)
        if select_resume_point(ResumePoint.from_item(episode), playlog_point) is not playlog_point:
            return
        episode.fully_played = playlog_point.fully_played
        episode.resume_position_ms = playlog_point.position_ms
        episode.resume_position_timestamp = playlog_point.timestamp

    async def _restore_probed_duration(self, episode: PodcastEpisode) -> None:
        """
        Fill in the duration determined during an earlier playback, for feeds that omit it.

        :param episode: The episode to fill the duration of, left untouched when it has one.
        """
        if episode.duration or not (uri := episode.uri):
            return
        if probed_duration := await get_probed_duration(self.mass, uri):
            episode.duration = probed_duration

    def _parse_summary_row(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> PodcastSummary:
        """Parse a raw summary db row into a PodcastSummary object."""
        item = cast("PodcastSummary", super()._parse_summary_row(db_row, hidden_sources))
        item.version = db_row["version"] or ""
        item.publisher = db_row["publisher"]
        item.total_episodes = db_row["total_episodes"]
        return item

    async def _sync_details_query_parts(
        self, provider_mappings: Iterable[ProviderMapping]
    ) -> tuple[str, str, dict[str, Any]]:
        """Return extra (columns, joins, params) for the podcasts sync-details query."""
        return (
            f", json_extract({DB_TABLE_PODCASTS}.metadata, '$.genres') AS genres"
            f", {DB_TABLE_PODCASTS}.total_episodes",
            "",
            {},
        )

    def _parse_sync_details_row(self, db_row: Mapping[str, Any]) -> PodcastSyncDetails:
        """Parse a raw sync-details db row into a PodcastSyncDetails object."""
        return PodcastSyncDetails(
            item_id=db_row["item_id"],
            date_added=datetime.fromtimestamp(db_row["timestamp_added"], tz=UTC),
            provider_mappings=self._parse_sync_details_mappings(db_row),
            images=self._parse_sync_details_images(db_row),
            rating=db_row["rating"],
            genres=set(json_loads(db_row["genres"])) if db_row["genres"] else set(),
            total_episodes=db_row["total_episodes"] or 0,
        )
