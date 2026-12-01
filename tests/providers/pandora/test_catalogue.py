"""Tests for the Pandora provider's catalogue lookups, search and album listings."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import Album, SearchResults, Track

from music_assistant.providers.pandora import provider as provider_module
from music_assistant.providers.pandora.constants import (
    CATALOG_ANNOTATE_ENDPOINT,
    CATALOG_DETAILS_ENDPOINT,
    RETRY_REASON_STREAM_VIOLATION,
    SOD_SEARCH_ENDPOINT,
    STATIONS_ENDPOINT,
)
from music_assistant.providers.pandora.provider import PandoraProvider, StreamViolationError

from .test_provider import STATION_ID, _provider, _stations, _tracks


def _catalogue_provider(on_demand: bool = True) -> tuple[PandoraProvider, dict[str, Any]]:
    """
    Build a provider whose cache is an in-memory dict, returned for tests to inspect.

    :param on_demand: Whether the account may play on demand.
    """
    provider = _provider()
    provider._on_demand_available = on_demand
    kept: dict[str, Any] = {}

    async def _get_with_freshness(key: str, **kwargs: Any) -> tuple[Any, bool, bool]:  # noqa: ARG001
        return kept.get(key), key in kept, key in kept

    async def _set(key: str, data: Any, **kwargs: Any) -> None:  # noqa: ARG001
        kept[key] = data

    def _create_task(target: Any, **kwargs: Any) -> asyncio.Task[Any]:  # noqa: ARG001
        return asyncio.create_task(target)

    provider.mass = Mock(create_task=_create_task)
    provider.mass.cache = Mock(
        get_with_freshness=AsyncMock(side_effect=_get_with_freshness),
        set=AsyncMock(side_effect=_set),
    )
    return provider, kept


_HYDRATED = {
    "TR:S0": {"pandoraId": "TR:S0", "albumId": "AL:900", "artistId": "AR:800"},
    "AL:900": {"pandoraId": "AL:900", "name": "Some Album"},
    "AR:800": {"pandoraId": "AR:800", "name": "Some Artist"},
}


def _annotating_provider(
    annotations: dict[str, Any] | None = None,
    on_demand: bool = True,
) -> tuple[PandoraProvider, list[dict[str, Any]]]:
    """
    Build a provider whose annotateObjects calls return a canned map.

    Returns the provider and a list recording each annotate request body, so a test can
    assert whether the call was made at all rather than only what came back.
    """
    provider, _ = _catalogue_provider(on_demand)
    annotate_calls: list[dict[str, Any]] = []

    async def _fake_api_request(
        method: str,  # noqa: ARG001
        url: str,
        data: dict[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG001
    ) -> dict[str, Any]:
        """Return canned fragment/annotate payloads instead of calling Pandora."""
        if url == CATALOG_ANNOTATE_ENDPOINT:
            annotate_calls.append(data or {})
            return dict(annotations or {})
        return {"tracks": _tracks()}

    provider._api_request = _fake_api_request  # type: ignore[method-assign, assignment]
    return provider, annotate_calls


def _breaking_provider(error: Exception) -> PandoraProvider:
    """Build an entitled provider whose annotate call raises the given error."""
    provider, _ = _annotating_provider(_HYDRATED)

    async def _failing_request(
        method: str,  # noqa: ARG001
        url: str,
        data: dict[str, Any] | None = None,  # noqa: ARG001
        **kwargs: Any,  # noqa: ARG001
    ) -> dict[str, Any]:
        if url == CATALOG_ANNOTATE_ENDPOINT:
            raise error
        return {"tracks": _tracks()}

    provider._api_request = _failing_request  # type: ignore[method-assign, assignment]
    return provider


async def test_entitled_account_hydrates_a_fragment() -> None:
    """One batched annotate call per fragment carries the catalogue ids the payload lacks."""
    provider, calls = _annotating_provider(_HYDRATED)
    await provider.get_dynamic_radio_tracks(STATION_ID)
    assert len(calls) == 1
    assert calls[0] == {
        "pandoraIds": [f"TR:S{index}" for index in range(4)],
        "annotateAlbumTracks": False,
    }
    fragment = provider._sessions[STATION_ID].current
    assert fragment is not None
    assert fragment.annotations == _HYDRATED


async def test_unentitled_account_does_not_hydrate() -> None:
    """Without on-demand, catalogue ids would only offer albums whose tracks cannot play."""
    provider, calls = _annotating_provider(_HYDRATED, on_demand=False)
    await provider.get_dynamic_radio_tracks(STATION_ID)
    assert calls == []
    fragment = provider._sessions[STATION_ID].current
    assert fragment is not None
    assert fragment.annotations == {}


async def test_unentitled_hydration_raises_and_logs_nothing() -> None:
    """
    Hydration answers for an unentitled account itself, rather than through the gated path.

    Routing it through the entitlement check would raise once per fragment fetch, and the
    degradation clause would then swallow that raise and log a warning for every station
    an unentitled listener plays.
    """
    provider, calls = _annotating_provider(_HYDRATED, on_demand=False)
    tracks = await provider.get_dynamic_radio_tracks(STATION_ID)
    assert [track.item_id for track in tracks] == [f"TR:S{index}" for index in range(4)]
    assert calls == []
    assert cast("Mock", provider.logger).warning.mock_calls == []


async def test_hydration_drops_a_non_record_value() -> None:
    """The map is keyed by id, but its values are not guaranteed to be records."""
    provider, _ = _annotating_provider({"TR:S0": None, "TR:S1": {"albumId": "AL:900"}})
    await provider.get_dynamic_radio_tracks(STATION_ID)
    fragment = provider._sessions[STATION_ID].current
    assert fragment is not None
    assert fragment.annotations == {"TR:S1": {"albumId": "AL:900"}}


async def test_failed_hydration_still_serves_the_station() -> None:
    """Hydration is metadata enrichment; losing it must not stop playback."""
    provider = _breaking_provider(InvalidDataError("annotate exploded"))
    tracks = await provider.get_dynamic_radio_tracks(STATION_ID)
    assert len(tracks) == 4
    fragment = provider._sessions[STATION_ID].current
    assert fragment is not None
    assert fragment.annotations == {}


@pytest.mark.parametrize(
    "error",
    [
        InvalidDataError("annotate exploded"),
        MediaNotFoundError("Pandora has no record for the id"),
        ProviderUnavailableError("Pandora server error"),
        ResourceTemporarilyUnavailable("Pandora service issue"),
        TimeoutError("annotate timed out"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_hydration_degrades_for_each_caught_annotate_error(error: Exception) -> None:
    """
    Every type in _hydrate's except clause must degrade the station, not fail it.

    A 500, a rate limit or a timeout during hydration must not stop the station.
    """
    provider = _breaking_provider(error)
    tracks = await provider.get_dynamic_radio_tracks(STATION_ID)
    assert len(tracks) == 4
    fragment = provider._sessions[STATION_ID].current
    assert fragment is not None
    assert fragment.annotations == {}


async def test_hydration_does_not_swallow_an_auth_failure() -> None:
    """A login failure must surface, not degrade into a silently unhydrated station."""
    provider = _breaking_provider(LoginFailed("Pandora authentication failed after retry"))
    with pytest.raises(LoginFailed):
        await provider.get_dynamic_radio_tracks(STATION_ID)


async def test_hydration_never_takes_the_stream_over() -> None:
    """Enrichment must not fight the concurrent-stream limit: that stops another device."""
    provider, _ = _annotating_provider(_HYDRATED)
    reasons: list[frozenset[str]] = []

    async def _recording_request(
        method: str,  # noqa: ARG001
        url: str,
        data: dict[str, Any] | None = None,
        exhausted_retry_reasons: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        if url == CATALOG_ANNOTATE_ENDPOINT:
            reasons.append(exhausted_retry_reasons)
            requested = (data or {}).get("pandoraIds") or []
            return {item_id: {"name": "Some Artist"} for item_id in requested}
        return {"tracks": _tracks()}

    provider._api_request = _recording_request  # type: ignore[method-assign]
    await provider.get_dynamic_radio_tracks(STATION_ID)
    # an id no fragment annotated is the only route left that still calls out
    await provider.get_artist("AR:not-in-any-fragment")
    assert reasons == [frozenset({RETRY_REASON_STREAM_VIOLATION})] * 2


async def test_hydrated_track_uses_catalogue_album_and_artist_ids() -> None:
    """An entitled account's album and artist are the ids the catalogue uses everywhere."""
    provider, _ = _annotating_provider(_HYDRATED)
    tracks = await provider.get_dynamic_radio_tracks(STATION_ID)
    assert tracks[0].album is not None
    assert tracks[0].album.item_id == "AL:900"
    assert tracks[0].artists[0].item_id == "AR:800"
    # only TR:S0 was annotated: the rest keep the unhydrated fallbacks, track by track
    fallbacks = [track.album.item_id for track in tracks[1:] if track.album]
    assert fallbacks == ["TR:S1", "TR:S2", "TR:S3"]
    assert {track.artists[0].item_id for track in tracks[1:]} == {"Some Artist"}


async def test_unhydrated_track_keeps_todays_album_and_artist() -> None:
    """Without entitlement the album stays track-scoped and the artist name-keyed."""
    provider, _ = _annotating_provider(_HYDRATED, on_demand=False)
    tracks = await provider.get_dynamic_radio_tracks(STATION_ID)
    assert tracks[0].album is not None
    assert tracks[0].album.item_id == "TR:S0"
    assert tracks[0].artists[0].item_id == "Some Artist"


async def test_catalogue_album_is_resolvable_by_id() -> None:
    """An AL: id offered on a track must resolve, or the track offers a dead link."""
    provider, _ = _annotating_provider(_HYDRATED)
    album = await provider.get_album("AL:900")
    assert album.item_id == "AL:900"
    assert album.name == "Some Album"


async def test_catalogue_artist_is_resolvable_by_id() -> None:
    """An AR: id must resolve to the artist's name, not to the id as a name."""
    provider, _ = _annotating_provider(_HYDRATED)
    artist = await provider.get_artist("AR:800")
    assert artist.item_id == "AR:800"
    assert artist.name == "Some Artist"


async def test_unknown_catalogue_id_is_refused() -> None:
    """Pandora returning no record is a missing item, not an empty one."""
    provider, _ = _annotating_provider({})
    with pytest.raises(MediaNotFoundError):
        await provider.get_artist("AR:does-not-exist")


async def test_unentitled_account_is_refused_a_persisted_catalogue_album() -> None:
    """
    A library row can outlive the entitlement that created it.

    Music Assistant persists library rows, so an `AL:` id minted while an account was
    entitled can still be requested after the subscription lapses. No fragment holds it in
    this fresh provider, so the lookup would otherwise fall through to a live annotate call.
    """
    provider, calls = _annotating_provider(_HYDRATED, on_demand=False)
    with pytest.raises(ProviderPermissionDenied):
        await provider.get_album("AL:900")
    assert calls == []


async def test_unentitled_account_is_refused_a_persisted_catalogue_artist() -> None:
    """Same as the album case above, but for a persisted `AR:` id."""
    provider, calls = _annotating_provider(_HYDRATED, on_demand=False)
    with pytest.raises(ProviderPermissionDenied):
        await provider.get_artist("AR:800")
    assert calls == []


async def test_catalogue_album_reuses_a_hydrated_fragments_record() -> None:
    """Hydration already fetched this record; MA resolves albums per item, so do not refetch."""
    provider, calls = _annotating_provider(_HYDRATED)
    await provider.get_dynamic_radio_tracks(STATION_ID)
    calls.clear()
    album = await provider.get_album("AL:900")
    assert album.item_id == "AL:900"
    assert album.name == "Some Album"
    assert calls == []


async def test_catalogue_artist_reuses_a_hydrated_fragments_record() -> None:
    """Same for artists: one batched call per fragment must not become one call per item."""
    provider, calls = _annotating_provider(_HYDRATED)
    await provider.get_dynamic_radio_tracks(STATION_ID)
    calls.clear()
    artist = await provider.get_artist("AR:800")
    assert artist.item_id == "AR:800"
    assert artist.name == "Some Artist"
    assert calls == []


async def test_hydrated_track_matches_radio_tracks_identity() -> None:
    """A hydrated track resolves to the same album and artist by either entry point."""
    provider, _ = _annotating_provider(_HYDRATED)
    listed = (await provider.get_dynamic_radio_tracks(STATION_ID))[0]
    looked_up = await provider.get_track("TR:S0")
    assert looked_up.album is not None
    assert listed.album is not None
    assert looked_up.album.item_id == listed.album.item_id == "AL:900"
    assert looked_up.artists[0].item_id == listed.artists[0].item_id == "AR:800"


async def test_get_track_from_a_fragment_makes_no_catalogue_call() -> None:
    """The fragment already describes the track, and Music Assistant resolves items one by one."""
    provider, calls = _annotating_provider(_HYDRATED)
    await provider.get_dynamic_radio_tracks(STATION_ID)
    calls.clear()
    track = await provider.get_track("TR:S0")
    assert track.name == "Song 0"
    assert calls == []


# A catalogue track and the siblings annotateObjects returns alongside it, unasked: the
# measured response carried 18 records for 6 requested track ids.
_CATALOGUE_TRACK: dict[str, Any] = {
    "TR:1809020": {
        "pandoraId": "TR:1809020",
        "name": "Catalogue Song",
        "duration": 214,
        "albumId": "AL:157378",
        "artistId": "AR:346031",
    },
    "AL:157378": {
        "pandoraId": "AL:157378",
        "name": "Catalogue Album",
        "artistId": "AR:346031",
    },
    "AR:346031": {"pandoraId": "AR:346031", "name": "Catalogue Artist"},
}


async def test_get_track_resolves_a_catalogue_id_no_fragment_holds() -> None:
    """A track found by search is addressed by id alone, so this is its only route to resolve."""
    provider, _ = _annotating_provider(_CATALOGUE_TRACK)
    track = await provider.get_track("TR:1809020")
    assert track.item_id == "TR:1809020"
    assert track.name == "Catalogue Song"
    assert track.duration == 214


async def test_a_looked_up_catalogue_track_carries_its_album_and_artist() -> None:
    """
    A looked-up catalogue track carries its album and artist from the same response.

    Music Assistant refuses to add an artist-less track to the library, so this decides
    whether a Pandora search result can be favourited at all.
    """
    provider, calls = _annotating_provider(_CATALOGUE_TRACK)
    track = await provider.get_track("TR:1809020")
    assert track.album is not None
    assert track.album.item_id == "AL:157378"
    assert track.album.name == "Catalogue Album"
    assert [artist.item_id for artist in track.artists] == ["AR:346031"]
    assert track.artists[0].name == "Catalogue Artist"
    assert len(calls) == 1


async def test_a_cached_catalogue_track_carries_its_album_and_artist() -> None:
    """The record already in hand came with its siblings, and must resolve to the same track."""
    provider, calls = _annotating_provider({**_HYDRATED, **_CATALOGUE_TRACK})
    await provider.get_dynamic_radio_tracks(STATION_ID)
    calls.clear()
    track = await provider.get_track("TR:1809020")
    assert track.album is not None
    assert track.album.item_id == "AL:157378"
    assert track.album.name == "Catalogue Album"
    assert [artist.item_id for artist in track.artists] == ["AR:346031"]
    assert calls == []


async def test_a_looked_up_catalogue_album_carries_its_artist() -> None:
    """An album with no artists can never match the same album from another provider."""
    provider, _ = _annotating_provider(_CATALOGUE_TRACK)
    album = await provider.get_album("AL:157378")
    assert album.item_id == "AL:157378"
    assert [artist.item_id for artist in album.artists] == ["AR:346031"]
    assert album.artists[0].name == "Catalogue Artist"


async def test_get_track_reuses_an_already_fetched_record() -> None:
    """A record already in hand is not fetched again, as for albums and artists above."""
    record = {"pandoraId": "TR:X9", "name": "Catalogue Song"}
    provider, calls = _annotating_provider({**_HYDRATED, "TR:X9": record})
    await provider.get_dynamic_radio_tracks(STATION_ID)
    calls.clear()
    track = await provider.get_track("TR:X9")
    assert track.name == "Catalogue Song"
    assert calls == []


async def test_unentitled_account_is_refused_a_catalogue_track() -> None:
    """A track this account cannot play must be refused by name, not looked up first."""
    provider, calls = _annotating_provider(_HYDRATED, on_demand=False)
    with pytest.raises(MediaNotFoundError, match="not found"):
        await provider.get_track("TR:1809020")
    assert calls == []


def _two_station_provider() -> tuple[PandoraProvider, dict[str, Any]]:
    """
    Build a provider whose annotate answer can be switched between two station fetches.

    Returns the provider and the mutable map its annotate call reads, so a test can leave
    one station unhydrated and hydrate the next.
    """
    provider, _ = _annotating_provider(_HYDRATED)
    records: dict[str, Any] = {}

    async def _switchable_request(
        method: str,  # noqa: ARG001
        url: str,
        data: dict[str, Any] | None = None,  # noqa: ARG001
        **kwargs: Any,  # noqa: ARG001
    ) -> dict[str, Any]:
        if url == CATALOG_ANNOTATE_ENDPOINT:
            return dict(records)
        return {"tracks": _tracks()}

    provider._api_request = _switchable_request  # type: ignore[method-assign, assignment]
    return provider, records


_SUPERSEDED = {
    "TR:S0": {"pandoraId": "TR:S0", "albumId": "AL:700", "artistId": "AR:600"},
    "AL:900": {"pandoraId": "AL:900", "name": "Superseded Album"},
}


async def _hydrate_two_stations(
    provider: PandoraProvider,
    records: dict[str, Any],
    first: dict[str, Any],
    second: dict[str, Any],
    older: str,
) -> None:
    """Fetch station-a then station-b with the given records, then age one of them."""
    records.clear()
    records.update(first)
    await provider.get_dynamic_radio_tracks("station-a")
    records.clear()
    records.update(second)
    await provider.get_dynamic_radio_tracks("station-b")
    fragment = provider._sessions[older].current
    assert fragment is not None
    fragment.fetched_at -= 60


async def test_freshest_annotations_decide_the_album_and_artist() -> None:
    """
    A song must not resolve to two different albums depending on session insertion order.

    Two stations annotating the same song used to be decided by dict order; the freshest
    fetch is Pandora's latest answer for it and decides both the track's identity and the
    record an album lookup reuses.
    """
    provider, records = _two_station_provider()
    await _hydrate_two_stations(provider, records, _SUPERSEDED, _HYDRATED, older="station-a")
    track = await provider.get_track("TR:S0")
    assert track.album is not None
    assert track.album.item_id == "AL:900"
    assert track.artists[0].item_id == "AR:800"
    assert (await provider.get_album("AL:900")).name == "Some Album"


async def test_freshest_annotations_win_regardless_of_session_order() -> None:
    """
    The freshest-annotations rule must not coincide only with insertion order.

    The test above degrades the first-inserted session, so a regression to any
    insertion-order rule would still pass it. Here station-a is inserted first and holds
    the freshest annotations, while station-b, inserted second, is the superseded one.
    """
    provider, records = _two_station_provider()
    await _hydrate_two_stations(provider, records, _HYDRATED, _SUPERSEDED, older="station-b")
    track = await provider.get_track("TR:S0")
    assert track.album is not None
    assert track.album.item_id == "AL:900"
    assert track.artists[0].item_id == "AR:800"
    assert (await provider.get_album("AL:900")).name == "Some Album"


async def test_a_looked_up_record_is_not_fetched_again() -> None:
    """A repeated lookup is answered from the cache, not from Pandora."""
    provider, calls = _annotating_provider(_CATALOGUE_TRACK)
    await provider.get_track("TR:1809020")
    await asyncio.sleep(0)
    assert (await provider.get_track("TR:1809020")).name == "Catalogue Song"
    assert len(calls) == 1


async def test_a_cached_record_is_withheld_once_the_entitlement_lapses() -> None:
    """The entitlement is checked before the cache, so a lapsed account is refused."""
    provider, _ = _annotating_provider(_CATALOGUE_TRACK)
    await provider.get_track("TR:1809020")
    await asyncio.sleep(0)
    provider._on_demand_available = False
    with pytest.raises(MediaNotFoundError, match="not found"):
        await provider.get_track("TR:1809020")


async def test_station_keyed_ids_still_resolve_for_an_on_demand_account() -> None:
    """Library rows stored before catalogue ids hold a track id and an artist name."""
    provider, _ = _annotating_provider(_HYDRATED)
    await provider.get_dynamic_radio_tracks(STATION_ID)
    assert (await provider.get_album("TR:S0")).item_id == "TR:S0"
    assert [track.item_id for track in await provider.get_album_tracks("TR:S0")] == ["TR:S0"]
    assert (await provider.get_artist("Some Artist")).item_id == "Some Artist"


async def test_an_empty_query_reaches_neither_lookup() -> None:
    """An empty query returns nothing, even for an on-demand account asking for tracks."""
    provider = _provider(stations=_stations(["Coldplay Radio"]))
    provider._on_demand_available = True
    calls: list[str] = []
    inner = provider._api_request

    async def _recording_api_request(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        """Record the endpoint before delegating."""
        calls.append(url)
        return await inner(method, url, **kwargs)

    provider._api_request = _recording_api_request  # type: ignore[method-assign, assignment]
    results = await provider.search("  ", [MediaType.RADIO, MediaType.TRACK, MediaType.ALBUM])
    assert results == SearchResults()
    assert calls == []


_CATALOGUE_RESULTS = ["TR:100", "AL:157378", "AR:346031", "TR:101"]

_CATALOGUE_ANNOTATIONS: dict[str, Any] = {
    "TR:100": {
        "pandoraId": "TR:100",
        "name": "Playable Song",
        "albumId": "AL:157378",
        "artistId": "AR:346031",
        "duration": 232,
        "isrc": "GBAYE0601498",
        "rightsInfo": {"hasInteractive": True},
    },
    "TR:101": {
        "pandoraId": "TR:101",
        "name": "Station Only Song",
        "albumId": "AL:157378",
        "artistId": "AR:346031",
        "duration": 199,
        "rightsInfo": {"hasInteractive": False},
    },
    "AL:157378": {"pandoraId": "AL:157378", "name": "Some Album", "artistId": "AR:346031"},
    "AR:346031": {"pandoraId": "AR:346031", "name": "Some Artist"},
}


def _searching_provider(
    on_demand: bool = True,
    stations: list[dict[str, Any]] | None = None,
) -> tuple[PandoraProvider, list[dict[str, Any]]]:
    """
    Build a provider whose getStations and sod/search calls return canned payloads.

    Returns the provider and a list recording each catalogue request body, so a test can
    assert the call was never made at all rather than only that nothing came back.
    """
    provider, _ = _catalogue_provider(on_demand)
    catalogue_calls: list[dict[str, Any]] = []
    station_list = _stations(["Coldplay Radio"]) if stations is None else stations

    async def _fake_api_request(
        method: str,  # noqa: ARG001
        url: str,
        data: dict[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG001
    ) -> dict[str, Any]:
        """Return canned station/catalogue payloads instead of calling Pandora."""
        if url == STATIONS_ENDPOINT:
            return {"stations": station_list}
        if url == SOD_SEARCH_ENDPOINT:
            catalogue_calls.append(data or {})
            return {
                "results": list(_CATALOGUE_RESULTS),
                "annotations": dict(_CATALOGUE_ANNOTATIONS),
                "searchToken": "search-token",
            }
        raise AssertionError(f"unexpected endpoint {url}")

    provider._api_request = _fake_api_request  # type: ignore[method-assign, assignment]
    return provider, catalogue_calls


async def test_entitled_search_returns_catalogue_tracks_and_albums() -> None:
    """An account that can play on demand searches Pandora's catalogue, not just its own."""
    provider, calls = _searching_provider()
    results = await provider.search("coldplay", [MediaType.TRACK, MediaType.ALBUM])
    assert len(calls) == 1
    assert [track.item_id for track in results.tracks] == ["TR:100"]
    assert [album.item_id for album in results.albums] == ["AL:157378"]
    track = cast("Track", results.tracks[0])
    assert track.name == "Playable Song"
    assert track.duration == 232
    assert track.album is not None
    assert track.album.name == "Some Album"
    assert track.artists[0].item_id == "AR:346031"


async def test_a_searched_album_carries_its_artist() -> None:
    """The AR: record is already in the search response, and an artist-less album never matches."""
    provider, _ = _searching_provider()
    results = await provider.search("coldplay", [MediaType.ALBUM])
    album = cast("Album", results.albums[0])
    assert [artist.item_id for artist in album.artists] == ["AR:346031"]
    assert album.artists[0].name == "Some Artist"


async def test_search_drops_a_track_the_account_cannot_play() -> None:
    """A result without hasInteractive would fail on click, so it never becomes a result."""
    provider, _ = _searching_provider()
    results = await provider.search("coldplay", [MediaType.TRACK])
    assert [track.item_id for track in results.tracks] == ["TR:100"]


async def test_search_returns_only_the_types_that_were_asked_for() -> None:
    """
    Pandora answers a track search with albums and artists too, and core does not filter them.

    Returning an album to a track-only search puts a result in front of the user that the
    caller never asked for, from a search whose count was spent on tracks.
    """
    provider, _ = _searching_provider()
    tracks_only = await provider.search("coldplay", [MediaType.TRACK])
    assert tracks_only.albums == []
    albums_only = await provider.search("coldplay", [MediaType.ALBUM])
    assert albums_only.tracks == []
    assert [album.item_id for album in albums_only.albums] == ["AL:157378"]


async def test_search_does_not_return_artists() -> None:
    """The response carries AR: records, but this provider has no artist page to open."""
    provider, _ = _searching_provider()
    results = await provider.search(
        "coldplay", [MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST]
    )
    assert results.artists == []


async def test_unentitled_search_returns_stations_and_makes_no_catalogue_call() -> None:
    """A listener who cannot play a catalogue track must not be offered one."""
    provider, calls = _searching_provider(on_demand=False)
    results = await provider.search("coldplay", [MediaType.RADIO, MediaType.TRACK])
    assert [radio.name for radio in results.radio] == ["Coldplay Radio"]
    assert results.tracks == []
    assert results.albums == []
    assert calls == []


async def test_entitled_search_still_returns_stations() -> None:
    """Catalogue results sit alongside the account's own stations, not instead of them."""
    provider, _ = _searching_provider()
    results = await provider.search("coldplay", [MediaType.RADIO, MediaType.TRACK])
    assert [radio.name for radio in results.radio] == ["Coldplay Radio"]
    assert [track.item_id for track in results.tracks] == ["TR:100"]


async def test_radio_only_search_makes_no_catalogue_call() -> None:
    """Nothing in a radio-only search needs the catalogue, entitled or not."""
    provider, calls = _searching_provider()
    results = await provider.search("coldplay", [MediaType.RADIO])
    assert [radio.name for radio in results.radio] == ["Coldplay Radio"]
    assert calls == []


async def test_catalogue_search_sends_the_measured_body() -> None:
    """The body was measured against the live API; extra keys are guesses, not evidence."""
    provider, calls = _searching_provider()
    await provider.search("coldplay", [MediaType.TRACK, MediaType.ALBUM], limit=10)
    assert calls == [{"query": "coldplay", "types": ["TR", "AL"], "count": 10, "annotate": True}]


async def test_catalogue_search_asks_only_for_the_requested_types() -> None:
    """A track-only search must not spend the result count on albums."""
    provider, calls = _searching_provider()
    await provider.search("coldplay", [MediaType.TRACK])
    assert calls[0]["types"] == ["TR"]


async def test_catalogue_search_never_takes_the_stream_over() -> None:
    """Searching the catalogue is metadata: taking the stream over would stop another device."""
    reasons: list[frozenset[str]] = []

    async def _recording_request(
        method: str,  # noqa: ARG001
        url: str,  # noqa: ARG001
        data: dict[str, Any] | None = None,  # noqa: ARG001
        exhausted_retry_reasons: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        reasons.append(exhausted_retry_reasons)
        return {"results": [], "annotations": {}}

    provider, _ = _searching_provider()
    provider._api_request = _recording_request  # type: ignore[method-assign]
    await provider.search("coldplay", [MediaType.TRACK])
    assert reasons == [frozenset({RETRY_REASON_STREAM_VIOLATION})]


async def test_a_repeated_search_is_answered_from_the_cache() -> None:
    """The same query must not reach Pandora twice."""
    provider, calls = _searching_provider()
    await provider.search("coldplay", [MediaType.TRACK])
    await asyncio.sleep(0)
    results = await provider.search("coldplay", [MediaType.TRACK])
    assert [track.item_id for track in results.tracks] == ["TR:100"]
    assert len(calls) == 1


_ALBUM_ID = "AL:1728"
# Pandora lists an album's tracks newest-id-first, which is also playing order: the ids
# descend while the track numbers ascend. Anything that sorts this listing shows it wrong.
_ALBUM_TRACK_IDS = ("TR:21356", "TR:21355", "TR:21354")

_ALBUM_TRACKS: dict[str, Any] = {
    track_id: {
        "pandoraId": track_id,
        "name": f"Album Song {number}",
        "trackNumber": number,
        "duration": 160 + number,
        "albumId": _ALBUM_ID,
        "artistId": "AR:6089",
        "rightsInfo": {"hasInteractive": True},
    }
    for number, track_id in enumerate(_ALBUM_TRACK_IDS, start=1)
}

_ALBUM_SIBLINGS: dict[str, Any] = {
    _ALBUM_ID: {
        "pandoraId": _ALBUM_ID,
        "name": "Double Live",
        "artistId": "AR:6089",
        "tracks": list(_ALBUM_TRACK_IDS),
    },
    "AR:6089": {"pandoraId": "AR:6089", "name": "Garth Brooks"},
}


def _detailing_provider(
    details: dict[str, Any],
    annotated: dict[str, Any] | None = None,
    on_demand: bool = True,
) -> tuple[PandoraProvider, list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Build a provider whose getDetails and annotateObjects answers are canned separately.

    Returns the provider and one recording list per endpoint, so a test can assert how many
    calls an album listing cost as well as what it produced.

    :param details: The annotations map getDetails answers with.
    :param annotated: The records annotateObjects holds; it answers only for ids it is asked
        for, so a test can leave a track unhydrated by both endpoints.
    """
    provider, _ = _catalogue_provider(on_demand)
    details_calls: list[dict[str, Any]] = []
    annotate_calls: list[dict[str, Any]] = []

    async def _fake_api_request(
        method: str,  # noqa: ARG001
        url: str,
        data: dict[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG001
    ) -> dict[str, Any]:
        """Return canned catalogue payloads instead of calling Pandora."""
        if url == CATALOG_DETAILS_ENDPOINT:
            details_calls.append(data or {})
            return {"annotations": dict(details)}
        if url == CATALOG_ANNOTATE_ENDPOINT:
            annotate_calls.append(data or {})
            held = annotated or {}
            return {
                item_id: held[item_id]
                for item_id in (data or {}).get("pandoraIds") or []
                if item_id in held
            }
        raise AssertionError(f"unexpected endpoint {url}")

    provider._api_request = _fake_api_request  # type: ignore[method-assign, assignment]
    return provider, details_calls, annotate_calls


async def test_album_tracks_come_from_the_details_response_alone_when_it_hydrates_them() -> None:
    """If getDetails already carries every record, listing the album costs exactly one call."""
    provider, details_calls, annotate_calls = _detailing_provider(
        {**_ALBUM_SIBLINGS, **_ALBUM_TRACKS}
    )
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == list(_ALBUM_TRACK_IDS)
    assert len(details_calls) == 1
    assert annotate_calls == []


async def test_album_tracks_pandora_did_not_hydrate_are_fetched_in_one_batch() -> None:
    """Tracks getDetails did not hydrate are fetched in one batched call."""
    provider, details_calls, annotate_calls = _detailing_provider(_ALBUM_SIBLINGS, _ALBUM_TRACKS)
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == list(_ALBUM_TRACK_IDS)
    assert len(details_calls) == 1
    assert annotate_calls == [{"pandoraIds": list(_ALBUM_TRACK_IDS), "annotateAlbumTracks": False}]


async def test_album_tracks_batch_only_the_records_the_details_response_lacks() -> None:
    """A partly hydrated response must widen the one follow-up call, not repeat the whole album."""
    provider, _, annotate_calls = _detailing_provider(
        {**_ALBUM_SIBLINGS, "TR:21355": _ALBUM_TRACKS["TR:21355"]}, _ALBUM_TRACKS
    )
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == list(_ALBUM_TRACK_IDS)
    assert len(annotate_calls) == 1
    assert annotate_calls[0]["pandoraIds"] == ["TR:21356", "TR:21354"]


async def test_album_tracks_keep_pandoras_order() -> None:
    """Pandora's order is the album's order; sorting by id would reverse this one."""
    provider, _, _ = _detailing_provider({**_ALBUM_SIBLINGS, **_ALBUM_TRACKS})
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.name for track in tracks] == ["Album Song 1", "Album Song 2", "Album Song 3"]
    assert [track.track_number for track in tracks] == [1, 2, 3]


async def test_album_tracks_carry_their_catalogue_identities() -> None:
    """An album track has to resolve and play by id, and to lead back to its album and artist."""
    provider, _, _ = _detailing_provider({**_ALBUM_SIBLINGS, **_ALBUM_TRACKS})
    track = (await provider.get_album_tracks(_ALBUM_ID))[0]
    assert track.item_id == "TR:21356"
    assert track.duration == 161
    assert track.album is not None
    assert track.album.item_id == _ALBUM_ID
    assert track.album.name == "Double Live"
    assert track.artists[0].item_id == "AR:6089"


async def test_album_tracks_drop_a_track_the_account_cannot_play() -> None:
    """The same rights check search applies: a listing entry that fails on click is not an entry."""
    unplayable = {**_ALBUM_TRACKS["TR:21355"], "rightsInfo": {"hasInteractive": False}}
    provider, _, _ = _detailing_provider(
        {**_ALBUM_SIBLINGS, **_ALBUM_TRACKS, "TR:21355": unplayable}
    )
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == ["TR:21356", "TR:21354"]


async def test_album_tracks_drop_a_track_whose_rights_are_null() -> None:
    """Pandora really does send `rightsInfo: null`; reading through it must not crash."""
    nulled = {**_ALBUM_TRACKS["TR:21355"], "rightsInfo": None}
    provider, _, _ = _detailing_provider({**_ALBUM_SIBLINGS, **_ALBUM_TRACKS, "TR:21355": nulled})
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == ["TR:21356", "TR:21354"]


_TRACKLESS_ALBUMS: dict[str, dict[str, Any]] = {
    "null": {**_ALBUM_SIBLINGS[_ALBUM_ID], "tracks": None},
    "absent": {key: value for key, value in _ALBUM_SIBLINGS[_ALBUM_ID].items() if key != "tracks"},
}


@pytest.mark.parametrize("album", list(_TRACKLESS_ALBUMS.values()), ids=list(_TRACKLESS_ALBUMS))
async def test_an_album_with_no_tracks_is_empty_rather_than_an_error(
    album: dict[str, Any],
) -> None:
    """
    An album record naming no tracks lists nothing, and asks Pandora nothing further.

    Pandora sends the key as null as readily as it omits it, and neither is a missing album.
    """
    provider, details_calls, annotate_calls = _detailing_provider({_ALBUM_ID: album})
    assert await provider.get_album_tracks(_ALBUM_ID) == []
    assert len(details_calls) == 1
    assert annotate_calls == []


async def test_album_tracks_drop_a_track_no_record_ever_arrived_for() -> None:
    """Neither endpoint answered for this id, so it cannot be described - or played."""
    listed = [*_ALBUM_TRACK_IDS, "TR:00000"]
    album = {**_ALBUM_SIBLINGS[_ALBUM_ID], "tracks": listed}
    provider, _, annotate_calls = _detailing_provider(
        {**_ALBUM_SIBLINGS, _ALBUM_ID: album, **_ALBUM_TRACKS}
    )
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == list(_ALBUM_TRACK_IDS)
    assert annotate_calls[0]["pandoraIds"] == ["TR:00000"]


async def test_album_tracks_send_the_measured_body() -> None:
    """This endpoint takes a single `pandoraId`; the batched annotator is the one taking a list."""
    provider, details_calls, _ = _detailing_provider({**_ALBUM_SIBLINGS, **_ALBUM_TRACKS})
    await provider.get_album_tracks(_ALBUM_ID)
    assert details_calls == [{"pandoraId": _ALBUM_ID}]


async def test_album_tracks_never_take_the_stream_over() -> None:
    """Listing an album is metadata: taking the stream over would stop another device."""
    reasons: list[frozenset[str]] = []

    async def _recording_request(
        method: str,  # noqa: ARG001
        url: str,  # noqa: ARG001
        data: dict[str, Any] | None = None,  # noqa: ARG001
        exhausted_retry_reasons: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        reasons.append(exhausted_retry_reasons)
        return {"annotations": {**_ALBUM_SIBLINGS, **_ALBUM_TRACKS}}

    provider, _, _ = _detailing_provider({})
    provider._api_request = _recording_request  # type: ignore[method-assign]
    await provider.get_album_tracks(_ALBUM_ID)
    assert reasons == [frozenset({RETRY_REASON_STREAM_VIOLATION})]


async def test_unknown_album_id_is_refused() -> None:
    """Pandora holding no record for the id is a missing album, not an empty one."""
    provider, _, _ = _detailing_provider({})
    with pytest.raises(MediaNotFoundError):
        await provider.get_album_tracks("AL:does-not-exist")


async def test_unentitled_account_is_refused_an_album_tracklist() -> None:
    """A library row outlives the entitlement that made it; its tracks still cannot play."""
    provider, details_calls, annotate_calls = _detailing_provider(
        {**_ALBUM_SIBLINGS, **_ALBUM_TRACKS}, on_demand=False
    )
    with pytest.raises(ProviderPermissionDenied, match="not available on this Pandora account"):
        await provider.get_album_tracks(_ALBUM_ID)
    assert details_calls == []
    assert annotate_calls == []


async def test_a_repeated_album_listing_is_answered_from_the_cache() -> None:
    """Opening the same album twice costs one request, not two."""
    provider, details_calls, _ = _detailing_provider({**_ALBUM_SIBLINGS, **_ALBUM_TRACKS})
    await provider.get_album_tracks(_ALBUM_ID)
    await asyncio.sleep(0)
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == list(_ALBUM_TRACK_IDS)
    assert len(details_calls) == 1


async def test_a_catalogue_track_plays_through_the_streaming_manager() -> None:
    """A track found in the catalogue is streamed by the on-demand manager, not a fragment."""
    provider, _, _ = _detailing_provider({**_ALBUM_SIBLINGS, **_ALBUM_TRACKS})
    track = (await provider.get_album_tracks(_ALBUM_ID))[0]
    resolve = AsyncMock()
    provider.streaming_manager.get_stream_details = resolve  # type: ignore[method-assign]
    await provider.get_stream_details(track.item_id, MediaType.TRACK)
    resolve.assert_awaited_once_with("TR:21356")


async def test_search_keeps_its_stations_when_the_catalogue_fails() -> None:
    """Station search worked before the catalogue did, and must not depend on it."""
    provider, _ = _searching_provider()
    provider._fetch_search_results = AsyncMock(  # type: ignore[method-assign]
        side_effect=ProviderUnavailableError("down")
    )
    results = await provider.search("coldplay", [MediaType.RADIO, MediaType.TRACK])
    assert [radio.name for radio in results.radio] == ["Coldplay Radio"]
    assert results.tracks == []
    with pytest.raises(ProviderUnavailableError):
        await provider.search("no such station", [MediaType.RADIO, MediaType.TRACK])


async def test_a_rate_limited_search_is_reported() -> None:
    """Core pauses a rate limited provider, so it has to hear about it."""
    provider, _ = _searching_provider()
    provider._fetch_search_results = AsyncMock(  # type: ignore[method-assign]
        side_effect=RateLimited("429")
    )
    with pytest.raises(RateLimited):
        await provider.search("coldplay", [MediaType.RADIO, MediaType.TRACK])


async def test_search_drops_an_album_the_account_cannot_play() -> None:
    """Every track of such an album would be left out of its listing."""
    provider, _ = _searching_provider()
    record = {**_CATALOGUE_ANNOTATIONS["AL:157378"], "rightsInfo": {"hasInteractive": False}}
    provider._fetch_search_results = AsyncMock(  # type: ignore[method-assign]
        return_value={"results": ["AL:157378"], "annotations": {"AL:157378": record}}
    )
    assert (await provider.search("coldplay", [MediaType.ALBUM])).albums == []


async def test_a_looked_up_track_without_rights_is_unavailable() -> None:
    """A library track whose rights were withdrawn must not look playable."""
    record = {**_CATALOGUE_TRACK["TR:1809020"], "rightsInfo": {"hasInteractive": False}}
    provider, _ = _annotating_provider({**_CATALOGUE_TRACK, "TR:1809020": record})
    assert (await provider.get_track("TR:1809020")).available is False


async def test_a_track_carries_its_disc_by_either_route() -> None:
    """A library row takes its disc from get_track, and must agree with the album listing."""
    record = {**_ALBUM_TRACKS["TR:21356"], "volumeNumber": 2}
    provider, _, _ = _detailing_provider(
        {**_ALBUM_SIBLINGS, **_ALBUM_TRACKS, "TR:21356": record}, {"TR:21356": record}
    )
    listed = (await provider.get_album_tracks(_ALBUM_ID))[0]
    looked_up = await provider.get_track("TR:21356")
    assert (listed.disc_number, looked_up.disc_number) == (2, 2)


async def test_a_multi_disc_album_fetches_the_discs_details_leaves_out() -> None:
    """Album details name no disc, so without another lookup the discs would interleave."""
    ids = ["TR:1", "TR:2", "TR:3", "TR:4"]
    details: dict[str, Any] = {
        track_id: {**_ALBUM_TRACKS["TR:21356"], "trackNumber": number}
        for track_id, number in zip(ids, [1, 2, 1, 2], strict=True)
    }
    volumes = zip(ids, [1, 1, 2, 2], strict=True)
    annotated = {
        track_id: {**details[track_id], "volumeNumber": disc} for track_id, disc in volumes
    }
    album = {**_ALBUM_SIBLINGS[_ALBUM_ID], "tracks": ids}
    provider, _, annotate_calls = _detailing_provider(
        {**_ALBUM_SIBLINGS, _ALBUM_ID: album, **details}, annotated
    )
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [(t.disc_number, t.track_number) for t in tracks] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert [call["pandoraIds"] for call in annotate_calls] == [ids]


@pytest.mark.parametrize(
    "answer",
    [
        ProviderUnavailableError("down"),
        {_ALBUM_ID: {"name": "Double Live"}},
        {"TR:1": {"volumeNumber": 1}, "TR:2": {"volumeNumber": 2}},
    ],
    ids=["failure", "album without tracks", "tracks without rights"],
)
async def test_a_disc_lookup_cannot_lose_a_complete_album(answer: Any) -> None:
    """Only disc numbers are taken from it, so nothing it lacks or breaks empties the listing."""
    record = {**_ALBUM_TRACKS["TR:21356"], "trackNumber": 1}
    album = {**_ALBUM_SIBLINGS[_ALBUM_ID], "tracks": ["TR:1", "TR:2"]}
    provider, _, _ = _detailing_provider(
        {**_ALBUM_SIBLINGS, _ALBUM_ID: album, "TR:1": record, "TR:2": record}
    )
    provider._annotate_objects = AsyncMock(side_effect=[answer])  # type: ignore[method-assign]
    tracks = await provider.get_album_tracks(_ALBUM_ID)
    assert [track.item_id for track in tracks] == ["TR:1", "TR:2"]


async def test_a_refused_login_leaves_no_unannotated_fragment() -> None:
    """Retaining it would serve the station ids the account does not use elsewhere."""
    provider = _breaking_provider(LoginFailed("refused"))
    with pytest.raises(LoginFailed):
        await provider.get_dynamic_radio_tracks(STATION_ID)
    assert provider._sessions[STATION_ID].current is None


async def test_a_track_names_its_artist_without_the_artists_record() -> None:
    """A compilation's tracks have artists of their own, and core refuses a track without one."""
    guest = {**_ALBUM_TRACKS["TR:21355"], "artistId": "AR:1", "artistName": "Guest"}
    provider, _, annotate_calls = _detailing_provider(
        {**_ALBUM_SIBLINGS, **_ALBUM_TRACKS, "TR:21355": guest}
    )
    artists = [track.artists[0] for track in await provider.get_album_tracks(_ALBUM_ID)]
    assert [(artist.item_id, artist.name) for artist in artists] == [
        ("AR:6089", "Garth Brooks"),
        ("AR:1", "Guest"),
        ("AR:6089", "Garth Brooks"),
    ]
    assert annotate_calls == []


async def test_concurrent_calls_share_one_annotated_fragment() -> None:
    """Both callers must see the same catalogue ids, from a single fragment."""
    provider, calls = _annotating_provider(_HYDRATED)
    request = provider._api_request

    async def _yielding_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0)
        return await request(*args, **kwargs)

    provider._api_request = _yielding_request  # type: ignore[method-assign]
    both = await asyncio.gather(
        provider.get_dynamic_radio_tracks(STATION_ID), provider.get_dynamic_radio_tracks(STATION_ID)
    )
    assert [tracks[0].album.item_id for tracks in both if tracks[0].album] == ["AL:900", "AL:900"]
    assert len(calls) == 1
    assert len(provider._sessions[STATION_ID].fragments) == 1


async def test_a_slow_annotate_request_does_not_hold_the_station_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fragment is served once the timeout passes, and only one is fetched meanwhile."""
    monkeypatch.setattr(provider_module, "ANNOTATE_TIMEOUT", 0.05)
    provider, _ = _annotating_provider(_HYDRATED)
    fragments = 0

    async def _hanging_request(
        method: str,  # noqa: ARG001
        url: str,
        **kwargs: Any,  # noqa: ARG001
    ) -> dict[str, Any]:
        nonlocal fragments
        if url == CATALOG_ANNOTATE_ENDPOINT:
            await asyncio.Event().wait()
        fragments += 1
        return {"tracks": _tracks()}

    provider._api_request = _hanging_request  # type: ignore[method-assign, assignment]
    first = asyncio.create_task(provider.get_dynamic_radio_tracks(STATION_ID))
    await asyncio.sleep(0)
    assert len(await provider.get_dynamic_radio_tracks(STATION_ID)) == 4
    assert len(await first) == 4
    assert fragments == 1


async def test_a_stream_held_by_another_device_is_named() -> None:
    """The user is pointed at the takeover button instead of losing the other device's stream."""
    provider, _ = _catalogue_provider()
    provider.streaming_manager.get_stream_details = AsyncMock(  # type: ignore[method-assign]
        side_effect=StreamViolationError("STREAM_VIOLATION")
    )
    with pytest.raises(AudioError, match="Take over stream"):
        await provider.get_stream_details("TR:1809020", MediaType.TRACK)
