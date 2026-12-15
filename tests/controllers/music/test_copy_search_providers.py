"""Tests for choosing the streaming services to search for a copy of an item."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.media_items import ProviderMapping

from music_assistant.controllers.music.helpers import copy_search_providers

if TYPE_CHECKING:
    from music_assistant.models.music_provider import MusicProvider

IHEART = "iheartradio--abc"
SPOTIFY = "spotify--def"
OWN_SPOTIFY = "spotify--vwx"
QOBUZ = "qobuz--ghi"
TIDAL = "tidal--stu"


def _provider(instance_id: str, **overrides: Any) -> SimpleNamespace:
    """
    Return a loaded streaming service that can search tracks and albums.

    :param instance_id: The provider instance id, its domain before the separator.
    :param overrides: Attributes that differ from such a service.
    """
    attributes: dict[str, Any] = {
        "instance_id": instance_id,
        "domain": instance_id.split("--", maxsplit=1)[0],
        "available": True,
        "is_streaming_provider": True,
        "supported_features": {ProviderFeature.SEARCH},
        "supported_media_types": {MediaType.ALBUM, MediaType.TRACK},
    }
    return SimpleNamespace(**(attributes | overrides))


def _mapping(instance_id: str) -> ProviderMapping:
    """Return a copy of the item on the given provider instance."""
    return ProviderMapping(
        item_id="item-1",
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
    )


def _selected(
    providers: list[SimpleNamespace],
    *,
    mappings: tuple[str, ...] = (IHEART,),
    allowed: list[str] | None = None,
    preferred: tuple[str, ...] = (),
) -> list[str]:
    """Return the instances selected for an album with copies on the given instances."""
    selected = copy_search_providers(
        cast("list[MusicProvider]", providers),
        MediaType.ALBUM,
        [_mapping(instance_id) for instance_id in mappings],
        allowed,
        preferred,
    )
    return [provider.instance_id for provider in selected]


def test_one_account_per_service_in_listed_order() -> None:
    """Each service is searched once, through its first account."""
    providers = [_provider(SPOTIFY), _provider(QOBUZ), _provider(OWN_SPOTIFY)]

    assert _selected(providers) == [SPOTIFY, QOBUZ]


def test_the_users_own_accounts_come_first() -> None:
    """The user's own account stands in for its service, ahead of the other services."""
    providers = [_provider(QOBUZ), _provider(SPOTIFY), _provider(OWN_SPOTIFY)]

    assert _selected(providers, preferred=(OWN_SPOTIFY,)) == [OWN_SPOTIFY, QOBUZ]


def test_a_service_the_item_has_a_copy_on_is_not_searched() -> None:
    """No account of a service the item is on is searched, whichever account holds the copy."""
    providers = [_provider(SPOTIFY), _provider(OWN_SPOTIFY), _provider(QOBUZ)]

    assert _selected(providers, mappings=(OWN_SPOTIFY,)) == [QOBUZ]


def test_only_allowed_accounts_are_searched() -> None:
    """An account the playback may not use is skipped for another account of its service."""
    providers = [_provider(SPOTIFY), _provider(OWN_SPOTIFY), _provider(QOBUZ)]

    assert _selected(providers, allowed=[OWN_SPOTIFY]) == [OWN_SPOTIFY]


@pytest.mark.parametrize(
    "overrides",
    [
        {"available": False},
        {"is_streaming_provider": False},
        {"supported_features": set()},
        {"supported_media_types": {MediaType.TRACK}},
    ],
    ids=["unavailable", "not-streaming", "no-search", "no-albums"],
)
def test_an_account_that_can_not_serve_the_search_is_skipped(overrides: dict[str, Any]) -> None:
    """An account not loaded, not streaming, unable to search or without albums is skipped."""
    providers = [_provider(SPOTIFY, **overrides), _provider(TIDAL), _provider(OWN_SPOTIFY)]

    assert _selected(providers) == [TIDAL, OWN_SPOTIFY]
