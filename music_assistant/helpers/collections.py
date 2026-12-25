"""Helpers for collections."""

from collections.abc import Container, Iterable, Sequence
from typing import Any, NamedTuple
from urllib.parse import quote, unquote

from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import (
    MediaCollection,
    MediaItem,
    MediaItemCollection,
    ProviderMapping,
    UniqueList,
)

from music_assistant.constants import COLLECTION_ITEM_ID_SEPARATOR


class CollectionPath(NamedTuple):
    """Where a collection is: a series by its title, a folder within its account."""

    # the titles of the folders down to this one, a series has only its own
    titles: tuple[str, ...]
    # the account of a folder, None for a series
    provider_instance: str | None = None


class CollectionSearchEntry(NamedTuple):
    """A collection of the library, as the search looks it up by name."""

    search_name: str
    path: CollectionPath
    # the library ids of the items in the collection and its subfolders
    item_ids: set[int]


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


def merge_collections(
    stored: Iterable[MediaItemCollection] | None,
    update: MediaItem,
) -> UniqueList[MediaItemCollection] | None:
    """
    Return the collections of a library item after an update.

    An update replaces the series and the folders of its own account, and leaves the folders of
    other accounts alone.

    :param stored: The collections stored for the library item.
    :param update: The item to update from, with None as collections when it does not know them.
    """
    if update.metadata.collections is None:
        return UniqueList(stored) if stored is not None else None
    other_accounts = {x.provider_instance for x in stored or ()} - {None, update.provider}
    return UniqueList(
        [
            *(x for x in stored or () if x.provider_instance in other_accounts),
            *(x for x in update.metadata.collections if x.provider_instance not in other_accounts),
        ]
    )


def collections_changed(
    stored: Iterable[MediaItemCollection] | None,
    provider_mappings: Iterable[ProviderMapping],
    prov_item: MediaItem,
) -> bool:
    """
    Return True when the provider's collections differ from the ones stored for a library item.

    :param stored: The collections stored for the library item.
    :param provider_mappings: The provider mappings of the library item.
    :param prov_item: The item as the provider currently reports it.
    """
    if prov_item.metadata.collections is None:
        return False
    # a series is shared by all providers of the item, so only a sole one owns it
    owned: set[str | None] = {prov_item.provider}
    if {x.provider_instance for x in provider_mappings} == owned:
        owned.add(None)
    return [x for x in stored or () if x.provider_instance in owned] != [
        x for x in prov_item.metadata.collections if x.provider_instance in owned
    ]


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


def has_available_item(items: Iterable[MediaItem | MediaCollection[Any]]) -> bool:
    """
    Return whether at least one item in a (possibly collapsed) listing is available.

    :param items: The listing to inspect; collections count as available when any of
        the items they hold is available.
    """
    # a collapsed collection carries no provider mappings of its own, so its
    # inherited `available` is always false: look at the items it holds instead
    return any(item.available for item in flatten_collection(items))
