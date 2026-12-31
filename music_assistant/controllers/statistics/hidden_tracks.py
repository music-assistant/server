"""Commands for hiding and un-hiding tracks from a user's statistics."""

from __future__ import annotations

from dataclasses import dataclass

from mashumaro.mixins.orjson import DataClassORJSONMixin
from music_assistant_models.auth import Scope
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import AuthenticationRequired
from music_assistant_models.media_items import ItemMapping
from music_assistant_models.media_items.metadata import MediaItemImage

from music_assistant.constants import (
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_STATISTICS_HIDDEN_TRACKS,
)
from music_assistant.controllers.cache import forget_cached
from music_assistant.controllers.statistics.base import _StatisticsBase
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.api import api_command
from music_assistant.helpers.json import json_dumps, json_loads


@dataclass(kw_only=True)
class HiddenTrack(DataClassORJSONMixin):
    """A hidden-tracks list entry."""

    item: ItemMapping
    hidden_at: str  # ISO 8601 datetime string from the database


class HiddenTracksMixin(_StatisticsBase):
    """Commands for hiding and un-hiding tracks from a user's statistics."""

    @api_command("statistics/hide_track", required_scope=Scope.LIBRARY_WRITE)
    async def hide_track(
        self,
        item_id: str,
        provider: str,
        name: str,
        image: MediaItemImage | None = None,
    ) -> None:
        """
        Hide a track from the current user's statistics.

        :param item_id: The item ID of the track to hide.
        :param provider: The provider of the track (e.g. 'library' or a provider instance id).
        :param name: Display name of the track, stored so the hidden list can show it later.
        :param image: Optional image for the track.
        :raises AuthenticationRequired: If no user is authenticated.
        :raises InvalidDataError: If the media type is not supported.
        """
        current_user = get_current_user()
        if current_user is None:
            raise AuthenticationRequired("Not authenticated")

        resolved_provider, resolved_item_id = await self._resolve_track_identity(item_id, provider)

        image_json = json_dumps(image.to_dict()) if image else None
        await self.mass.music.database.insert_or_replace(
            DB_TABLE_STATISTICS_HIDDEN_TRACKS,
            {
                "user_id": current_user.user_id,
                "media_type": MediaType.TRACK.value,
                "provider": resolved_provider,
                "item_id": resolved_item_id,
                "name": name,
                "image": image_json,
            },
        )
        await forget_cached(self._get_seasonal_wrap, current_user.user_id)  # type: ignore[attr-defined]

    @api_command("statistics/show_track", required_scope=Scope.LIBRARY_WRITE)
    async def show_track(
        self,
        item_id: str,
        provider: str,
    ) -> None:
        """
        Remove a track from the current user's hidden-tracks list.

        :param item_id: The item ID of the track.
        :param provider: The provider of the track.
        :raises AuthenticationRequired: If no user is authenticated.
        """
        current_user = get_current_user()
        if current_user is None:
            raise AuthenticationRequired("Not authenticated")

        resolved_provider, resolved_item_id = await self._resolve_track_identity(item_id, provider)

        await self.mass.music.database.delete(
            DB_TABLE_STATISTICS_HIDDEN_TRACKS,
            {
                "user_id": current_user.user_id,
                "media_type": MediaType.TRACK.value,
                "provider": resolved_provider,
                "item_id": resolved_item_id,
            },
        )
        # The track may have been hidden under a different identity than it was resolved to
        # (e.g. hidden via service ID before being added to the library, then shown via
        # library ID after the add). Delete the original identity too so the track is
        # always un-hideable regardless of which reference the caller passes in.
        if (resolved_provider, resolved_item_id) != (provider, item_id):
            await self.mass.music.database.delete(
                DB_TABLE_STATISTICS_HIDDEN_TRACKS,
                {
                    "user_id": current_user.user_id,
                    "media_type": MediaType.TRACK.value,
                    "provider": provider,
                    "item_id": item_id,
                },
            )
        # Purge any service-identity entries stored before the track was added to the library.
        # Runs whenever the caller's reference resolves to a library item, so showing via
        # service-B also clears a service-A entry hidden before the library mapping existed.
        if resolved_provider == "library":
            await self.mass.music.database.execute_write(
                f"DELETE FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS} "
                "WHERE user_id = :user_id AND media_type = :media_type "
                "AND provider != 'library' "
                f"AND EXISTS ("
                f"  SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
                f"  WHERE pm.media_type = :media_type "
                f"  AND pm.item_id = CAST(:library_id AS INTEGER) "
                f"  AND pm.provider_item_id = {DB_TABLE_STATISTICS_HIDDEN_TRACKS}.item_id "
                f"  AND (pm.provider_instance = {DB_TABLE_STATISTICS_HIDDEN_TRACKS}.provider "
                f"       OR pm.provider_domain = {DB_TABLE_STATISTICS_HIDDEN_TRACKS}.provider)"
                ")",
                {
                    "user_id": current_user.user_id,
                    "media_type": MediaType.TRACK.value,
                    "library_id": resolved_item_id,
                },
            )
        await forget_cached(self._get_seasonal_wrap, current_user.user_id)  # type: ignore[attr-defined]

    @api_command("statistics/list_hidden_tracks", required_scope=Scope.LIBRARY_WRITE)
    async def list_hidden_tracks(self) -> list[HiddenTrack]:
        """
        List the tracks the current user has hidden from their statistics.

        :raises AuthenticationRequired: If no user is authenticated.
        """
        current_user = get_current_user()
        if current_user is None:
            raise AuthenticationRequired("Not authenticated")

        rows = await self.mass.music.database.get_rows(
            DB_TABLE_STATISTICS_HIDDEN_TRACKS,
            {
                "user_id": current_user.user_id,
                "media_type": MediaType.TRACK.value,
            },
            limit=0,
        )
        items: list[ItemMapping] = []
        hidden_at_map: dict[tuple[str, str], str] = {}
        for row in rows:
            image = None
            if row["image"] and (image_dict := json_loads(row["image"])):
                image = MediaItemImage.from_dict(image_dict)
            mapping = ItemMapping(
                item_id=row["item_id"],
                provider=row["provider"],
                media_type=MediaType.TRACK,
                name=row["name"],
                image=image,
            )
            items.append(mapping)
            hidden_at_map[(row["provider"], row["item_id"])] = row["hidden_at"] or ""
        await self._refresh_item_references(items)
        return [
            HiddenTrack(item=mapping, hidden_at=hidden_at_map[(mapping.provider, mapping.item_id)])
            for mapping in items
        ]

    async def _resolve_track_identity(self, item_id: str, provider: str) -> tuple[str, str]:
        """
        Resolve a track reference to its library identity when available.

        :param item_id: The item ID of the track.
        :param provider: The provider of the track.
        :return: (resolved_provider, resolved_item_id) — library id when in the library.
        """
        if provider == "library":
            return provider, item_id

        library_item = await self.mass.music.tracks.get_library_item_by_prov_id(item_id, provider)
        if library_item is not None:
            return "library", library_item.item_id
        return provider, item_id
