"""Helpers for collections."""

from collections import defaultdict
from collections.abc import Container, Iterable, Iterator, Sequence
from contextlib import suppress
from operator import itemgetter
from typing import Any, NamedTuple, TypeGuard
from urllib.parse import quote, unquote

from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import (
    MediaCollection,
    MediaItem,
    MediaItemCollection,
    Playlist,
    UniqueList,
)

from music_assistant.constants import COLLECTION_ITEM_ID_SEPARATOR
from music_assistant.helpers.json import json_loads


class CollectionPath(NamedTuple):
    """Where a collection is: a series by its title, a folder within its account."""

    # the titles of the folders down to this one, a series has only its own
    titles: tuple[str, ...]
    # the account of a folder, None for a series
    provider_instance: str | None = None


def get_collection_item_id(
    collection_name: str,
    item_media_type: MediaType,
    provider_instance: str | None = None,
    parents: Sequence[str] = (),
) -> str:
    """
    Get item id for a collection.

    :param collection_name: The title of the collection.
    :param item_media_type: Media type of the items in the collection.
    :param provider_instance: The account a folder belongs to, None for a series.
    :param parents: The titles of the folders above a folder, outermost first.
    """
    media_type = item_media_type.value.lower()
    if provider_instance is None:
        return COLLECTION_ITEM_ID_SEPARATOR.join((media_type, collection_name))
    # a title may hold a slash itself
    path = "/".join(quote(title, safe=" ") for title in (*parents, collection_name))
    return COLLECTION_ITEM_ID_SEPARATOR.join((media_type, provider_instance, path))


def get_collection_path_from_item_id(
    collection_item_id: str, provider_instances: Container[str]
) -> CollectionPath:
    """
    Get the path of a collection from its item id.

    :param collection_item_id: The collection's item id.
    :param provider_instances: The configured provider instances, which tell the account of a
        folder from a series with the separator in its title.
    """
    name = collection_item_id.split(COLLECTION_ITEM_ID_SEPARATOR, maxsplit=1)[1]
    provider_instance, separator, path = name.partition(COLLECTION_ITEM_ID_SEPARATOR)
    if separator and provider_instance in provider_instances:
        return CollectionPath(tuple(unquote(x) for x in path.split("/")), provider_instance)
    return CollectionPath((name,))


def get_collection_item_media_type_from_item_id(collection_item_id: str) -> MediaType:
    """Get media_type of items in a collection."""
    return MediaType(collection_item_id.split(COLLECTION_ITEM_ID_SEPARATOR, maxsplit=1)[0].lower())


def is_playlist_folder(item: object) -> TypeGuard[MediaCollection[Playlist]]:
    """Return whether an item is a folder of playlists."""
    return (
        isinstance(item, MediaCollection)
        and get_collection_item_media_type_from_item_id(item.item_id) == MediaType.PLAYLIST
    )


def merge_collections(
    stored: Iterable[MediaItemCollection] | None,
    update: MediaItem,
    *,
    replace_series: bool = True,
) -> UniqueList[MediaItemCollection] | None:
    """
    Return the collections of a library item after an update.

    An update replaces the folders of its own account and leaves those of other accounts alone.

    :param stored: The collections stored for the library item.
    :param update: The item to update from, with None as collections when it does not know them.
    :param replace_series: Whether the update may replace the stored series, which all providers
        of the item share. Without a stored series, the one of the update is always taken.
    """
    if update.metadata.collections is None:
        return UniqueList(stored) if stored is not None else None
    stored = list(stored or ())
    kept: set[str | None] = {x.provider_instance for x in stored} - {update.provider}
    if replace_series:
        kept.discard(None)
    return UniqueList(
        [
            *(x for x in stored if x.provider_instance in kept),
            *(x for x in update.metadata.collections if x.provider_instance not in kept),
        ]
    )


def collections_changed(
    stored: Iterable[MediaItemCollection] | None,
    prov_item: MediaItem,
    *,
    replace_series: bool = True,
) -> bool:
    """
    Return True when an update from the provider would change the stored collections.

    :param stored: The collections stored for the library item.
    :param prov_item: The item as the provider currently reports it.
    :param replace_series: Whether the provider may replace the stored series.
    """
    if prov_item.metadata.collections is None:
        return False
    # compared without their order, which can differ per request to the provider
    merged = merge_collections(stored, prov_item, replace_series=replace_series)
    return frozenset(merged or ()) != frozenset(stored or ())


def flatten_collection[ItemT: MediaItem](
    items: Iterable[ItemT | MediaCollection[ItemT]],
) -> list[ItemT]:
    """Return the items of a collection in order, with those of its subfolders."""
    result: list[ItemT] = []
    for item in items:
        if isinstance(item, MediaCollection):
            result.extend(flatten_collection(item.items))
        else:
            result.append(item)
    return result


def place_subfolders[ItemT: MediaItem](
    path: CollectionPath,
    subfolders: Iterable[MediaCollection[ItemT]],
    own_items: Iterable[ItemT],
) -> list[ItemT | MediaCollection[ItemT]]:
    """
    Return the content of a folder, with each subfolder where the first of its items belongs.

    A subfolder whose items have no known sequence in the folder comes first.

    :param path: The path of the folder.
    :param subfolders: The subfolders of the folder, which keep their order otherwise.
    :param own_items: The items directly in the folder, in order.
    """

    def _position(item: ItemT | MediaCollection[ItemT]) -> tuple[Any, ...]:
        if isinstance(item, MediaCollection):
            return _get_position(path, item.items, item.name)
        return _get_position(path, (item,))

    return sorted((*subfolders, *own_items), key=_position)


def order_items_below[ItemT: MediaItem](
    path: CollectionPath, items: Iterable[ItemT]
) -> list[ItemT]:
    """
    Return all items below a folder in the order of its content, at every level.

    :param path: The path of the folder.
    :param items: The items in the folder and its subfolders.
    """
    level = len(path.titles)
    own_items: list[ItemT] = []
    by_subfolder: defaultdict[str, list[ItemT]] = defaultdict(list)
    for item in items:
        for entry in item.metadata.collections or ():
            titles = (*entry.parents, entry.title)
            if entry.provider_instance != path.provider_instance or titles[:level] != path.titles:
                continue
            if len(titles) == level:
                own_items.append(item)
            else:
                by_subfolder[titles[level]].append(item)
    parts = [
        (
            _get_position(path, below, title),
            order_items_below(path._replace(titles=(*path.titles, title)), below),
        )
        for title, below in by_subfolder.items()
    ]
    parts.extend((_get_position(path, (item,)), [item]) for item in own_items)
    parts.sort(key=itemgetter(0))
    # an item can be in several subfolders
    return list(dict.fromkeys(item for _, part in parts for item in part))


def has_available_item(items: Iterable[MediaItem | MediaCollection[Any]]) -> bool:
    """
    Return whether at least one item in a (possibly collapsed) listing is available.

    :param items: The listing to inspect; collections count as available when any of
        the items they hold is available.
    """
    # a collapsed collection carries no provider mappings of its own, so its
    # inherited `available` is always false: look at the items it holds instead
    return any(item.available for item in flatten_collection(items))


def _get_position(
    path: CollectionPath, items: Iterable[MediaItem], subfolder: str | None = None
) -> tuple[Any, ...]:
    """Return the sort key of an item in a folder, or of a subfolder with the given items."""
    first = min((x for item in items for x in _sequence_keys(item, path, subfolder)), default=None)
    if first is None:
        return (2,) if subfolder is None else (0,)
    return (1, first, subfolder is not None)


def _sequence_keys(
    item: MediaItem, path: CollectionPath, subfolder: str | None = None
) -> Iterator[tuple[bool, float, str]]:
    """Yield the sort keys of an item's known sequences in a folder, or in it by a subfolder."""
    level = len(path.titles)
    for entry in item.metadata.collections or ():
        titles = (*entry.parents, entry.title)
        sequences = (*entry.parent_sequences, entry.sequence)
        if (
            entry.provider_instance != path.provider_instance
            or titles[:level] != path.titles
            or titles[level : level + 1] != (() if subfolder is None else (subfolder,))
            or len(sequences) != len(titles)
            or (sequence := sequences[level - 1]) is None
        ):
            continue
        # numbers before text, like the listing query, which takes a text as JSON for that
        number = sequence
        if isinstance(sequence, str):
            with suppress(ValueError):
                number = json_loads(sequence)
        if isinstance(number, int | float) and not isinstance(number, bool):
            yield (False, float(number), "")
        else:
            yield (True, 0, str(sequence).lower())
