"""Tests for the music controller helper functions."""

from __future__ import annotations

from typing import Any

from music_assistant_models.enums import ImageType
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    MediaItemImage,
    MediaItemMetadata,
    ProviderMapping,
)
from music_assistant_models.media_items.metadata import LifeSpan
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.music.helpers import (
    merge_metadata,
    metadata_for_update,
    preferred_thumb,
)


def _image(provider: str, image_type: str = "thumb", remote: bool = False) -> dict[str, Any]:
    """Build a stored (raw) image of the given provider."""
    return {
        "type": image_type,
        "path": f"{provider}-cover",
        "provider": provider,
        "remotely_accessible": remote,
    }


async def test_preferred_thumb_skips_the_artwork_of_a_hidden_source() -> None:
    """A user is shown the artwork of their own source, not of one hidden from them."""
    await set_global_cache_values({"available_providers": {"sonic_a", "sonic_b"}})
    images = [_image("sonic_b"), _image("sonic_a")]
    assert preferred_thumb(images, {"sonic_b"}) == _image("sonic_a")
    assert preferred_thumb(images, {"sonic_a"}) == _image("sonic_b")


async def test_preferred_thumb_keeps_a_remotely_accessible_image_of_a_hidden_source() -> None:
    """A remotely accessible image needs no provider to resolve it, so it can be shown."""
    await set_global_cache_values({"available_providers": {"sonic_a", "sonic_b"}})
    remote = _image("sonic_b", remote=True)
    assert preferred_thumb([remote, _image("sonic_a")], {"sonic_b"}) == remote


async def test_preferred_thumb_skips_the_artwork_of_an_unloaded_provider() -> None:
    """Artwork of a provider that is not loaded can not be resolved, so it is passed over."""
    await set_global_cache_values({"available_providers": {"sonic_a"}})
    images = [_image("sonic_b"), _image("sonic_a")]
    assert preferred_thumb(images, set()) == _image("sonic_a")


def test_preferred_thumb_treats_every_provider_as_loaded_without_a_cache() -> None:
    """Without the providers cache every provider counts as loaded, like MediaItem.available."""
    images = [_image("sonic_b"), _image("sonic_a")]
    assert preferred_thumb(images, set()) == _image("sonic_b")
    assert preferred_thumb(images, {"sonic_b"}) == _image("sonic_a")


def test_preferred_thumb_falls_back_to_the_first_thumb() -> None:
    """With no thumb the viewer can be shown, the first thumb is returned."""
    images = [_image("sonic_b", image_type="fanart"), _image("sonic_b"), _image("sonic_c")]
    assert preferred_thumb(images, {"sonic_b", "sonic_c"}) == _image("sonic_b")


def test_preferred_thumb_without_thumbs() -> None:
    """Images without any thumb (or no images at all) yield no thumb."""
    assert preferred_thumb([_image("sonic_a", image_type="fanart")], set()) is None
    assert preferred_thumb(None, set()) is None


def test_merge_metadata_completes_a_partial_life_span() -> None:
    """A birth-only life span (e.g. from an NFO) gets the missing death date from MusicBrainz."""
    stored = MediaItemMetadata(life_span=LifeSpan(begin="1958"))
    musicbrainz = MediaItemMetadata(
        life_span=LifeSpan(begin="1958-08-29", end="2009-06-25", ended=True), mood="Happy"
    )
    merged = merge_metadata(stored, musicbrainz)
    assert merged is stored
    # the dates already known are kept, the missing ones are filled in
    assert stored.life_span == LifeSpan(begin="1958", end="2009-06-25", ended=True)
    assert stored.mood == "Happy"


def test_merge_metadata_sets_a_missing_life_span() -> None:
    """Without a stored life span, the new one is taken as-is."""
    stored = MediaItemMetadata()
    merge_metadata(stored, MediaItemMetadata(life_span=LifeSpan(begin="1990")))
    assert stored.life_span == LifeSpan(begin="1990")
    merge_metadata(stored, MediaItemMetadata())
    assert stored.life_span == LifeSpan(begin="1990")


def test_metadata_for_update_completes_a_partial_life_span() -> None:
    """A non-overwriting library update completes a partially known life span."""
    stored = MediaItemMetadata(life_span=LifeSpan(begin="1958"))
    update = MediaItemMetadata(life_span=LifeSpan(end="2009-06-25", ended=True))
    result = metadata_for_update(stored, update, overwrite=False)
    assert result.life_span == LifeSpan(begin="1958", end="2009-06-25", ended=True)


def _source_image(path: str, provider: str) -> MediaItemImage:
    """Build a thumb image of the given music source."""
    return MediaItemImage(type=ImageType.THUMB, path=path, provider=provider)


def _source(instance: str, domain: str = "opensubsonic") -> ProviderMapping:
    """Build a provider mapping for the given music source instance."""
    return ProviderMapping(item_id="1", provider_domain=domain, provider_instance=instance)


def test_metadata_for_update_keeps_other_sources_images() -> None:
    """An overwrite from one user's source keeps the artwork of the other user's source."""
    stored = MediaItemMetadata(
        images=UniqueList(
            [_source_image("a.jpg", "subsonic_a"), _source_image("old_b.jpg", "subsonic_b")]
        )
    )
    update = MediaItemMetadata(images=UniqueList([_source_image("new_b.jpg", "subsonic_b")]))
    result = metadata_for_update(
        stored,
        update,
        overwrite=True,
        stored_mappings=[_source("subsonic_a"), _source("subsonic_b")],
        update_mappings=[_source("subsonic_b")],
    )
    assert [image.path for image in result.images or ()] == ["new_b.jpg", "a.jpg"]


def test_metadata_for_update_drops_unlinked_sources_images() -> None:
    """An overwrite drops images of sources the item is not linked to, and metadata images."""
    stored = MediaItemMetadata(
        images=UniqueList(
            [_source_image("stale.jpg", "gone"), _source_image("fanart.jpg", "fanarttv")]
        )
    )
    update = MediaItemMetadata(images=UniqueList([_source_image("b.jpg", "subsonic_b")]))
    result = metadata_for_update(
        stored,
        update,
        overwrite=True,
        stored_mappings=[_source("subsonic_b")],
        update_mappings=[_source("subsonic_b")],
    )
    assert [image.path for image in result.images or ()] == ["b.jpg"]
