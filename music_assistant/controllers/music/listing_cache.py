"""
The cache of the listings assembled from the providers.

A container's listing is assembled once and kept as a whole for a while, so paging, sorting
and searching it never ask the providers again. A listing its source gives only the start of
remembers where the source continues, so it can be extended a page at a time. Entries are
grouped by the container's uri, which is what an edit or refresh of the container drops.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.enums import ListingType
from music_assistant_models.helpers import create_uri
from music_assistant_models.media_items import MediaItem

from music_assistant.controllers.music.constants import (
    CACHE_CATEGORY_LISTINGS,
    LISTING_CACHE_EXPIRATION,
)
from music_assistant.controllers.music.favorites import with_user_favorites
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.api import parse_value

if TYPE_CHECKING:
    from music_assistant_models.media_items import ItemMapping

    from music_assistant import MusicAssistant
    from music_assistant.helpers.json import SerializableType

# the fills in flight, keyed on the entry they fill, so concurrent misses assemble it once;
# a fill ends with the failure it ran into, or None
_fills: dict[str, asyncio.Future[Exception | None]] = {}
# how often the listings of a container, or of all of them, were dropped: a fill only keeps
# what it assembled while those numbers stood still
_generations: dict[str, int] = {}
_ALL_CONTAINERS = "*"
# the extensions in flight, keyed on the entry they extend, so concurrent requests fetch the
# next page once
_extensions: dict[str, asyncio.Future[None]] = {}
# the listings a source can give a page at a time, which keep where the source continues
_PAGED_LISTINGS: frozenset[ListingType] = frozenset({ListingType.ARTIST_ALBUMS})


@dataclass(slots=True)
class Listing[ItemT: MediaItem]:
    """
    A listing as assembled from the library and the providers.

    :param items: The items, in the order the sources list them.
    :param complete: Whether every source answered; an incomplete listing is served but
        not kept, so the next request asks the sources again.
    :param next_page: Where the source continues a listing it gave only the start of.
    """

    items: list[ItemT]
    complete: bool = True
    next_page: str | None = None


async def cached_listing[ItemT: MediaItem](
    mass: MusicAssistant,
    listing: ListingType,
    uri: str,
    assemble: Callable[[], Awaitable[Listing[ItemT]]],
    *,
    item_type: Any,
    narrowed_to: Sequence[str] | None = None,
    user_id: str | None = None,
    expiration: int = LISTING_CACHE_EXPIRATION,
) -> list[ItemT]:
    """
    Return a container's listing, assembled once and served from the cache for a while.

    A cached listing carries no user's favorite state: the calling user's is stamped on
    it. A refresh request (``cache.handle_refresh``) assembles the listing anew and
    replaces the cached one; an assembly overtaken by an invalidation of the container is
    served but not kept.

    :param mass: The MusicAssistant instance.
    :param listing: The listing being served.
    :param uri: The uri of the container (the album, playlist, artist, ...) the listing
        belongs to.
    :param assemble: Assembles the whole listing from the library and the providers.
    :param item_type: The type of the items (a class or a union of classes), to rebuild
        them from the cache.
    :param narrowed_to: The provider instances the calling user's music sources narrow
        the assembly to, when they do.
    :param user_id: The user the listing is composed for, when each user has their own.
    :param expiration: How many seconds the assembled listing is served from the cache.
    """
    key = _key(listing, narrowed_to, user_id)
    entry = f"{uri}|{key}"
    while (items := await _read(mass, uri, key, item_type)) is None:
        if (fill := _fills.get(entry)) is None:
            assembled = await _assemble(
                mass, entry, uri, key, assemble, expiration, paged=listing in _PAGED_LISTINGS
            )
            # the request that assembles the listing sees the state a cached one would carry
            return cast("list[ItemT]", await _with_favorites(mass, assembled))
        # a concurrent request is assembling the listing: what it keeps is read on the next
        # round, what it does not keep (or when it goes away) is assembled here, as the
        # calling user, and its failure is this request's failure too
        try:
            error = await asyncio.shield(fill)
        except asyncio.CancelledError:
            if (task := asyncio.current_task()) and task.cancelling():
                raise
            continue
        if error is not None:
            raise error
    return cast("list[ItemT]", items)


async def kept_listing[ItemT: MediaItem](
    mass: MusicAssistant,
    listing: ListingType,
    uri: str,
    *,
    item_type: Any,
    narrowed_to: Sequence[str] | None = None,
    user_id: str | None = None,
) -> list[ItemT] | None:
    """
    Return a container's complete listing while the cache holds it, None when it does not.

    :param mass: The MusicAssistant instance.
    :param listing: The listing asked for.
    :param uri: The uri of the container the listing belongs to.
    :param item_type: The type of the items, to rebuild them from the cache.
    :param narrowed_to: The provider instances the calling user's music sources narrow
        the assembly to, when they do.
    :param user_id: The user the listing is composed for, when each user has their own.
    """
    return await _read(mass, uri, _key(listing, narrowed_to, user_id), item_type)


async def extend_listing[ItemT: MediaItem](
    mass: MusicAssistant,
    listing: ListingType,
    uri: str,
    fetch_next: Callable[[str], Awaitable[Listing[ItemT]]],
    *,
    item_type: Any,
    loaded: int,
    narrowed_to: Sequence[str] | None = None,
    expiration: int = LISTING_CACHE_EXPIRATION,
) -> list[ItemT] | None:
    """
    Extend a cached listing whose source holds more with the source's next page.

    :param mass: The MusicAssistant instance.
    :param listing: The listing being served.
    :param uri: The uri of the container the listing belongs to.
    :param fetch_next: Fetches the source's page at the given page token.
    :param item_type: The type of the items, to rebuild them from the cache.
    :param loaded: The number of items in the caller's copy of the listing; a listing that
        grew beyond it meanwhile is returned without fetching more.
    :param narrowed_to: The provider instances the listing is narrowed to, as passed to
        `cached_listing`.
    :param expiration: How many seconds the extended listing is served from the cache.
    :return: The extended listing, carrying the calling user's favorites; None when the
        source holds no more or the listing is no longer cached.
    """
    key = _key(listing, narrowed_to)
    entry = f"{uri}|{key}"
    while (pending := _extensions.get(entry)) is not None:
        await asyncio.shield(pending)
    done = _extensions[entry] = asyncio.get_running_loop().create_future()
    generation = _generation(uri)
    try:
        # the request that just assembled the listing may be a refresh: read what it kept
        cached = await mass.cache.get(
            key, provider=uri, category=CACHE_CATEGORY_LISTINGS, allow_bypass=False
        )
        if cached is None:
            return None
        items = await asyncio.to_thread(_rebuild, cached, item_type)
        if len(items) <= loaded:
            next_page = await mass.cache.get(
                _next_page_key(key),
                provider=uri,
                category=CACHE_CATEGORY_LISTINGS,
                allow_bypass=False,
            )
            if next_page is None:
                return None
            page = await fetch_next(next_page)
            known = {item.uri for item in items}
            items += [item for item in page.items if item.uri not in known]
            if _generation(uri) == generation:
                await _keep(
                    mass, uri, key, Listing(items, next_page=page.next_page), expiration, paged=True
                )
                if _generation(uri) != generation:
                    await mass.cache.delete(key, category=CACHE_CATEGORY_LISTINGS, provider=uri)
        return cast("list[ItemT]", await _with_favorites(mass, items))
    finally:
        done.set_result(None)
        _extensions.pop(entry, None)


async def invalidate_listings(mass: MusicAssistant, item: MediaItem | ItemMapping) -> None:
    """
    Drop the cached listings of a container whose contents changed, under every id it has.

    :param mass: The MusicAssistant instance.
    :param item: The container (an album, a playlist, ...), or a reference to it.
    """
    mappings = item.provider_mappings if isinstance(item, MediaItem) else ()
    uris = {
        create_uri(item.media_type, mapping.provider_instance, mapping.item_id)
        for mapping in mappings
    }
    if item.uri:
        uris.add(item.uri)
    for uri in uris:
        _generations[uri] = _generations.get(uri, 0) + 1
        await mass.cache.delete(None, category=CACHE_CATEGORY_LISTINGS, provider=uri)


async def invalidate_all_listings(mass: MusicAssistant) -> None:
    """
    Drop the cached listings of every container.

    Meant for a provider that lists or names its items differently from now on: a listing of
    any container, also one of the library or of another provider, can hold its items.

    :param mass: The MusicAssistant instance.
    """
    _generations[_ALL_CONTAINERS] = _generations.get(_ALL_CONTAINERS, 0) + 1
    await mass.cache.delete(None, category=CACHE_CATEGORY_LISTINGS)


async def _read(mass: MusicAssistant, uri: str, key: str, item_type: Any) -> list[Any] | None:
    """Return a cached listing carrying the calling user's favorites, None when there is none."""
    cached = await mass.cache.get(
        key, provider=uri, category=CACHE_CATEGORY_LISTINGS, allow_bypass=True
    )
    if cached is None:
        return None
    # rebuilt off the event loop, a listing can hold thousands of items
    items = await asyncio.to_thread(_rebuild, cached, item_type)
    return await _with_favorites(mass, items)


async def _with_favorites(mass: MusicAssistant, items: list[Any]) -> list[Any]:
    """Return the items, the media items among them carrying the calling user's favorites."""
    # a browse folder also lists folders and item mappings, which carry no favorite state
    await with_user_favorites(
        mass, get_current_user(), [item for item in items if isinstance(item, MediaItem)]
    )
    return items


async def _assemble(
    mass: MusicAssistant,
    entry: str,
    uri: str,
    key: str,
    assemble: Callable[[], Awaitable[Listing[Any]]],
    expiration: int,
    *,
    paged: bool,
) -> list[Any]:
    """Assemble a listing in the calling task and keep it, for the requests waiting on it too."""
    fill = _fills[entry] = asyncio.get_running_loop().create_future()
    try:
        assembled = await _fill(mass, uri, key, assemble, expiration, paged=paged)
    except asyncio.CancelledError:
        fill.cancel()
        raise
    except Exception as err:
        # a result rather than the future's exception: nobody may be waiting to retrieve it
        fill.set_result(err)
        raise
    else:
        fill.set_result(None)
        return assembled.items
    finally:
        _fills.pop(entry, None)


async def _fill(
    mass: MusicAssistant,
    uri: str,
    key: str,
    assemble: Callable[[], Awaitable[Listing[Any]]],
    expiration: int,
    *,
    paged: bool,
) -> Listing[Any]:
    """Assemble a listing and keep it, unless it is incomplete or an invalidation overtook it."""
    generation = _generation(uri)
    assembled = await assemble()
    if assembled.complete and _generation(uri) == generation:
        await _keep(mass, uri, key, assembled, expiration, paged=paged)
        if _generation(uri) != generation:
            # an invalidation ran while the entry was being written
            await mass.cache.delete(key, category=CACHE_CATEGORY_LISTINGS, provider=uri)
    return assembled


async def _keep(
    mass: MusicAssistant,
    uri: str,
    key: str,
    assembled: Listing[Any],
    expiration: int,
    *,
    paged: bool,
) -> None:
    """Keep a listing's items and, for a paged listing, where its source continues it."""
    # the items are serialized off the event loop, as the cache does for provider results
    await mass.cache.set(
        key,
        cast("SerializableType", assembled.items),
        expiration=expiration,
        provider=uri,
        category=CACHE_CATEGORY_LISTINGS,
    )
    if not paged:
        return
    if assembled.next_page is None:
        # a refresh of a listing that has no next page anymore drops the one kept before
        await mass.cache.delete(_next_page_key(key), category=CACHE_CATEGORY_LISTINGS, provider=uri)
    else:
        await mass.cache.set(
            _next_page_key(key),
            assembled.next_page,
            expiration=expiration,
            provider=uri,
            category=CACHE_CATEGORY_LISTINGS,
        )


def _generation(uri: str) -> int:
    """Return how often the listings of a container were dropped, on its own or with all others."""
    return _generations.get(uri, 0) + _generations.get(_ALL_CONTAINERS, 0)


def _key(
    listing: ListingType, narrowed_to: Sequence[str] | None, user_id: str | None = None
) -> str:
    """Return the cache key of a listing, per set of provider instances and user it is for."""
    key = listing.value
    if narrowed_to is not None:
        key += f".{','.join(sorted(narrowed_to))}"
    if user_id is not None:
        key += f"|user:{user_id}"
    return key


def _next_page_key(key: str) -> str:
    """Return the cache key of where the source continues the listing kept under a key."""
    return f"{key}|next_page"


def _rebuild(raw_items: list[dict[str, Any]], item_type: Any) -> list[Any]:
    """Rebuild the items of a cached listing from their stored form."""
    return [parse_value("item", raw, item_type) for raw in raw_items]
