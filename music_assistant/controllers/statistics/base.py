"""Shared state, validation and library/timezone helpers for statistics."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from music_assistant_models.auth import Scope
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    UserNotFoundError,
)
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import Genre

from music_assistant.constants import DB_TABLE_PROVIDER_MAPPINGS
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_scope,
)
from music_assistant.controllers.webserver.helpers.auth_providers import normalize_username
from music_assistant.helpers.datetime import get_timezone
from music_assistant.models.core_controller import CoreController

if TYPE_CHECKING:
    from music_assistant_models.media_items import ItemMapping

MAX_STATISTICS_RESULT_LIMIT = 500
# End of the rolling periods, which also count plays stamped after now (clock skew)
OPEN_END_TIMESTAMP = math.inf


def validate_statistics_limit(limit: int) -> int:
    """Validate and cap the number of statistics results."""
    if limit < 1:
        raise InvalidDataError("Statistics limit must be at least 1")
    return min(limit, MAX_STATISTICS_RESULT_LIMIT)


def genre_name_key(row: Mapping[str, Any]) -> str:
    """
    Return the translation key of a genre's name, the one the library shows the genre with.

    :param row: The item_id, name, translation_key and content_type of the genre.
    """
    content_type = row["content_type"]
    return Genre(
        item_id=str(row["item_id"]),
        provider="library",
        name=row["name"],
        provider_mappings=set(),
        translation_key=row["translation_key"],
        content_type=MediaType(content_type) if content_type else None,
    ).name_translation_key


class _StatisticsBase(CoreController):
    """Shared state and helpers for statistics logic mixins."""

    domain: str = "statistics"

    async def _get_statistics_user_ids(self, users: list[str] | None, all_users: bool) -> list[str]:
        current_user = get_current_user()
        if current_user is None:
            return []
        if users is None and not all_users:
            return [current_user.user_id]
        users = users or []
        # checked before any lookup, so a member can not probe which usernames exist
        if not has_scope(current_user, Scope.USERS_IMPERSONATE):
            if all_users or any(
                user != current_user.user_id and normalize_username(user) != current_user.username
                for user in users
            ):
                raise InsufficientPermissions(
                    "The users.impersonate scope is required for statistics of other users."
                )
            return [current_user.user_id] if users else []
        auth = self.mass.webserver.auth
        if all_users:
            return [user.user_id for user in await auth.list_users()]
        user_ids = []
        for user in users:
            # disabled users keep their play history, and auth/users lists them too
            resolved = await auth.get_user(
                user, include_disabled=True
            ) or await auth.get_user_by_username(user, include_disabled=True)
            if resolved is None:
                raise UserNotFoundError(
                    f"A user with user id or name {user} is not available.",
                    translation_args=[user],
                )
            user_ids.append(resolved.user_id)
        return user_ids

    async def _refresh_item_references(self, items: list[ItemMapping]) -> None:
        """Set current availability on historical item references and fill in missing artwork."""
        library_items: dict[MediaType, list[ItemMapping]] = {}
        provider_items: dict[MediaType, list[ItemMapping]] = {}
        for item in items:
            if item.provider == "library":
                item.available = False
                library_items.setdefault(item.media_type, []).append(item)
            else:
                provider_items.setdefault(item.media_type, []).append(item)

        # History outlives library records; resolve each media type in one batch rather
        # than dropping deleted items or doing one lookup per historical play.
        for media_type, references in library_items.items():
            if media_type not in (
                MediaType.ARTIST,
                MediaType.ALBUM,
                MediaType.TRACK,
                MediaType.PLAYLIST,
                MediaType.RADIO,
                MediaType.AUDIOBOOK,
                MediaType.PODCAST,
                MediaType.GENRE,
            ):
                continue
            controller = self.mass.music.get_controller(media_type)
            item_ids = sorted({item.item_id for item in references})
            params = {f"item_id_{index}": item_id for index, item_id in enumerate(item_ids)}
            placeholders = ", ".join(f":{key}" for key in params)
            current_items = await controller.get_library_items_by_query(
                extra_query_parts=[f"WHERE {controller.db_table}.item_id IN ({placeholders})"],
                extra_query_params=params,
                limit=0,
                in_library_only=False,
            )
            current_items_by_id = {current.item_id: current for current in current_items}
            for item in references:
                if (current := current_items_by_id.get(item.item_id)) is None:
                    continue
                item.available = current.available
                # a stored reference can lack artwork, like the artist credits of a library track
                if item.image is None:
                    item.image = current.image

        for media_type, references in provider_items.items():
            available_providers = get_global_cache_value("available_providers") or set()
            provider_item_ids = sorted({item.item_id for item in references})
            provider_params: dict[str, str] = {"media_type": media_type.value}
            provider_placeholders: list[str] = []
            for index, item_id in enumerate(provider_item_ids):
                key = f"provider_item_id_{index}"
                provider_params[key] = item_id
                provider_placeholders.append(f":{key}")
            mappings = await self.mass.music.database.get_rows_from_query(
                f"SELECT provider_item_id, provider_instance, provider_domain, available "
                f"FROM {DB_TABLE_PROVIDER_MAPPINGS} "
                f"WHERE media_type = :media_type "
                f"AND provider_item_id IN ({', '.join(provider_placeholders)}) "
                "ORDER BY provider_item_id, item_id, provider_instance",
                provider_params,
                limit=0,
            )
            mappings_by_item: dict[str, list[Mapping[str, Any]]] = {}
            for mapping in mappings:
                mappings_by_item.setdefault(mapping["provider_item_id"], []).append(mapping)
            for item in references:
                item_mappings = mappings_by_item.get(item.item_id, [])
                instance_mapping = next(
                    (
                        entry
                        for entry in item_mappings
                        if entry["provider_instance"] == item.provider
                    ),
                    None,
                )
                if instance_mapping is not None:
                    item.available = item.available and bool(instance_mapping["available"])
                    continue
                domain_mappings = [
                    entry for entry in item_mappings if entry["provider_domain"] == item.provider
                ]
                if domain_mappings:
                    item.available = item.available and any(
                        bool(mapping["available"])
                        and mapping["provider_instance"] in available_providers
                        for mapping in domain_mappings
                    )

    def _get_period_cutoff(self, period: str, timezone: str = "UTC") -> float:
        """
        Get the cutoff timestamp for a time period.

        :param period: Time period string ('today', 'week', 'month', 'year', 'all_time').
        :param timezone: IANA timezone for calendar boundaries; defaults to UTC.
        :return: Unix timestamp for the start of the period.
        """
        zone = get_timezone(timezone)
        now = time.time()

        if period == "today":
            # A clock rollback can repeat midnight; the day starts at its first
            # occurrence, even when the current local time is in the second one.
            return (
                datetime.fromtimestamp(now, UTC)
                .astimezone(zone)
                .replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
                .timestamp()
            )
        if period == "week":
            # 7 days ago
            return now - (7 * 86400)
        if period == "month":
            # 30 days ago
            return now - (30 * 86400)
        if period == "year":
            # 365 days ago
            return now - (365 * 86400)
        if period == "all_time":
            # Beginning of time (0)
            return 0.0
        raise InvalidDataError("period must be today, week, month, year, or all_time")
