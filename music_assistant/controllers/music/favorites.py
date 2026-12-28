"""
Per-user favorites store for the Music controller.

Every user has their own like, dislike or nothing on a library item, stored as one row per
user in the favorites table. A row with favorite 1 is a like, 0 a dislike and NULL a state
that was explicitly cleared; no row at all means the user never expressed anything. The same
row carries the user's own star rating (0.5-5.0 in half-star steps, NULL when they have
none, in which case the rating the source holds for the item applies). The
NULL row is what keeps a provider sync, which only ever fills in what it has not seen
before, from re-liking something the user removed or from overriding a dislike. Only a state
that changed at its source, such as the rating in a file or a like on a track new in the library
of a service whose library tracks are its likes, replaces what the user has.

This store owns every statement on that table; reading a user's own state into the media
items themselves happens in the listing queries of the media controllers.
"""

from __future__ import annotations

import builtins
import time
from typing import TYPE_CHECKING

from music_assistant_models.auth import UserRole
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import MediaItem

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_FAVORITES,
    DB_TABLE_PROVIDER_MAPPINGS,
)
from music_assistant.helpers.provider_access import (
    access_allows,
    music_sources_access,
    source_access,
)
from music_assistant.helpers.rating import normalize_rating
from music_assistant.helpers.util import parse_optional_bool

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ProviderAccess
    from music_assistant_models.media_items import ItemMapping, Track

    from music_assistant import MusicAssistant

# user id the library migration parks every favorite under: whose like it becomes depends on
# the owners of the music sources and on the users, both only known once the webserver is up
PENDING_USER_ID = "__pending__"
# how long a resolved user list serves the reports of one library sync
USERS_TTL = 30
# the (media type, library id) pairs of a user's disliked tracks, albums and artists, and the
# (media type, provider instance, item id) keys those items are known by, so an item straight
# from a music source is recognized too
type DislikedTrackKeys = tuple[set[tuple[MediaType, int]], set[tuple[MediaType, str, str]]]


class FavoritesStore:
    """Stores the per-user like/dislike state of library items."""

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the favorites store."""
        self.mass = mass
        self._users: tuple[float, list[User]] | None = None

    async def set(
        self,
        media_type: MediaType,
        item_id: int,
        favorite: bool | None,
        user_ids: list[str],
    ) -> None:
        """
        Store the state of the given users on a library item.

        :param media_type: Media type of the library item.
        :param item_id: Library (database) id of the item.
        :param favorite: True to like, False to dislike, None to clear the state.
        :param user_ids: The users whose state is stored.
        """
        timestamp = int(time.time())
        # the upsert overwrites every given column, so carry the stored rating
        # along: liking or disliking must never clear a user's stars
        existing = await self.mass.music.database.get_rows_from_query(
            f"SELECT user_id, rating FROM {DB_TABLE_FAVORITES} "
            "WHERE media_type = :media_type AND item_id = :item_id AND user_id IN :user_ids",
            {"media_type": media_type.value, "item_id": item_id, "user_ids": user_ids},
            limit=0,
        )
        ratings = {row["user_id"]: row["rating"] for row in existing}
        await self.mass.music.database.upsert_many(
            DB_TABLE_FAVORITES,
            [
                {
                    "user_id": user_id,
                    "media_type": media_type.value,
                    "item_id": item_id,
                    "favorite": favorite,
                    "rating": ratings.get(user_id),
                    "timestamp": timestamp,
                }
                for user_id in user_ids
            ],
        )

    async def set_rating(
        self,
        media_type: MediaType,
        item_id: int,
        rating: float | None,
        user_ids: list[str],
    ) -> None:
        """
        Store the star rating of the given users on a library item.

        :param media_type: Media type of the library item.
        :param item_id: Library (database) id of the item.
        :param rating: The rating in stars; rounded to half-star steps here,
            or None to clear the user's own rating.
        :param user_ids: The users whose rating is stored.
        """
        rating = normalize_rating(rating)
        await self.mass.music.database.upsert_many(
            DB_TABLE_FAVORITES,
            [
                {
                    "user_id": user_id,
                    "media_type": media_type.value,
                    "item_id": item_id,
                    "rating": rating,
                }
                for user_id in user_ids
            ],
        )

    async def record_from_provider(
        self,
        provider_instance_id: str,
        media_type: MediaType,
        item_id: int,
        favorite: bool,
    ) -> None:
        """
        Record the state a music source reports for a library item.

        The state goes to the owner of the source, or to every user the source serves when
        it has no owner. It only fills in a state for a user who never expressed one, so a
        choice the user made (including clearing a like) is never overridden.

        :param provider_instance_id: The music source reporting the state.
        :param media_type: Media type of the library item.
        :param item_id: Library (database) id of the item.
        :param favorite: True for a like, False for a dislike.
        """
        if not (user_ids := await self.user_ids_of_source(provider_instance_id)):
            return
        timestamp = int(time.time())
        rows = ", ".join(
            f"(:user_{idx}, :media_type, :item_id, :favorite, :timestamp)"
            for idx in range(len(user_ids))
        )
        await self.mass.music.database.execute_write(
            f"INSERT OR IGNORE INTO {DB_TABLE_FAVORITES}"
            f"(user_id, media_type, item_id, favorite, timestamp) VALUES {rows}",
            {
                "media_type": media_type.value,
                "item_id": item_id,
                "favorite": favorite,
                "timestamp": timestamp,
                **{f"user_{idx}": user_id for idx, user_id in enumerate(user_ids)},
            },
        )

    async def replace_from_provider(
        self,
        provider_instance_id: str,
        media_type: MediaType,
        item_id: int,
        favorite: bool | None,
    ) -> None:
        """
        Replace the state on a library item with what a music source reports now.

        The state goes to the same users as with :meth:`record_from_provider`, but also
        replaces a choice they made themselves. Only for a state that changed at the source.

        :param provider_instance_id: The music source reporting the state.
        :param media_type: Media type of the library item.
        :param item_id: Library (database) id of the item.
        :param favorite: True for a like, False for a dislike, None to clear the state.
        """
        user_ids = await self.user_ids_of_source(provider_instance_id)
        if favorite is None:
            # a user without a state has nothing to clear, and a cleared state would keep
            # another source from filling one in
            rows = await self.mass.music.database.get_rows(
                DB_TABLE_FAVORITES, {"media_type": media_type.value, "item_id": item_id}, limit=0
            )
            holders = {row["user_id"] for row in rows if row["favorite"] is not None}
            user_ids = [user_id for user_id in user_ids if user_id in holders]
        await self.set(media_type, item_id, favorite, user_ids)

    async def disliked_track_keys(self, user_id: str) -> DislikedTrackKeys:
        """
        Return the tracks, albums and artists the given user disliked, in one query.

        The tracks of a disliked album are included as disliked tracks.

        The library ids identify them as library items, the (instance, item id) pairs
        recognize the same item when it arrives straight from a music source. Feed the result
        to :func:`filter_disliked`.

        :param user_id: The user whose dislikes are returned.
        """
        item_ids: set[tuple[MediaType, int]] = set()
        provider_keys: set[tuple[MediaType, str, str]] = set()
        # every track of a disliked album counts as disliked itself: a library track on more
        # than one album only carries one of them
        query = (
            "WITH disliked(media_type, item_id) AS ("
            f"SELECT media_type, item_id FROM {DB_TABLE_FAVORITES} "
            "WHERE user_id = :user_id AND favorite = 0 "
            "AND media_type IN (:track, :album, :artist) "
            "UNION "
            f"SELECT :track, at.track_id FROM {DB_TABLE_FAVORITES} f "
            f"JOIN {DB_TABLE_ALBUM_TRACKS} at ON at.album_id = f.item_id "
            "WHERE f.user_id = :user_id AND f.favorite = 0 AND f.media_type = :album) "
            # LEFT JOIN: a disliked item without any mapping left still counts by its library id
            "SELECT d.media_type, d.item_id, pm.provider_instance, pm.provider_item_id "
            f"FROM disliked d LEFT JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm "
            "ON pm.media_type = d.media_type AND pm.item_id = d.item_id"
        )
        values = {
            "user_id": user_id,
            "track": MediaType.TRACK.value,
            "album": MediaType.ALBUM.value,
            "artist": MediaType.ARTIST.value,
        }
        for row in await self.mass.music.database.get_rows_from_query(query, values, limit=0):
            media_type = MediaType(row["media_type"])
            item_ids.add((media_type, int(row["item_id"])))
            if row["provider_instance"] and row["provider_item_id"]:
                provider_keys.add((media_type, row["provider_instance"], row["provider_item_id"]))
        return item_ids, provider_keys

    async def disliked_genre_ids(self, user_id: str) -> builtins.set[int]:
        """
        Return the library ids of the genres the given user disliked.

        :param user_id: The user whose disliked genres are returned.
        """
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT item_id FROM {DB_TABLE_FAVORITES} "
            "WHERE user_id = :user_id AND media_type = :genre AND favorite = 0",
            {"user_id": user_id, "genre": MediaType.GENRE.value},
            limit=0,
        )
        return {int(row["item_id"]) for row in rows}

    async def in_disliked_genres(
        self, user_id: str, tracks: Sequence[Track]
    ) -> builtins.set[tuple[str, str]]:
        """
        Return which of the given tracks are in a genre the given user disliked.

        Which genres a track is in follows the genre controller's tracks_in_genres.

        :param user_id: The user whose disliked genres apply.
        :param tracks: The candidate tracks.
        :return: The (provider, item id) of every candidate in a disliked genre.
        """
        return await self.mass.music.genres.tracks_in_genres(
            await self.disliked_genre_ids(user_id), tracks
        )

    async def move_item(self, media_type: MediaType, source_id: int, target_id: int) -> None:
        """
        Move the states of a merged library item onto the item it was merged into.

        A state the target already holds wins.

        :param media_type: Media type of the merged items.
        :param source_id: Library id of the item that is merged away.
        :param target_id: Library id of the item that survives.
        """
        values = {
            "media_type": media_type.value,
            "source_id": source_id,
            "target_id": target_id,
        }
        # copy before delete, so nothing is lost if the two statements are cut apart
        await self.mass.music.database.execute_write(
            f"INSERT OR IGNORE INTO {DB_TABLE_FAVORITES}"
            "(user_id, media_type, item_id, favorite, timestamp) "
            "SELECT user_id, media_type, :target_id, favorite, timestamp "
            f"FROM {DB_TABLE_FAVORITES} "
            "WHERE media_type = :media_type AND item_id = :source_id",
            values,
        )
        await self.remove_item(media_type, source_id)

    async def remove_item(self, media_type: MediaType, item_id: int) -> None:
        """
        Remove every user's state on a library item.

        :param media_type: Media type of the library item.
        :param item_id: Library (database) id of the item.
        """
        await self.mass.music.database.delete(
            DB_TABLE_FAVORITES,
            {"media_type": media_type.value, "item_id": item_id},
        )

    async def clear_likes(self, media_type: MediaType, item_id: int) -> None:
        """
        Remove every user's like on a library item, keeping the dislikes.

        Used when no music source holds the item in its library anymore: the likes came
        from those sources, a dislike is the user's own.

        :param media_type: Media type of the library item.
        :param item_id: Library (database) id of the item.
        """
        await self.mass.music.database.execute_write(
            f"DELETE FROM {DB_TABLE_FAVORITES} "
            "WHERE media_type = :media_type AND item_id = :item_id AND favorite = 1",
            {"media_type": media_type.value, "item_id": item_id},
        )

    async def release_user(self, user_id: str) -> None:
        """
        Drop the states of a user that no longer exists.

        :param user_id: Id of the removed user.
        """
        # a sync in progress must not hand the user anything after this
        self._users = None
        await self.mass.music.database.delete(DB_TABLE_FAVORITES, {"user_id": user_id})

    async def settle_pending(self) -> None:
        """
        Hand the favorites the library migration parked to the users they belong to.

        A favorite goes to the owner of every music source that holds the item in its
        library, or to every user such a source serves when it has no owner. A favorite
        no configured source holds in its library goes to every user.
        """
        if not await self.mass.music.database.get_rows(
            DB_TABLE_FAVORITES, {"user_id": PENDING_USER_ID}, limit=1
        ):
            return
        if not (users := await self.mass.webserver.auth.list_users()):
            # nobody to hand them to yet; leave them parked for a next start
            return
        sources = music_sources_access(self.mass)
        # bound one by one: execute_write has no list parameter support
        configured = {f"source_{idx}": instance_id for idx, instance_id in enumerate(sources)}
        in_library_on = (
            f"SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
            "WHERE pm.media_type = f.media_type AND pm.item_id = f.item_id AND pm.in_library = 1"
        )
        for user in users:
            served_by = [
                name
                for name, instance_id in configured.items()
                if _holds_favorites_for(sources[instance_id], user)
            ]
            # a mapping on a source that is no longer configured counts as one of the whole home
            holders = [f"pm.provider_instance NOT IN ({', '.join(f':{x}' for x in configured)})"]
            if served_by:
                holders.append(f"pm.provider_instance IN ({', '.join(f':{x}' for x in served_by)})")
            holds_for_user = (
                f"EXISTS({in_library_on} AND ({' OR '.join(holders)}))"
                if configured
                else f"EXISTS({in_library_on})"
            )
            await self.mass.music.database.execute_write(
                f"INSERT OR IGNORE INTO {DB_TABLE_FAVORITES}"
                "(user_id, media_type, item_id, favorite, timestamp) "
                "SELECT :user_id, f.media_type, f.item_id, f.favorite, f.timestamp "
                f"FROM {DB_TABLE_FAVORITES} f WHERE f.user_id = :pending_user_id "
                f"AND (NOT EXISTS({in_library_on}) OR {holds_for_user})",
                {"user_id": user.user_id, "pending_user_id": PENDING_USER_ID, **configured},
            )
        await self.release_user(PENDING_USER_ID)

    async def user_ids_of_source(
        self, provider_instance_id: str, people_only: bool = False
    ) -> list[str]:
        """
        Return the users whose likes and dislikes a music source holds.

        That is the owner of the source, or every user it serves when it has no owner.

        :param provider_instance_id: The music source.
        :param people_only: Leave out service users, such as the Home Assistant system user.
        """
        access = source_access(self.mass, provider_instance_id)
        if access and access.owner:
            return [access.owner]
        users = await self._recent_users()
        if people_only:
            users = [user for user in users if user.role != UserRole.SERVICE]
        return [user.user_id for user in users if _holds_favorites_for(access, user)]

    async def _recent_users(self) -> list[User]:
        """
        Return the users, resolved at most once per USERS_TTL seconds.

        A library sync reports one item after another; a user created in between gets what
        it missed on the next sync, since a report only fills in what is not there yet.
        """
        now = time.monotonic()
        if self._users is None or now - self._users[0] > USERS_TTL:
            self._users = (now, await self.mass.webserver.auth.list_users())
        return self._users[1]


async def with_user_favorites[ItemT: MediaItem](
    mass: MusicAssistant, user: User | None, items: Sequence[ItemT]
) -> list[ItemT]:
    """
    Return the given items carrying the favorite state of the given user.

    For a cached list somebody else filled: the state it carries is theirs. The items in the
    list are updated in place; an item straight from a music source carries the state of its
    library item, and none when it is not in the library.

    :param mass: The MusicAssistant instance.
    :param user: The user asking; without one the items carry no state at all.
    :param items: The items to update, of any media type.
    """
    library_states: dict[tuple[str, int], bool | None] = {}
    source_states: dict[tuple[str, str, str], bool | None] = {}
    if user and items:
        instances = sorted(
            {
                mapping.provider_instance
                for item in items
                if item.provider != "library"
                for mapping in item.provider_mappings
            }
        )
        if instances:
            source_ids = "mappings.provider_instance, mappings.provider_item_id "
            source_ids_join = (
                f"LEFT JOIN {DB_TABLE_PROVIDER_MAPPINGS} AS mappings "
                "ON mappings.media_type = favorites.media_type "
                "AND mappings.item_id = favorites.item_id "
                "AND mappings.provider_instance IN :instances "
            )
        else:
            # library items need no source ids, and joining on an empty IN () would have
            # SQLite scan every mapping for each state
            source_ids = "NULL AS provider_instance, NULL AS provider_item_id "
            source_ids_join = ""
        # one query for the whole list, bound by the states the user holds rather than by the
        # length of the list: each state comes with the source ids of its library item
        rows = await mass.music.database.get_rows_from_query(
            "SELECT favorites.media_type, favorites.item_id, favorites.favorite, "
            f"{source_ids}FROM {DB_TABLE_FAVORITES} AS favorites {source_ids_join}"
            "WHERE favorites.user_id = :user_id AND favorites.media_type IN :media_types",
            {
                "user_id": user.user_id,
                "media_types": sorted({item.media_type.value for item in items}),
                "instances": instances,
            },
            limit=0,
        )
        for row in rows:
            state = parse_optional_bool(row["favorite"])
            library_states[(row["media_type"], row["item_id"])] = state
            if row["provider_instance"] is not None:
                source_key = (row["media_type"], row["provider_instance"], row["provider_item_id"])
                source_states[source_key] = state
    for item in items:
        media_type = item.media_type.value
        if item.provider == "library":
            item.favorite = library_states.get((media_type, int(item.item_id)))
            continue
        item.favorite = next(
            (
                source_states[source_key]
                for mapping in item.provider_mappings
                if (source_key := (media_type, mapping.provider_instance, mapping.item_id))
                in source_states
            ),
            None,
        )
    return list(items)


async def without_disliked_tracks(
    mass: MusicAssistant, user_id: str | None, tracks: list[Track]
) -> list[Track]:
    """
    Return the given tracks without the ones the user disliked, by track, album, artist or genre.

    Only for playback Music Assistant picks itself; what a user asks for by name is never
    filtered.

    :param mass: The MusicAssistant instance.
    :param user_id: The playback user; an anonymous queue (None) is not filtered.
    :param tracks: The candidate tracks.
    """
    if not user_id or not tracks:
        return tracks
    store = mass.music.favorites
    tracks = filter_disliked(tracks, await store.disliked_track_keys(user_id))
    if not (in_disliked_genre := await store.in_disliked_genres(user_id, tracks)):
        return tracks
    return [track for track in tracks if (track.provider, track.item_id) not in in_disliked_genre]


def filter_disliked(tracks: list[Track], keys: DislikedTrackKeys) -> list[Track]:
    """
    Drop the tracks a user disliked, directly or by album or artist, from a list of candidates.

    A hard filter, unlike the advisory :func:`music_assistant.helpers.track_filter.filter_tracks`:
    an empty result is a valid answer, since a disliked track must never be played.

    :param tracks: The candidate tracks.
    :param keys: The user's dislikes, from :meth:`FavoritesStore.disliked_track_keys`.
    """
    item_ids, provider_keys = keys
    if not item_ids and not provider_keys:
        return tracks
    return [track for track in tracks if not _is_disliked(track, item_ids, provider_keys)]


def _holds_favorites_for(access: ProviderAccess | None, user: User) -> bool:
    """
    Return whether a music source with this access record holds favorites of the given user.

    The favorites of an owned source are the owner's alone, whoever it is shared with; a
    source without an owner holds them for every user it serves.
    """
    if access and access.owner:
        return access.owner == user.user_id
    return access_allows(access, user)


def _is_disliked(
    track: Track,
    item_ids: set[tuple[MediaType, int]],
    provider_keys: set[tuple[MediaType, str, str]],
) -> bool:
    """Return whether the track, its album or one of its artists is disliked."""
    # a bare reference may lack a correct media type, so take it from its place on the track
    refs: list[tuple[MediaType, MediaItem | ItemMapping]] = [(MediaType.TRACK, track)]
    refs += [(MediaType.ARTIST, artist) for artist in track.artists]
    if track.album:
        refs.append((MediaType.ALBUM, track.album))
    return any(
        _is_disliked_item(media_type, item, item_ids, provider_keys) for media_type, item in refs
    )


def _is_disliked_item(
    media_type: MediaType,
    item: MediaItem | ItemMapping,
    item_ids: set[tuple[MediaType, int]],
    provider_keys: set[tuple[MediaType, str, str]],
) -> bool:
    """Return whether the item is one of the disliked ones, by library id or by mapping."""
    if item.provider == "library" and (media_type, int(item.item_id)) in item_ids:
        return True
    # a bare reference carries no mappings, only its own provider and id
    if (media_type, item.provider, item.item_id) in provider_keys:
        return True
    return isinstance(item, MediaItem) and any(
        (media_type, mapping.provider_instance, mapping.item_id) in provider_keys
        for mapping in item.provider_mappings
    )
