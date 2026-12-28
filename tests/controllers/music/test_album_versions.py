"""Tests for the AlbumsController.versions method."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock, patch

from music_assistant_models.enums import MediaType, ProviderFeature

from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.models.music_provider import MusicProvider

from .helpers import create_album

if TYPE_CHECKING:
    import pytest
    from music_assistant_models.media_items import Album


def _make_provider(
    instance_id: str,
    domain: str | None = None,
    features: set[ProviderFeature] | None = None,
    is_streaming: bool = True,
) -> Mock:
    """
    Return a mock MusicProvider with the specified features and media types.

    :param instance_id: The provider instance ID.
    :param domain: The provider domain.
    :param features: Supported provider features.
    :param is_streaming: Whether this is a streaming provider.
    """
    prov = Mock(spec=MusicProvider)
    prov.instance_id = instance_id
    prov.domain = domain or instance_id.split("_", 1)[0]
    prov.supported_features = features or set()
    prov.supported_media_types = {MediaType.ALBUM}
    prov.is_streaming_provider = is_streaming
    prov.get_album_versions = AsyncMock(return_value=[])
    return prov


def _make_controller(providers: list[MusicProvider]) -> AlbumsController:
    """
    Return an AlbumsController wired to the given providers.

    :param providers: List of music providers to register.
    """
    mass = Mock()
    # the versions listing reads the (empty) cache first
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.set = AsyncMock()
    mass.config.get.return_value = {}
    mass.music.get_unique_providers = Mock(return_value=[p.instance_id for p in providers])
    mass.get_provider = Mock(
        side_effect=lambda prov_id, **_kwargs: next(
            (p for p in providers if p.instance_id == prov_id), None
        )
    )
    mass.music.get_visible_provider = mass.get_provider
    ctrl = AlbumsController.__new__(AlbumsController)
    ctrl.mass = mass
    ctrl.get_visible_library_item_by_prov_id = AsyncMock(return_value=None)  # type: ignore[method-assign,misc]
    ctrl.logger = logging.getLogger(__name__)
    return ctrl


async def test_versions_provider_without_album_versions_feature() -> None:
    """
    A provider without ALBUM_VERSIONS retrieves versions via search only.

    The base album must be excluded, alternate search matches returned, and
    provider.get_album_versions must never be called.
    """
    spotify_provider = _make_provider(
        "spotify_1",
        domain="spotify",
        features={ProviderFeature.SEARCH},
    )
    ctrl = _make_controller([spotify_provider])

    base_album = create_album("spotify_1", "album_1", name="Test Album", artist_name="Test Artist")
    other_version = create_album(
        "spotify_1", "album_2", name="Test Album (Deluxe)", artist_name="Test Artist"
    )

    search_mock = AsyncMock(return_value=[base_album, other_version])
    with (
        patch.object(ctrl, "get_provider_item", AsyncMock(return_value=base_album)),
        patch.object(ctrl, "search", search_mock),
    ):
        versions = await ctrl.versions("album_1", "spotify_1")

    search_mock.assert_awaited_once_with("Test Artist - Test Album", "spotify_1")
    spotify_provider.get_album_versions.assert_not_called()
    assert len(versions) == 1
    assert versions[0].item_id == "album_2"
    assert versions[0].name == "Test Album (Deluxe)"


async def test_versions_provider_with_album_versions_feature() -> None:
    """A provider with ALBUM_VERSIONS calls get_album_versions with the mapped id."""
    ytm_provider = _make_provider(
        "ytmusic_1",
        domain="ytmusic",
        features={ProviderFeature.SEARCH, ProviderFeature.ALBUM_VERSIONS},
    )
    ctrl = _make_controller([ytm_provider])

    base_album = create_album("ytmusic_1", "ytm_1", name="Test Album", artist_name="Test Artist")
    deluxe_album = create_album(
        "ytmusic_1", "ytm_deluxe", name="Test Album (Deluxe)", artist_name="Test Artist"
    )

    ytm_provider.get_album_versions = AsyncMock(return_value=[deluxe_album])
    with (
        patch.object(ctrl, "get_provider_item", AsyncMock(return_value=base_album)),
        patch.object(ctrl, "search", AsyncMock(return_value=[])),
    ):
        versions = await ctrl.versions("ytm_1", "ytmusic_1")

    ytm_provider.get_album_versions.assert_awaited_once_with("ytm_1")
    assert len(versions) == 1
    assert versions[0].item_id == "ytm_deluxe"


async def test_versions_provider_with_album_versions_feature_unmapped_album() -> None:
    """A provider with ALBUM_VERSIONS is not called if the album has no mapping for it."""
    ytm_provider = _make_provider(
        "ytmusic_1",
        domain="ytmusic",
        features={ProviderFeature.SEARCH, ProviderFeature.ALBUM_VERSIONS},
    )
    ctrl = _make_controller([ytm_provider])

    # Album only has a Spotify mapping, no YouTube Music mapping
    base_album = create_album("spotify_1", "spot_1", name="Test Album", artist_name="Test Artist")

    search_mock = AsyncMock(return_value=[])
    with (
        patch.object(ctrl, "get_provider_item", AsyncMock(return_value=base_album)),
        patch.object(ctrl, "search", search_mock),
    ):
        versions = await ctrl.versions("spot_1", "spotify_1")

    search_mock.assert_awaited_once_with("Test Artist - Test Album", "ytmusic_1")
    ytm_provider.get_album_versions.assert_not_called()
    assert versions == []


async def test_versions_deduplicates_search_and_specialized_versions() -> None:
    """Versions returned from both search and get_album_versions are deduplicated."""
    ytm_provider = _make_provider(
        "ytmusic_1",
        domain="ytmusic",
        features={ProviderFeature.SEARCH, ProviderFeature.ALBUM_VERSIONS},
    )
    ctrl = _make_controller([ytm_provider])

    base_album = create_album("ytmusic_1", "ytm_1", name="Test Album", artist_name="Test Artist")
    deluxe_album = create_album(
        "ytmusic_1", "ytm_deluxe", name="Test Album (Deluxe)", artist_name="Test Artist"
    )

    ytm_provider.get_album_versions = AsyncMock(return_value=[deluxe_album])
    with (
        patch.object(ctrl, "get_provider_item", AsyncMock(return_value=base_album)),
        patch.object(ctrl, "search", AsyncMock(return_value=[deluxe_album])),
    ):
        versions = await ctrl.versions("ytm_1", "ytmusic_1")

    assert len(versions) == 1
    assert versions[0].item_id == "ytm_deluxe"


async def test_versions_returns_variants_from_both_search_and_specialized_versions() -> None:
    """Distinct album variants returned by search and get_album_versions are both present."""
    ytm_provider = _make_provider(
        "ytmusic_1",
        domain="ytmusic",
        features={ProviderFeature.SEARCH, ProviderFeature.ALBUM_VERSIONS},
    )
    ctrl = _make_controller([ytm_provider])

    base_album = create_album("ytmusic_1", "ytm_1", name="Test Album", artist_name="Test Artist")
    search_variant = create_album(
        "ytmusic_1", "ytm_deluxe", name="Test Album (Deluxe)", artist_name="Test Artist"
    )
    provider_variant = create_album(
        "ytmusic_1", "ytm_remaster", name="Test Album (Remaster)", artist_name="Test Artist"
    )

    ytm_provider.get_album_versions = AsyncMock(return_value=[provider_variant])
    with (
        patch.object(ctrl, "get_provider_item", AsyncMock(return_value=base_album)),
        patch.object(ctrl, "search", AsyncMock(return_value=[search_variant])),
    ):
        versions = await ctrl.versions("ytm_1", "ytmusic_1")

    assert len(versions) == 2
    assert {v.item_id for v in versions} == {"ytm_deluxe", "ytm_remaster"}


async def test_versions_leave_out_a_failing_provider(caplog: pytest.LogCaptureFixture) -> None:
    """
    A provider whose search fails is left out, while the other providers still list theirs.

    The incomplete listing is not cached, so the next request asks the providers again.
    """
    failing_provider = _make_provider("qqmusic_1", features={ProviderFeature.SEARCH})
    failing_provider.name = "QQ Music"
    spotify_provider = _make_provider("spotify_1", features={ProviderFeature.SEARCH})
    ctrl = _make_controller([failing_provider, spotify_provider])

    base_album = create_album("spotify_1", "album_1", name="Test Album", artist_name="Test Artist")
    other_version = create_album(
        "spotify_1", "album_2", name="Test Album (Deluxe)", artist_name="Test Artist"
    )

    async def _search(_search_query: str, provider_instance_id: str) -> list[Album]:
        if provider_instance_id == "qqmusic_1":
            # such as a validation error on a search response the service changed
            raise ValueError("unexpected search response")
        return [base_album, other_version]

    with (
        patch.object(ctrl, "get_provider_item", AsyncMock(return_value=base_album)),
        patch.object(ctrl, "search", AsyncMock(side_effect=_search)),
    ):
        versions = await ctrl.versions("album_1", "spotify_1")

    assert [version.item_id for version in versions] == ["album_2"]
    assert "Unable to find album versions on QQ Music" in caplog.text
    cast("AsyncMock", ctrl.mass.cache.set).assert_not_awaited()


async def test_versions_reuse_the_library_album_only_for_library_requests() -> None:
    """A provider lookup still uses its own edition even when a library album exists."""
    ctrl = _make_controller([])
    album = create_album("library", "42")
    copy = create_album("music_1", "a1")
    album.provider_mappings = copy.provider_mappings
    with (
        patch.object(ctrl, "get_visible_library_item_by_prov_id", AsyncMock(return_value=album)),
        patch.object(
            ctrl.mass.music, "resolve_visible_provider", return_value=_make_provider("music_1")
        ),
        patch.object(ctrl, "get_provider_item", AsyncMock(return_value=copy)) as fetch,
    ):
        await ctrl.versions("42", "library")
        fetch.assert_not_awaited()
        await ctrl.versions("a1", "music_1")
        fetch.assert_awaited_once_with("a1", "music_1")


async def test_linked_copies_precede_other_editions_and_are_paged_once() -> None:
    """A cached search and a specialized lookup can both include a linked copy."""
    first = _make_provider("music_1")
    second = _make_provider("music_2")
    ctrl = _make_controller([first, second])
    album = create_album("library", "42")
    one = create_album("music_1", "same")
    two = create_album("music_2", "same")
    album.provider_mappings = one.provider_mappings | two.provider_mappings
    next(iter(one.provider_mappings)).in_library = True
    deluxe = create_album("music_2", "new", name="Test Album Deluxe")
    cached = [one, deluxe]
    with (
        patch.object(ctrl, "get_visible_library_item_by_prov_id", AsyncMock(return_value=album)),
        patch.object(ctrl, "_cached_item_listing", AsyncMock(return_value=cached)),
    ):
        page = await ctrl.versions("42", "library", limit=2)
        assert [item.uri for item in page] == [one.uri, two.uri]
        assert all(len(item.provider_mappings) == 1 for item in page)
        assert await ctrl.versions("42", "library", offset=2) == [deluxe]
        assert await ctrl.versions("42", "library", search="Deluxe") == [deluxe]
        assert await ctrl.versions("same", "music_1") == [two, deluxe]
        opened = await ctrl.get("same", "music_2", allow_update_metadata=False)
        assert opened.uri == two.uri
        assert opened.provider_mappings == two.provider_mappings
    assert album.provider == "library"
    assert len(album.provider_mappings) == 2
    assert cached == [one, deluxe]


async def test_empty_search_shows_only_currently_visible_linked_accounts() -> None:
    """Changing account visibility between cache hits must not reveal a hidden account."""
    ctrl = _make_controller([_make_provider("a"), _make_provider("b")])
    album = create_album("library", "10")
    album.favorite = True
    album.provider_mappings = {
        mapping for name in ("a", "b", "c") for mapping in create_album(name, "1").provider_mappings
    }
    with (
        patch.object(ctrl, "get_visible_library_item_by_prov_id", AsyncMock(return_value=album)),
        patch.object(ctrl, "_cached_item_listing", AsyncMock(return_value=[])),
    ):
        assert [v.provider for v in await ctrl.versions("10", "library")] == ["a", "b"]
        with patch(f"{AlbumsController.__module__}.visible_playback_sources", return_value=["a"]):
            assert await ctrl.versions("10", "library") == []
