"""Tests for the hourly MusicBrainz link run and its trigger after a library sync."""

from __future__ import annotations

import asyncio
from time import time
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from uuid import NAMESPACE_URL, uuid5

import aiohttp
import pytest
from music_assistant_models.enums import (
    ArtistEntityType,
    EventType,
    ExternalID,
    MediaType,
    SortDirection,
    SortField,
    TaskStatus,
)
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.event import MassEvent
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemMetadata,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.media_items.metadata import LifeSpan

from music_assistant.constants import (
    DB_TABLE_ALBUMS,
    DB_TABLE_ARTISTS,
    DB_TABLE_EXTERNAL_ID_LOOKUP,
    DB_TABLE_TRACKS,
)
from music_assistant.controllers.metadata import MetaDataController
from music_assistant.controllers.metadata.constants import (
    CONF_LINK_PROVIDERS_VIA_MUSICBRAINZ,
    CONF_MUSICBRAINZ_LINKED_DOMAINS,
    CONF_THUMB_CACHE_MAX_SIZE,
    MUSICBRAINZ_LINK_AWAY_MARGIN,
    MUSICBRAINZ_LINK_BATCH_SIZE,
    MUSICBRAINZ_LINK_SYNC_DELAY,
    MUSICBRAINZ_LINK_TASK_ID,
    MUSICBRAINZ_RELINK_TASK_ID_PREFIX,
    REFRESH_INTERVAL,
)
from music_assistant.controllers.metadata.controller import (
    _albums_to_identify_query,
    _artists_to_identify_query,
    _LinkedProvider,
    _misses_musicbrainz_links,
    _relink_query,
    _tracks_to_identify_query,
)
from music_assistant.controllers.tasks import TasksController
from music_assistant.controllers.tasks.constants import TASK_UPDATE_TIMER_ID
from music_assistant.providers.musicbrainz.models import MusicBrainzArtist, MusicBrainzLifeSpan
from music_assistant.providers.musicbrainz.provider import MusicbrainzProvider
from tests.controllers.music.helpers import create_album, create_track

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator, Sequence

    from music_assistant.mass import MusicAssistant

_CONTROLLER = "music_assistant.controllers.metadata.controller"
_REPORT_FAILURE = f"{_CONTROLLER}.report_current_task_failure"
_PROGRESS_TEXT = f"{_CONTROLLER}.update_current_task_progress_text"
NOW = 1_700_000_000
RELEASE_ID = "5d9c6e8a-1c3b-4f2e-9a7d-2b8c4e6f0a11"
ARTIST_ID = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
OLD_ARTIST_ID = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c33"


@pytest.fixture(autouse=True)
def _no_pacing() -> Iterator[None]:
    """Run the link run without the pause between items."""
    with patch(f"{_CONTROLLER}.MUSICBRAINZ_LINK_ITEM_INTERVAL", 0):
        yield


@pytest.fixture
async def tasks_controller(mass_minimal: MusicAssistant) -> AsyncGenerator[TasksController]:
    """Set up the background tasks controller on a minimal Music Assistant instance."""
    controller = TasksController(mass_minimal)
    mass_minimal.tasks = controller
    await controller.setup(await mass_minimal.config.get_core_config(controller.domain))
    controller.initialized.set()
    try:
        yield controller
    finally:
        mass_minimal.cancel_timer(TASK_UPDATE_TIMER_ID)
        await controller.close()


# --------------------------------------------------------------------------- #
#  builders                                                                    #
# --------------------------------------------------------------------------- #


def _musicbrainz(rate_limited: bool = False) -> Mock:
    """Return a MusicBrainz provider stub reporting the given rate limit state."""
    musicbrainz = Mock()
    musicbrainz.rate_limited = rate_limited
    return musicbrainz


def _controller(
    *,
    linking: bool = True,
    musicbrainz: Mock | None = None,
    linked_domains: dict[str, int] | None = None,
    loaded_domains: Sequence[str] = (),
    unavailable_domains: Sequence[str] = (),
    enabled_domains: Sequence[str] = (),
    stub_link: bool = True,
) -> MetaDataController:
    """
    Return a bare MetaDataController with its library, config and providers stubbed.

    :param linking: The state of the provider linking toggle.
    :param musicbrainz: The MusicBrainz provider, a fresh stub when not given.
    :param linked_domains: The persisted map of linked provider domains to first-seen epochs,
        None when no run has persisted one yet.
    :param loaded_domains: Domains with an available music provider instance.
    :param unavailable_domains: Domains whose only music provider instance is unavailable.
    :param enabled_domains: Domains set up in the config, whether loaded or not.
    :param stub_link: Whether to replace the per-item link step by a stub.
    """
    ctrl = MetaDataController.__new__(MetaDataController)
    ctrl._corrupt_metadata_rows = {}
    ctrl._musicbrainz_link_summary = None
    ctrl.logger = Mock()
    ctrl.config = Mock()
    ctrl.config.get_value = lambda key, default=None: (
        linking if key == CONF_LINK_PROVIDERS_VIA_MUSICBRAINZ else default
    )
    mass = Mock()
    for controller in (mass.music.albums, mass.music.artists, mass.music.tracks):
        controller.get_library_items_by_query = AsyncMock(return_value=[])
        controller.update_item_in_library = AsyncMock()
    mass.music.active_sync_tasks = []
    # every queued item is still in the library unless a test says otherwise
    mass.music.get_controller.return_value.get_library_item = AsyncMock()
    stored = (
        None
        if linked_domains is None
        else [f"{domain}:{seen}" for domain, seen in linked_domains.items()]
    )
    mass.config.get_raw_core_config_value = Mock(return_value=stored)
    mass.config.get = Mock(
        return_value={
            f"{domain}_1": {"domain": domain, "enabled": True} for domain in enabled_domains
        }
    )
    mass.music.get_provider_instances = _provider_instances(loaded_domains, unavailable_domains)
    mass.get_provider = Mock(return_value=musicbrainz or _musicbrainz())
    ctrl.mass = mass
    if stub_link:
        ctrl.link_item_to_musicbrainz = AsyncMock()  # type: ignore[method-assign]
    return ctrl


def _item(
    media_type: MediaType, item_id: str = "1", name: str = "Item", *, mbid: str | None = None
) -> Mock:
    """Build a lightweight stand-in for a library item."""
    item = Mock()
    item.item_id = item_id
    item.name = name
    item.media_type = media_type
    item.mbid = mbid
    item.provider_mappings = set()
    # what the (stubbed) link step leaves behind once it has looked the item up
    item.metadata.last_musicbrainz_lookup = NOW
    return item


def _albums(count: int) -> list[Mock]:
    """Build a batch of album stand-ins."""
    return [_item(MediaType.ALBUM, str(index), f"Album {index}") for index in range(count)]


def _queue(
    ctrl: MetaDataController,
    *,
    albums: Sequence[Mock] = (),
    artists: Sequence[Mock] = (),
    tracks: Sequence[Mock] = (),
    relink_albums: Sequence[Mock] = (),
    relink_artists: Sequence[Mock] = (),
) -> list[str]:
    """
    Stub the batch queries of a controller and return the phases queried, in order.

    :param albums: Albums the identify query returns; ``relink_albums`` those of a relink query.
    """
    queried: list[str] = []
    music = _mass(ctrl).music

    def _answer(name: str, items: Sequence[Mock], relink_items: Sequence[Mock]) -> AsyncMock:
        async def _query(**kwargs: Any) -> list[Mock]:
            params = kwargs.get("extra_query_params") or {}
            if "domain" in params:
                queried.append(f"relink {name} {params['domain']}")
                return list(relink_items)[: kwargs["limit"]]
            queried.append(name)
            return list(items)[: kwargs["limit"]]

        return AsyncMock(side_effect=_query)

    music.albums.get_library_items_by_query = _answer("albums", albums, relink_albums)
    music.artists.get_library_items_by_query = _answer("artists", artists, relink_artists)
    music.tracks.get_library_items_by_query = _answer("tracks", tracks, ())
    return queried


def _linked(ctrl: MetaDataController) -> AsyncMock:
    """Return the stubbed per-item link step of a controller."""
    return cast("AsyncMock", ctrl.link_item_to_musicbrainz)


def _logger(ctrl: MetaDataController) -> Mock:
    """Return the stubbed logger of a controller."""
    return cast("Mock", ctrl.logger)


def _mass(ctrl: MetaDataController) -> Mock:
    """Return the stubbed MusicAssistant instance of a controller."""
    return cast("Mock", ctrl.mass)


def _provider_instances(loaded: Sequence[str] = (), unavailable: Sequence[str] = ()) -> Mock:
    """
    Return a stand-in for the music provider instance lookup by domain.

    Like the real lookup, an unavailable instance only shows up when asked for.

    :param loaded: Domains with an available instance.
    :param unavailable: Domains whose only instance is unavailable.
    """

    def _instances(domain: str, return_unavailable: bool = False) -> list[Mock]:
        if domain in loaded:
            return [Mock(available=True)]
        if domain in unavailable and return_unavailable:
            return [Mock(available=False)]
        return []

    return Mock(side_effect=_instances)


# --------------------------------------------------------------------------- #
#  phases and budget                                                           #
# --------------------------------------------------------------------------- #


async def test_link_run_queries_the_phases_in_order_newest_first() -> None:
    """Albums, then artists, then tracks are selected by their queries, newest first."""
    ctrl = _controller()
    queried = _queue(ctrl)

    with patch(f"{_CONTROLLER}.time", return_value=float(NOW)):
        await ctrl._link_library_to_musicbrainz()

    assert queried == ["albums", "artists", "tracks"]
    music = _mass(ctrl).music
    for controller, query, params in (
        (music.albums, _albums_to_identify_query(), {"stale": NOW - REFRESH_INTERVAL}),
        (music.artists, _artists_to_identify_query(), {}),
        (music.tracks, _tracks_to_identify_query(), {}),
    ):
        controller.get_library_items_by_query.assert_awaited_once_with(
            limit=MUSICBRAINZ_LINK_BATCH_SIZE,
            sort_field=SortField.TIMESTAMP_ADDED,
            sort_direction=SortDirection.DESC,
            extra_query_parts=[query],
            extra_query_params=params,
            in_library_only=False,
        )


async def test_link_run_budget_carries_over_across_the_phases() -> None:
    """What the albums leave of the budget goes to the artists; an exhausted budget ends the run."""
    ctrl = _controller()
    queried = _queue(ctrl, albums=_albums(30), artists=_albums(30))

    await ctrl._link_library_to_musicbrainz()

    assert queried == ["albums", "artists"]
    artists_query = _mass(ctrl).music.artists.get_library_items_by_query
    assert artists_query.await_args.kwargs["limit"] == MUSICBRAINZ_LINK_BATCH_SIZE - 30
    assert _linked(ctrl).await_count == MUSICBRAINZ_LINK_BATCH_SIZE
    assert ctrl._musicbrainz_link_summary is not None
    assert ctrl._musicbrainz_link_summary["processed"] == {"albums": 30, "artists": 20}


async def test_link_run_with_an_empty_queue_is_a_noop() -> None:
    """Nothing to identify: no item is touched and the run still finishes cleanly."""
    ctrl = _controller()

    with patch(f"{_CONTROLLER}.update_current_task_progress") as progress:
        await ctrl._link_library_to_musicbrainz()

    _linked(ctrl).assert_not_awaited()
    progress.assert_called_once_with(100, "Processed 0 item(s)")
    assert ctrl._musicbrainz_link_summary is not None
    assert ctrl._musicbrainz_link_summary["processed"] == {}


async def test_link_run_summarizes_what_it_found_and_linked() -> None:
    """The run counts the items that gained a provider link and those MusicBrainz did not know."""
    ctrl = _controller()
    found = _item(MediaType.ALBUM, "1", "Linked", mbid=RELEASE_ID)
    unknown = _item(MediaType.ALBUM, "2", "Unknown")
    _queue(ctrl, albums=[found, unknown])

    async def _link(item: Mock) -> None:
        if item is found:
            item.provider_mappings.add(Mock())

    _linked(ctrl).side_effect = _link

    await ctrl._link_library_to_musicbrainz()

    assert ctrl._musicbrainz_link_summary is not None
    assert ctrl._musicbrainz_link_summary["linked"] == 1
    assert ctrl._musicbrainz_link_summary["not_found"] == 1
    assert ctrl._musicbrainz_link_summary["failed"] == 0
    assert ctrl._musicbrainz_link_summary["stopped_on_rate_limit"] is False


async def test_link_run_paces_between_items_but_not_around_the_last() -> None:
    """The pause separates two lookups; the first item starts right away and the last ends the run."""
    ctrl = _controller()
    _queue(ctrl, albums=_albums(3))

    with patch(f"{_CONTROLLER}.asyncio.sleep", AsyncMock()) as sleep:
        await ctrl._link_library_to_musicbrainz()

    assert sleep.await_count == 2


async def test_link_run_counts_its_progress_from_one() -> None:
    """The first item reads as item 1 of the batch, like the other scans."""
    ctrl = _controller()
    _queue(ctrl, albums=_albums(2))

    with patch(f"{_CONTROLLER}.update_current_task_progress_from_index") as progress:
        await ctrl._link_library_to_musicbrainz()

    assert [call.args[:2] for call in progress.call_args_list] == [
        (1, MUSICBRAINZ_LINK_BATCH_SIZE),
        (2, MUSICBRAINZ_LINK_BATCH_SIZE),
    ]


# --------------------------------------------------------------------------- #
#  failure isolation, rate limiting, waiting                                   #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "error",
    [
        MusicAssistantError("boom"),
        aiohttp.ClientError("connection reset"),
        TimeoutError("timed out"),
    ],
)
async def test_link_run_isolates_a_failing_item(error: Exception) -> None:
    """A failing item is reported and the rest of the batch is still processed."""
    ctrl = _controller()
    _queue(ctrl, albums=[_item(MediaType.ALBUM, "1", "Failing Album"), _albums(2)[1]])
    _linked(ctrl).side_effect = [error, None]

    with patch(_REPORT_FAILURE) as report_failure:
        await ctrl._link_library_to_musicbrainz()  # must not raise

    report_failure.assert_called_once_with(f"Failing Album: {error}")
    assert _linked(ctrl).await_count == 2
    assert ctrl._musicbrainz_link_summary is not None
    assert ctrl._musicbrainz_link_summary["failed"] == 1


async def test_link_run_reports_an_item_whose_lookup_gave_up() -> None:
    """An item left without its lookup marker is reported: it heads the next run again."""
    ctrl = _controller()
    stuck = _item(MediaType.ALBUM, "1", "Stuck Album")
    stuck.metadata.last_musicbrainz_lookup = None
    _queue(ctrl, albums=[stuck, _item(MediaType.ALBUM, "2", "Fine Album", mbid=RELEASE_ID)])

    with patch(_REPORT_FAILURE) as report_failure:
        await ctrl._link_library_to_musicbrainz()

    report_failure.assert_called_once_with("Stuck Album: lookup failed")
    assert ctrl._musicbrainz_link_summary is not None
    assert ctrl._musicbrainz_link_summary["processed"] == {"albums": 2}
    assert ctrl._musicbrainz_link_summary["failed"] == 1
    assert ctrl._musicbrainz_link_summary["not_found"] == 0


async def test_link_run_skips_an_item_that_left_the_library_during_the_run() -> None:
    """An item merged into another earlier in the run is skipped, neither linked nor failed."""
    ctrl = _controller()
    gone, kept = _albums(2)
    _queue(ctrl, albums=[gone, kept])
    _mass(ctrl).music.get_controller.return_value.get_library_item = AsyncMock(
        side_effect=[MediaNotFoundError("merged"), kept]
    )

    with patch(_REPORT_FAILURE) as report_failure:
        await ctrl._link_library_to_musicbrainz()

    _linked(ctrl).assert_awaited_once_with(kept)
    report_failure.assert_not_called()
    _logger(ctrl).warning.assert_not_called()
    assert ctrl._musicbrainz_link_summary is not None
    assert ctrl._musicbrainz_link_summary["processed"] == {"albums": 1}
    assert ctrl._musicbrainz_link_summary["failed"] == 0


async def test_link_run_stops_when_musicbrainz_starts_rate_limiting() -> None:
    """A cooldown armed mid-batch ends the run; the rest waits for the next run."""
    musicbrainz = _musicbrainz()
    type(musicbrainz).rate_limited = PropertyMock(side_effect=[False, True])
    ctrl = _controller(musicbrainz=musicbrainz)
    queried = _queue(ctrl, albums=_albums(3), artists=_albums(1))

    with patch(_PROGRESS_TEXT) as progress_text:
        await ctrl._link_library_to_musicbrainz()

    assert _linked(ctrl).await_count == 1
    assert queried == ["albums"]
    progress_text.assert_any_call("MusicBrainz is rate limiting, resuming next run")
    assert ctrl._musicbrainz_link_summary is not None
    assert ctrl._musicbrainz_link_summary["stopped_on_rate_limit"] is True


async def test_link_run_waits_while_a_library_sync_is_active() -> None:
    """A run during a sync does nothing; the completed sync queues it again."""
    ctrl = _controller()
    _mass(ctrl).music.active_sync_tasks = [Mock(), Mock()]
    queried = _queue(ctrl, albums=_albums(1))

    with patch(_PROGRESS_TEXT) as progress_text:
        await ctrl._link_library_to_musicbrainz()

    assert queried == []
    progress_text.assert_called_once_with("Waiting for music sync completion")
    _logger(ctrl).debug.assert_called_once_with(
        "MusicBrainz link run skipped, %d music sync task(s) pending or running", 2
    )
    _mass(ctrl).config.set_raw_core_config_value.assert_not_called()


async def test_link_run_with_linking_disabled_returns_early_and_keeps_the_domains() -> None:
    """With the toggle off nothing is selected and the persisted map is left as it is."""
    ctrl = _controller(linking=False, linked_domains={"spotify": 100}, loaded_domains=["spotify"])
    queried = _queue(ctrl, albums=_albums(1))

    with patch(_PROGRESS_TEXT) as progress_text:
        await ctrl._link_library_to_musicbrainz()

    assert queried == []
    progress_text.assert_called_once_with("Linking through MusicBrainz is disabled")
    _logger(ctrl).debug.assert_called_once_with(
        "MusicBrainz link run skipped, linking through MusicBrainz is disabled"
    )
    _mass(ctrl).config.set_raw_core_config_value.assert_not_called()


async def test_link_run_without_a_musicbrainz_provider_returns_early() -> None:
    """Without the MusicBrainz provider there is nothing to identify items with."""
    ctrl = _controller()
    _mass(ctrl).get_provider = Mock(return_value=None)
    queried = _queue(ctrl, albums=_albums(1))

    with patch(_PROGRESS_TEXT) as progress_text:
        await ctrl._link_library_to_musicbrainz()

    assert queried == []
    progress_text.assert_called_once_with("The MusicBrainz provider is not loaded")
    _logger(ctrl).debug.assert_called_once_with(
        "MusicBrainz link run skipped, the MusicBrainz provider is not loaded"
    )
    _mass(ctrl).config.set_raw_core_config_value.assert_not_called()


# --------------------------------------------------------------------------- #
#  relinking for a provider loaded later                                       #
# --------------------------------------------------------------------------- #


async def test_link_run_relinks_for_a_provider_loaded_since_the_previous_run() -> None:
    """A new provider starts now, one no longer loaded is dropped, and each kept gets a relink phase."""
    ctrl = _controller(
        linked_domains={"spotify": 100, "deezer": 200},
        loaded_domains=["tidal", "spotify", "filesystem_local"],
    )
    queried = _queue(ctrl)

    with patch(f"{_CONTROLLER}.time", return_value=float(NOW)):
        await ctrl._link_library_to_musicbrainz()

    _mass(ctrl).config.set_raw_core_config_value.assert_called_once_with(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, ["spotify:100", f"tidal:{NOW}"]
    )
    assert queried == [
        "albums",
        "artists",
        "tracks",
        "relink albums spotify",
        "relink artists spotify",
        "relink albums tidal",
        "relink artists tidal",
    ]
    relink_calls = [
        call.kwargs
        for call in _mass(ctrl).music.albums.get_library_items_by_query.await_args_list
        if "domain" in (call.kwargs["extra_query_params"] or {})
    ]
    assert relink_calls[0]["extra_query_parts"] == [
        _relink_query("albums", MediaType.ALBUM, ExternalID.MB_ALBUM)
    ]
    assert relink_calls[0]["extra_query_params"] == _LinkedProvider(100).query_params("spotify")
    assert relink_calls[1]["extra_query_params"] == _LinkedProvider(NOW).query_params("tidal")
    artist_relink = _mass(ctrl).music.artists.get_library_items_by_query.await_args_list[1]
    assert artist_relink.kwargs["extra_query_parts"] == [
        _relink_query("artists", MediaType.ARTIST, ExternalID.MB_ARTIST)
    ]


async def test_link_run_keeps_the_linked_domains_when_nothing_changed() -> None:
    """The persisted map is only rewritten when a provider came or went."""
    ctrl = _controller(linked_domains={"spotify": 100}, loaded_domains=["spotify"])
    _queue(ctrl)

    await ctrl._link_library_to_musicbrainz()

    _mass(ctrl).config.set_raw_core_config_value.assert_not_called()


@pytest.mark.parametrize("loaded", [True, False])
async def test_link_run_skips_a_provider_that_is_not_available(loaded: bool) -> None:
    """A provider that is set up but not available is remembered as away; the others are linked."""
    ctrl = _controller(
        linked_domains={"spotify": 100, "tidal": 200},
        loaded_domains=["spotify"],
        unavailable_domains=["tidal"] if loaded else [],
        enabled_domains=["spotify", "tidal"],
    )
    queried = _queue(ctrl, albums=_albums(1))

    with patch(f"{_CONTROLLER}.time", return_value=float(NOW)):
        await ctrl._link_library_to_musicbrainz()

    _linked(ctrl).assert_awaited_once()
    assert "relink albums spotify" in queried
    assert "relink albums tidal" not in queried
    _mass(ctrl).config.set_raw_core_config_value.assert_called_once_with(
        "metadata",
        CONF_MUSICBRAINZ_LINKED_DOMAINS,
        ["spotify:100", f"tidal:200:{NOW - MUSICBRAINZ_LINK_AWAY_MARGIN}"],
    )


@pytest.mark.parametrize(
    ("available", "still_waiting", "stored", "expected"),
    [
        pytest.param(False, 0, "tidal:200:300", None, id="still-away"),
        pytest.param(True, 0, "tidal:200:300", f"tidal:200:300:{NOW}", id="back"),
        pytest.param(True, 0, "tidal:200:300:400", None, id="back-before"),
        pytest.param(
            False,
            0,
            "tidal:200:300:400",
            f"tidal:200:{NOW - MUSICBRAINZ_LINK_AWAY_MARGIN}",
            id="away-again",
        ),
        pytest.param(False, 1, "tidal:200:300:400", "tidal:200:300", id="away-while-catching-up"),
    ],
)
async def test_link_run_tracks_when_a_provider_was_away(
    available: bool, still_waiting: int, stored: str, expected: str | None
) -> None:
    """The stored dates only change when a provider goes or comes back."""
    ctrl = _controller(
        linked_domains={}, loaded_domains=["tidal"] if available else [], enabled_domains=["tidal"]
    )
    _mass(ctrl).config.get_raw_core_config_value.return_value = [stored]
    _mass(ctrl).music.database.get_count_from_query = AsyncMock(return_value=still_waiting)
    _queue(ctrl)

    with patch(f"{_CONTROLLER}.time", return_value=float(NOW)):
        await ctrl._link_library_to_musicbrainz()

    store = _mass(ctrl).config.set_raw_core_config_value
    if expected is None:
        store.assert_not_called()
    else:
        store.assert_called_once_with("metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, [expected])


async def test_link_run_forgets_a_disabled_provider() -> None:
    """A provider that is still set up but disabled counts as removed, not as away."""
    ctrl = _controller(linked_domains={"spotify": 100, "tidal": 200}, loaded_domains=["spotify"])
    _mass(ctrl).config.get.return_value = {"tidal_1": {"domain": "tidal", "enabled": False}}
    _queue(ctrl)

    await ctrl._link_library_to_musicbrainz()

    _mass(ctrl).config.set_raw_core_config_value.assert_called_once_with(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, ["spotify:100"]
    )


async def test_new_provider_starts_once_it_is_available() -> None:
    """A provider set up after the first run is not recorded before it is available."""
    ctrl = _controller(linked_domains={}, enabled_domains=["spotify"])
    _queue(ctrl)

    await ctrl._link_library_to_musicbrainz()

    _mass(ctrl).config.set_raw_core_config_value.assert_not_called()


async def test_first_link_run_seeds_the_present_providers_with_zero() -> None:
    """Nothing persisted yet: the providers present start at 0, so no item predates them."""
    ctrl = _controller(loaded_domains=["spotify"])
    _queue(ctrl)

    with patch(f"{_CONTROLLER}.time", return_value=float(NOW)):
        await ctrl._link_library_to_musicbrainz()

    _mass(ctrl).config.set_raw_core_config_value.assert_called_once_with(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, ["spotify:0"]
    )
    relink = _mass(ctrl).music.albums.get_library_items_by_query.await_args_list[1]
    assert relink.kwargs["extra_query_params"] == _LinkedProvider(0).query_params("spotify")


async def test_first_link_run_without_a_linked_provider_persists_an_empty_map() -> None:
    """A first run without any linkable provider still leaves its mark for the next runs."""
    ctrl = _controller()
    _queue(ctrl)

    await ctrl._link_library_to_musicbrainz()

    _mass(ctrl).config.set_raw_core_config_value.assert_called_once_with(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, []
    )


async def test_link_run_starts_a_provider_loaded_after_the_first_run_now() -> None:
    """A provider loaded once the map exists starts now: all identified before it is relinked."""
    ctrl = _controller(linked_domains={}, loaded_domains=["spotify"])
    _queue(ctrl)

    with patch(f"{_CONTROLLER}.time", return_value=float(NOW)):
        await ctrl._link_library_to_musicbrainz()

    _mass(ctrl).config.set_raw_core_config_value.assert_called_once_with(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, [f"spotify:{NOW}"]
    )


async def test_link_run_skips_a_malformed_linked_domain_entry() -> None:
    """An entry without a usable epoch is dropped, so its provider starts over like a new one."""
    ctrl = _controller(
        linked_domains={"spotify": 100}, loaded_domains=["spotify", "deezer", "tidal"]
    )
    _mass(ctrl).config.get_raw_core_config_value.return_value = [
        "spotify:100",
        "deezer",
        "tidal:soon",
    ]
    _queue(ctrl)

    with patch(f"{_CONTROLLER}.time", return_value=float(NOW)):
        await ctrl._link_library_to_musicbrainz()  # must not raise

    _mass(ctrl).config.set_raw_core_config_value.assert_called_once_with(
        "metadata",
        CONF_MUSICBRAINZ_LINKED_DOMAINS,
        [f"deezer:{NOW}", "spotify:100", f"tidal:{NOW}"],
    )


# --------------------------------------------------------------------------- #
#  persistence of the linked domains                                           #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("entries", [["spotify:100"], []])
async def test_linked_domains_survive_a_core_config_save(
    metadata_controller: MetaDataController, entries: list[str]
) -> None:
    """The map is a declared, hidden setting, so saving the metadata settings carries it over."""
    mass = metadata_controller.mass
    mass.config.set_raw_core_config_value("metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, entries)

    await mass.config.save_core_config("metadata", {CONF_THUMB_CACHE_MAX_SIZE: 1000})

    assert (
        mass.config.get_raw_core_config_value("metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS)
        == entries
    )
    config = await mass.config.get_core_config("metadata")
    assert config.values[CONF_MUSICBRAINZ_LINKED_DOMAINS].hidden


# --------------------------------------------------------------------------- #
#  the per-item entry point                                                    #
# --------------------------------------------------------------------------- #


async def test_link_item_persists_an_album_without_touching_its_refresh_marker() -> None:
    """The identity step is stored through the album controller; the metadata refresh is not."""
    ctrl = _controller(stub_link=False)
    ctrl._link_album_to_musicbrainz = AsyncMock()  # type: ignore[method-assign]
    album = Album(
        item_id="1",
        provider="library",
        name="In Rainbows",
        provider_mappings=set(),
        metadata=MediaItemMetadata(last_refresh=123),
    )

    await ctrl.link_item_to_musicbrainz(album)

    ctrl._link_album_to_musicbrainz.assert_awaited_once_with(album)
    assert album.metadata.last_refresh == 123
    _mass(ctrl).music.albums.update_item_in_library.assert_awaited_once_with("1", album)


async def test_link_item_resolves_an_artists_musicbrainz_id_first() -> None:
    """An artist without a MusicBrainz id gets it resolved before it is linked and stored."""
    ctrl = _controller(stub_link=False)
    ctrl._get_artist_mbid = AsyncMock(return_value=(ARTIST_ID, False))  # type: ignore[method-assign]
    ctrl._link_artist_to_musicbrainz = AsyncMock()  # type: ignore[method-assign]
    _mass(ctrl).music.artists.merge_library_artists_by_mbid = AsyncMock(return_value=1)
    artist = Artist(item_id="1", provider="library", name="Radiohead", provider_mappings=set())

    await ctrl.link_item_to_musicbrainz(artist)

    assert artist.mbid == ARTIST_ID
    ctrl._link_artist_to_musicbrainz.assert_awaited_once_with(artist, follow_merged=True)
    _mass(ctrl).music.artists.update_item_in_library.assert_awaited_once_with("1", artist)
    _mass(ctrl).music.artists.merge_library_artists_by_mbid.assert_awaited_once_with(1, ARTIST_ID)


async def test_link_item_does_not_follow_an_artist_id_a_name_search_found() -> None:
    """An id only a name search found may be a namesake's, so a merge it leads to is not followed."""
    ctrl = _controller(stub_link=False)
    ctrl._get_artist_mbid = AsyncMock(return_value=(ARTIST_ID, True))  # type: ignore[method-assign]
    ctrl._link_artist_to_musicbrainz = AsyncMock()  # type: ignore[method-assign]
    _mass(ctrl).music.artists.merge_library_artists_by_mbid = AsyncMock(return_value=1)
    artist = Artist(item_id="1", provider="library", name="Radiohead", provider_mappings=set())

    await ctrl.link_item_to_musicbrainz(artist)

    ctrl._link_artist_to_musicbrainz.assert_awaited_once_with(artist, follow_merged=False)
    _mass(ctrl).music.artists.merge_library_artists_by_mbid.assert_not_awaited()


async def test_link_item_merges_the_library_artists_sharing_a_followed_id() -> None:
    """An artist that followed a merge is merged with the library artists holding the new id."""
    ctrl = _controller(stub_link=False)

    async def follow(artist: Artist, **_kwargs: Any) -> bool:
        artist.mbid = ARTIST_ID
        return False

    ctrl._link_artist_to_musicbrainz = AsyncMock(side_effect=follow)  # type: ignore[method-assign]
    _mass(ctrl).music.artists.merge_library_artists_by_mbid = AsyncMock(return_value=1)
    artist = Artist(
        item_id="1",
        provider="library",
        name="Radiohead",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, OLD_ARTIST_ID)},
    )

    await ctrl.link_item_to_musicbrainz(artist)

    ctrl._link_artist_to_musicbrainz.assert_awaited_once_with(artist, follow_merged=True)
    _mass(ctrl).music.artists.merge_library_artists_by_mbid.assert_awaited_once_with(1, ARTIST_ID)


async def test_link_item_persists_a_track() -> None:
    """A track goes through the track identity step and is stored through its controller."""
    ctrl = _controller(stub_link=False)
    ctrl._link_track_to_musicbrainz = AsyncMock()  # type: ignore[method-assign]
    track = Track(item_id="1", provider="library", name="15 Step", provider_mappings=set())

    await ctrl.link_item_to_musicbrainz(track)

    ctrl._link_track_to_musicbrainz.assert_awaited_once_with(track)
    _mass(ctrl).music.tracks.update_item_in_library.assert_awaited_once_with("1", track)


# --------------------------------------------------------------------------- #
#  diagnostics                                                                 #
# --------------------------------------------------------------------------- #


async def test_diagnostics_report_the_last_run_and_the_pending_counts() -> None:
    """Diagnostics carry the last run summary and how many items each phase still has."""
    ctrl = _controller()
    _mass(ctrl).music.database.get_count_from_query = AsyncMock(side_effect=[3, 2, 1])

    assert await ctrl.get_diagnostics() == {
        "musicbrainz_link": {
            "last_run": None,
            "pending": {"albums": 3, "artists": 2, "tracks": 1},
        }
    }


# --------------------------------------------------------------------------- #
#  the sync trigger                                                            #
# --------------------------------------------------------------------------- #


async def test_sync_completion_queues_the_link_run_after_a_delay(
    tasks_controller: TasksController, metadata_controller: MetaDataController
) -> None:
    """A completed sync queues the run only after a delay, which gives music providers time to load."""
    metadata_controller._register_maintenance_tasks()
    mass = metadata_controller.mass
    with patch.object(mass, "call_later", wraps=mass.call_later) as call_later:
        metadata_controller._on_music_sync_completed(
            MassEvent(event=EventType.MUSIC_SYNC_COMPLETED)
        )
    await asyncio.sleep(0)

    assert call_later.call_args.args[0] == MUSICBRAINZ_LINK_SYNC_DELAY
    assert tasks_controller.get_task(MUSICBRAINZ_LINK_TASK_ID).status == TaskStatus.IDLE
    mass.cancel_timer(call_later.call_args.kwargs["task_id"])


async def test_sync_completions_queue_the_link_run_once(
    tasks_controller: TasksController, metadata_controller: MetaDataController
) -> None:
    """Syncs completing shortly after each other queue one run, as does one during a run."""
    release = asyncio.Event()
    handler = AsyncMock(side_effect=release.wait)
    event = MassEvent(event=EventType.MUSIC_SYNC_COMPLETED)

    async def _wait_for(status: TaskStatus) -> None:
        deadline = asyncio.get_running_loop().time() + 2
        while tasks_controller.get_task(MUSICBRAINZ_LINK_TASK_ID).status != status:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)

    with (
        patch.object(metadata_controller, "_link_library_to_musicbrainz", handler),
        patch(f"{_CONTROLLER}.MUSICBRAINZ_LINK_SYNC_DELAY", 0.01),
    ):
        metadata_controller._register_maintenance_tasks()
        metadata_controller._on_music_sync_completed(event)
        metadata_controller._on_music_sync_completed(event)
        await _wait_for(TaskStatus.RUNNING)
        metadata_controller._on_music_sync_completed(event)
        # the delay of the last sync ends while the run is still going
        await asyncio.sleep(0.05)
        release.set()
        await _wait_for(TaskStatus.SUCCESS)

    assert handler.await_count == 1


# --------------------------------------------------------------------------- #
#  the selections, against real library rows                                   #
# --------------------------------------------------------------------------- #


async def _add_album(
    mass: MusicAssistant,
    name: str,
    *,
    looked_up: int | None,
    mbid: str | None = None,
    domains: Sequence[str] = ("qobuz",),
    artists: Sequence[Artist] = (),
    in_library: bool = True,
) -> Album:
    """Add an album row with the given MusicBrainz lookup marker, id and provider mappings."""
    return await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name=name,
            artists=UniqueList(artists),
            provider_mappings={
                ProviderMapping(
                    item_id=f"{domain}-{name}",
                    provider_domain=domain,
                    provider_instance=f"{domain}_1",
                    in_library=in_library,
                )
                for domain in domains
            },
            external_ids={(ExternalID.MB_ALBUM, mbid)} if mbid else set(),
            metadata=MediaItemMetadata(last_musicbrainz_lookup=looked_up),
        )
    )


async def _add_artist(
    mass: MusicAssistant,
    *,
    looked_up: int | None,
    name: str = "Radiohead",
    mbid: str | None = ARTIST_ID,
    in_library: bool = True,
    domains: Sequence[str] = ("qobuz",),
    refreshed: int | None = None,
) -> Artist:
    """Add an artist row with the given MusicBrainz lookup marker, id and provider mappings."""
    return await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name=name,
            provider_mappings={
                ProviderMapping(
                    item_id=f"{domain}-{name}",
                    provider_domain=domain,
                    provider_instance=f"{domain}_1",
                    in_library=in_library,
                )
                for domain in domains
            },
            external_ids={(ExternalID.MB_ARTIST, mbid)} if mbid else set(),
            metadata=MediaItemMetadata(last_musicbrainz_lookup=looked_up, last_refresh=refreshed),
        )
    )


async def _add_track(
    mass: MusicAssistant,
    name: str,
    album: Album,
    artist: Artist,
    *,
    in_library: bool,
    looked_up: int | None = None,
) -> Track:
    """Add a track row on the given album, credited to the given artist."""
    return await mass.music.tracks.add_item_to_library(
        Track(
            item_id="0",
            provider="library",
            name=name,
            album=album,
            artists=UniqueList([artist]),
            provider_mappings={
                ProviderMapping(
                    item_id=f"qobuz-{name}",
                    provider_domain="qobuz",
                    provider_instance="qobuz_1",
                    in_library=in_library,
                )
            },
            metadata=MediaItemMetadata(last_musicbrainz_lookup=looked_up),
        )
    )


async def _link_artist(mass: MusicAssistant, artist: Artist, details: MusicBrainzArtist) -> Artist:
    """Run the link step for a library artist against the given details and reload it."""
    with patch.object(
        MusicbrainzProvider, "get_artist_details", AsyncMock(return_value=details)
    ) as get_details:
        await mass.metadata.link_item_to_musicbrainz(artist)
    get_details.assert_awaited_once_with(ARTIST_ID)
    return await mass.music.artists.get_library_item(artist.item_id)


async def _linked_uris(mass: MusicAssistant) -> set[str]:
    """Run the link run against the real library and return the uris of the items it picked up."""
    with (
        patch.object(mass.metadata, "link_item_to_musicbrainz", AsyncMock()) as link,
        patch.object(
            type(mass.music), "active_sync_tasks", new_callable=PropertyMock, return_value=[]
        ),
        patch.object(
            MusicbrainzProvider, "rate_limited", new_callable=PropertyMock, return_value=False
        ),
    ):
        await mass.metadata._link_library_to_musicbrainz()
    return {call.args[0].uri for call in link.await_args_list}


async def _linked_ids(mass: MusicAssistant) -> set[str]:
    """Run the link run against the real library and return the item ids it picked up."""
    return {uri.rsplit("/", 1)[1] for uri in await _linked_uris(mass)}


async def test_link_run_selects_albums_by_their_lookup_marker(mass: MusicAssistant) -> None:
    """Never looked up: selected. Fresh: not. Stale: only while MusicBrainz did not know it."""
    now = int(time())
    stale = now - REFRESH_INTERVAL - 1
    never = await _add_album(mass, "Never", looked_up=None)
    await _add_album(mass, "Fresh", looked_up=now - 1)
    stale_unknown = await _add_album(mass, "Stale Unknown", looked_up=stale)
    await _add_album(mass, "Stale Known", looked_up=stale, mbid=RELEASE_ID)

    diagnostics = await mass.metadata.get_diagnostics()
    assert diagnostics is not None
    assert diagnostics["musicbrainz_link"] == {
        "last_run": None,
        "pending": {"albums": 2, "artists": 0, "tracks": 0},
    }

    assert await _linked_ids(mass) == {never.item_id, stale_unknown.item_id}


async def test_link_run_selects_the_album_a_library_track_hangs_on(mass: MusicAssistant) -> None:
    """An album outside the library is identified for its library track; a bare one is not."""
    artist = await _add_artist(mass, name="Portishead", looked_up=NOW, mbid=None, in_library=False)
    holder = await _add_album(mass, "Dummy", looked_up=None, artists=[artist], in_library=False)
    await _add_track(mass, "Roads", holder, artist, in_library=True)
    await _add_album(mass, "Third", looked_up=None, artists=[artist], in_library=False)

    diagnostics = await mass.metadata.get_diagnostics()
    assert diagnostics is not None
    assert diagnostics["musicbrainz_link"] == {
        "last_run": None,
        "pending": {"albums": 1, "artists": 0, "tracks": 0},
    }

    assert await _linked_uris(mass) == {holder.uri}


async def test_link_run_selects_the_artists_and_tracks_the_library_holds(
    mass: MusicAssistant,
) -> None:
    """An artist credited on a library album or track is identified, as is a library track."""
    now = int(time())
    track_artist = await _add_artist(
        mass, name="Beth Gibbons", looked_up=None, mbid=None, in_library=False
    )
    album_artist = await _add_artist(
        mass, name="Portishead", looked_up=None, mbid=None, in_library=False
    )
    bare_artist = await _add_artist(mass, name="Beak>", looked_up=None, mbid=None, in_library=False)
    # identified albums: their tracklists and credits name the tracks and artists
    holder = await _add_album(
        mass,
        "Out of Season",
        looked_up=now,
        mbid=RELEASE_ID,
        artists=[track_artist],
        in_library=False,
    )
    library_track = await _add_track(mass, "Mysteries", holder, track_artist, in_library=True)
    await _add_album(mass, "Dummy", looked_up=now, mbid=RELEASE_ID, artists=[album_artist])
    bare = await _add_album(
        mass, "Beak>", looked_up=now, mbid=RELEASE_ID, artists=[bare_artist], in_library=False
    )
    await _add_track(mass, "Backwell", bare, bare_artist, in_library=False)

    diagnostics = await mass.metadata.get_diagnostics()
    assert diagnostics is not None
    assert diagnostics["musicbrainz_link"] == {
        "last_run": None,
        "pending": {"albums": 0, "artists": 2, "tracks": 1},
    }

    assert await _linked_uris(mass) == {track_artist.uri, album_artist.uri, library_track.uri}


async def test_link_run_relinks_only_what_the_library_holds_or_hangs_on(
    mass: MusicAssistant,
) -> None:
    """An identified album outside the library is relinked only while a library track needs it."""
    now = int(time())
    artist = await _add_artist(mass, name="Portishead", looked_up=now, mbid=None, in_library=False)
    library = await _add_album(mass, "Library", looked_up=now - 20, mbid=RELEASE_ID)
    holder = await _add_album(
        mass, "Holder", looked_up=now - 20, mbid=RELEASE_ID, artists=[artist], in_library=False
    )
    await _add_track(mass, "Roads", holder, artist, in_library=True, looked_up=now)
    await _add_album(mass, "Bare", looked_up=now - 20, mbid=RELEASE_ID, in_library=False)
    mass.config.set_raw_core_config_value(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, [f"spotify:{now - 10}"]
    )

    with patch.object(mass.music, "get_provider_instances", _provider_instances(["spotify"])):
        linked = await _linked_uris(mass)

    assert linked == {library.uri, holder.uri}


async def test_link_run_relinks_identified_items_that_miss_a_new_providers_links(
    mass: MusicAssistant,
) -> None:
    """An identified item looked up before a provider was loaded is relinked, a mapped one not."""
    now = int(time())
    unlinked = await _add_album(mass, "Unlinked", looked_up=now - 20, mbid=RELEASE_ID)
    await _add_album(
        mass, "Mapped", looked_up=now - 20, mbid=RELEASE_ID, domains=("qobuz", "spotify")
    )
    await _add_album(mass, "Recent", looked_up=now, mbid=RELEASE_ID)
    artist = await _add_artist(mass, looked_up=now - 20)
    mass.config.set_raw_core_config_value(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, [f"spotify:{now - 10}"]
    )

    with patch.object(mass.music, "get_provider_instances", _provider_instances(["spotify"])):
        linked = await _linked_ids(mass)

    assert linked == {unlinked.item_id, artist.item_id}


async def test_first_link_run_against_an_identified_library_relinks_nothing(
    mass: MusicAssistant,
) -> None:
    """Items identified before the first run were linked as they were looked up: nothing is owed."""
    now = int(time())
    await _add_album(mass, "Identified", looked_up=now - 20, mbid=RELEASE_ID)
    await _add_artist(mass, looked_up=now - 20)

    with patch.object(mass.music, "get_provider_instances", _provider_instances(["spotify"])):
        linked = await _linked_ids(mass)

    assert linked == set()
    assert mass.config.get_raw_core_config_value("metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS) == [
        "spotify:0"
    ]


async def test_link_run_relinks_what_was_identified_while_a_provider_was_not_loaded(
    mass: MusicAssistant,
) -> None:
    """A provider that is not set up is dropped; back again, it relinks what was identified meanwhile."""
    mass.config.set_raw_core_config_value(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, ["spotify:0"]
    )
    with patch.object(mass.music, "get_provider_instances", _provider_instances()):
        assert await _linked_ids(mass) == set()
    assert mass.config.get_raw_core_config_value("metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS) == []
    unlinked = await _add_album(mass, "Unlinked", looked_up=NOW - 10, mbid=RELEASE_ID)
    await _add_album(
        mass, "Mapped", looked_up=NOW - 10, mbid=RELEASE_ID, domains=("qobuz", "spotify")
    )

    with (
        patch.object(mass.music, "get_provider_instances", _provider_instances(["spotify"])),
        patch(f"{_CONTROLLER}.time", return_value=float(NOW)),
    ):
        linked = await _linked_ids(mass)

    assert linked == {unlinked.item_id}
    assert mass.config.get_raw_core_config_value("metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS) == [
        f"spotify:{NOW}"
    ]


async def test_relink_query_selects_identified_items_never_looked_up(mass: MusicAssistant) -> None:
    """An id from tags leaves the marker unset; such an item was never linked and is selected."""
    now = int(time())
    tagged = await _add_album(mass, "Tagged", looked_up=None, mbid=RELEASE_ID)
    early = await _add_album(mass, "Early", looked_up=now - 20, mbid=RELEASE_ID)
    await _add_album(mass, "Late", looked_up=now, mbid=RELEASE_ID)
    await _add_album(mass, "Unidentified", looked_up=None)

    selected = await mass.music.albums.get_library_items_by_query(
        extra_query_parts=[_relink_query(DB_TABLE_ALBUMS, MediaType.ALBUM, ExternalID.MB_ALBUM)],
        extra_query_params=_LinkedProvider(now - 10).query_params("spotify"),
    )

    assert {album.item_id for album in selected} == {tagged.item_id, early.item_id}


async def test_link_item_stores_an_artists_type_and_life_span(mass: MusicAssistant) -> None:
    """The artist details the link step fetches leave the type and life span in the library."""
    artist = await _add_artist(mass, looked_up=None)
    details = MusicBrainzArtist(
        id=ARTIST_ID,
        name="Radiohead",
        sort_name="Radiohead",
        type="Group",
        life_span=MusicBrainzLifeSpan(begin="1985"),
    )

    stored = await _link_artist(mass, artist, details)

    assert stored.metadata.artist_entity_type == ArtistEntityType.GROUP
    assert stored.metadata.life_span == LifeSpan(begin="1985")


async def test_link_item_keeps_a_stored_life_span_musicbrainz_lacks(mass: MusicAssistant) -> None:
    """Artist details without a type or life span leave the stored values in the library."""
    artist = await _add_artist(mass, looked_up=None)
    artist.metadata.life_span = LifeSpan(begin="1985-01-01")
    artist.metadata.artist_entity_type = ArtistEntityType.GROUP
    await mass.music.artists.update_item_in_library(artist.item_id, artist)
    artist = await mass.music.artists.get_library_item(artist.item_id)
    details = MusicBrainzArtist(id=ARTIST_ID, name="Radiohead", sort_name="Radiohead")

    stored = await _link_artist(mass, artist, details)

    assert stored.metadata.artist_entity_type == ArtistEntityType.GROUP
    assert stored.metadata.life_span == LifeSpan(begin="1985-01-01")


# --------------------------------------------------------------------------- #
#  relink on access                                                            #
# --------------------------------------------------------------------------- #


def _relink_task_id(artist: Artist) -> str:
    """Return the id of the relink task of a library artist."""
    assert artist.uri is not None
    return f"{MUSICBRAINZ_RELINK_TASK_ID_PREFIX}_{uuid5(NAMESPACE_URL, artist.uri).hex}"


async def _open_artist(
    mass: MusicAssistant,
    artist: Artist,
    *,
    allow_update_metadata: bool = True,
    syncing: bool = False,
    rate_limited: bool = False,
) -> None:
    """Fetch a library artist the way opening its page does, with spotify loaded."""
    with (
        patch.object(mass.music, "get_provider_instances", _provider_instances(["spotify"])),
        patch.object(
            type(mass.music),
            "active_sync_tasks",
            new_callable=PropertyMock,
            return_value=[Mock()] if syncing else [],
        ),
        patch.object(
            MusicbrainzProvider,
            "rate_limited",
            new_callable=PropertyMock,
            return_value=rate_limited,
        ),
    ):
        await mass.music.artists.get(
            artist.item_id, "library", allow_update_metadata=allow_update_metadata
        )
        await _wait_for_task(mass, _relink_task_id(artist))


async def _wait_for_task(mass: MusicAssistant, task_id: str) -> None:
    """Wait until a background task, when it was queued, has finished."""
    for _ in range(200):
        task = next((task for task in mass.tasks.list_tasks() if task.id == task_id), None)
        if task is None or task.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"task {task_id} did not finish")


async def test_opening_an_artist_links_it_once_to_a_provider_loaded_since_its_lookup(
    mass: MusicAssistant,
) -> None:
    """An identified artist looked up before spotify was loaded is linked once on access."""
    now = int(time())
    artist = await _add_artist(mass, looked_up=now - 20, refreshed=now)
    mass.config.set_raw_core_config_value(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, [f"spotify:{now - 10}"]
    )
    details = MusicBrainzArtist(id=ARTIST_ID, name="Radiohead", sort_name="Radiohead")
    with (
        patch.object(
            MusicbrainzProvider, "get_artist_details", AsyncMock(return_value=details)
        ) as get_details,
        patch.object(mass.metadata, "update_metadata", AsyncMock()) as update_metadata,
    ):
        await _open_artist(mass, artist)
        await _open_artist(mass, artist)

    get_details.assert_awaited_once_with(ARTIST_ID)
    update_metadata.assert_not_called()
    stored = await mass.music.artists.get_library_item(artist.item_id)
    assert stored.metadata.last_musicbrainz_lookup is not None
    assert stored.metadata.last_musicbrainz_lookup > now - 10


async def test_opening_an_artist_twice_queues_one_relink(mass: MusicAssistant) -> None:
    """A second access while the relink is still pending does not queue another."""
    now = int(time())
    artist = await _add_artist(mass, looked_up=now - 20, refreshed=now)
    mass.config.set_raw_core_config_value(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, [f"spotify:{now - 10}"]
    )
    release = asyncio.Event()

    async def _link(_item: Artist) -> None:
        await release.wait()

    with patch.object(
        mass.metadata, "link_item_to_musicbrainz", AsyncMock(side_effect=_link)
    ) as link:
        with (
            patch.object(mass.music, "get_provider_instances", _provider_instances(["spotify"])),
            patch.object(
                type(mass.music), "active_sync_tasks", new_callable=PropertyMock, return_value=[]
            ),
            patch.object(
                MusicbrainzProvider, "rate_limited", new_callable=PropertyMock, return_value=False
            ),
        ):
            for _ in range(3):
                await mass.music.artists.get(artist.item_id, "library")
                await asyncio.sleep(0.05)
        release.set()
        await _wait_for_task(mass, _relink_task_id(artist))

    link.assert_awaited_once()


@pytest.mark.parametrize(
    ("artist_kwargs", "open_kwargs", "linked_domains", "linking"),
    [
        pytest.param({"domains": ("qobuz", "spotify")}, {}, "spotify:{seen}", True, id="mapped"),
        pytest.param({"mbid": None}, {}, "spotify:{seen}", True, id="unidentified"),
        pytest.param({"looked_up": "now"}, {}, "spotify:{seen}", True, id="looked-up-since"),
        pytest.param(
            {}, {"allow_update_metadata": False}, "spotify:{seen}", True, id="no-metadata-update"
        ),
        pytest.param({}, {}, "spotify:{seen}", False, id="linking-disabled"),
        pytest.param({}, {"syncing": True}, "spotify:{seen}", True, id="sync-active"),
        pytest.param({}, {"rate_limited": True}, "spotify:{seen}", True, id="rate-limited"),
        pytest.param({}, {}, "deezer:{seen}", True, id="provider-not-loaded"),
        pytest.param({}, {}, None, True, id="provider-not-recorded-yet"),
    ],
)
async def test_opening_an_artist_queues_no_relink(
    mass: MusicAssistant,
    artist_kwargs: dict[str, Any],
    open_kwargs: dict[str, Any],
    linked_domains: str | None,
    linking: bool,
) -> None:
    """An artist that misses no new provider's links, or may not be linked now, is left alone."""
    now = int(time())
    seen = now - 10
    kwargs: dict[str, Any] = {"looked_up": now - 20, "refreshed": now, **artist_kwargs}
    if kwargs["looked_up"] == "now":
        kwargs["looked_up"] = now
    artist = await _add_artist(mass, **kwargs)
    mass.config.set_raw_core_config_value(
        "metadata",
        CONF_MUSICBRAINZ_LINKED_DOMAINS,
        [linked_domains.format(seen=seen)] if linked_domains else [],
    )
    with (
        patch.object(
            type(mass.metadata),
            "link_providers_via_musicbrainz",
            new_callable=PropertyMock,
            return_value=linking,
        ),
        patch.object(mass.metadata, "link_item_to_musicbrainz", AsyncMock()) as link,
        patch.object(mass.metadata, "update_metadata", AsyncMock()) as update_metadata,
        patch.object(
            mass.tasks, "run_background_task", wraps=mass.tasks.run_background_task
        ) as run_background_task,
    ):
        await _open_artist(mass, artist, **open_kwargs)
        queued = [call.kwargs["task_id"] for call in run_background_task.call_args_list]

    assert _relink_task_id(artist) not in queued
    link.assert_not_called()
    update_metadata.assert_not_called()


async def test_opening_an_artist_due_for_a_refresh_refreshes_it_instead(
    mass: MusicAssistant,
) -> None:
    """An artist whose metadata refresh is due gets that refresh, which links it as well."""
    now = int(time())
    artist = await _add_artist(mass, looked_up=now - 20, refreshed=now - REFRESH_INTERVAL - 1)
    mass.config.set_raw_core_config_value(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, [f"spotify:{now - 10}"]
    )
    with (
        patch.object(mass.metadata, "link_item_to_musicbrainz", AsyncMock()) as link,
        patch.object(mass.metadata, "update_metadata", AsyncMock()) as update_metadata,
    ):
        await _open_artist(mass, artist)
        await _wait_for_task(mass, mass.metadata._get_metadata_lookup_task_id(str(artist.uri)))

    update_metadata.assert_awaited_once_with(artist.uri)
    link.assert_not_called()


async def test_relink_check_selects_what_the_relink_query_selects(mass: MusicAssistant) -> None:
    """The per-item relink check and the relink phase's query agree on every combination."""
    now = int(time())
    seen = now - 10
    provider = _LinkedProvider(seen, away_from=seen + 2, away_until=seen + 4)
    artists = [
        await _add_artist(
            mass, name=f"Artist {index}", mbid=mbid, looked_up=looked_up, domains=domains
        )
        for index, (mbid, looked_up, domains) in enumerate(
            (mbid, looked_up, domains)
            for mbid in (ARTIST_ID, None)
            for looked_up in (None, seen - 1, seen, seen + 1, seen + 2, seen + 4, seen + 5)
            for domains in (("qobuz",), ("qobuz", "spotify"))
        )
    ]

    selected = await mass.music.artists.get_library_items_by_query(
        extra_query_parts=[_relink_query(DB_TABLE_ARTISTS, MediaType.ARTIST, ExternalID.MB_ARTIST)],
        extra_query_params=provider.query_params("spotify"),
    )

    checked = {
        artist.item_id
        for artist in artists
        if _misses_musicbrainz_links(
            await mass.music.artists.get_library_item(artist.item_id), {"spotify": provider}
        )
    }
    assert {artist.item_id for artist in selected} == checked
    # identified, not mapped to spotify, looked up at or before it was seen, never or while it
    # was away
    assert len(checked) == 5


async def test_link_run_catches_up_on_what_was_looked_up_while_a_provider_was_away(
    mass: MusicAssistant,
) -> None:
    """Back from an outage, a provider is linked to the items looked up meanwhile, not to all."""
    mass.config.set("providers/spotify_1", {"domain": "spotify", "type": "music", "enabled": True})
    mass.config.set_raw_core_config_value(
        "metadata", CONF_MUSICBRAINZ_LINKED_DOMAINS, ["spotify:0"]
    )
    await _add_album(mass, "Before", looked_up=NOW - 3 * 3600, mbid=RELEASE_ID)

    async def _run(loaded: list[str], now: int) -> set[str]:
        with (
            patch.object(mass.music, "get_provider_instances", _provider_instances(loaded)),
            patch(f"{_CONTROLLER}.time", return_value=float(now)),
        ):
            return await _linked_ids(mass)

    assert await _run([], NOW) == set()
    meanwhile = await _add_album(mass, "Meanwhile", looked_up=NOW + 10, mbid=OLD_ARTIST_ID)
    assert await _run([], NOW + 86400) == set()
    assert await _run(["spotify"], NOW + 2 * 86400) == {meanwhile.item_id}
    # away again before that item was linked: the next catch-up still includes it
    assert await _run([], NOW + 3 * 86400) == set()
    assert await _run(["spotify"], NOW + 4 * 86400) == {meanwhile.item_id}


async def _add_album_track(
    mass: MusicAssistant, name: str, album: Album, isrc: str, recording: str | None = None
) -> Track:
    """Add a library track on the album, with its MusicBrainz recording id when given."""
    track = create_track("qobuz_1", name, name=name, isrc=isrc)
    track.album = album
    for mapping in track.provider_mappings:
        mapping.in_library = True
    if recording:
        track.add_external_id(ExternalID.MB_RECORDING, recording)
    return await mass.music.tracks.add_item_to_library(track)


async def test_link_run_selects_the_artists_and_tracks_of_identified_albums(
    mass: MusicAssistant,
) -> None:
    """The artists and tracks of an identified album are selected while they lack their own id."""
    identified = create_album(
        "qobuz_1",
        "identified",
        "Identified",
        "Identified Artist",
        external_ids={(ExternalID.MB_ALBUM, RELEASE_ID)},
    )
    unknown = create_album("qobuz_1", "unknown", "Unknown", "Unknown Artist")
    # the link run only works on what is in the library
    for mapping in (*identified.provider_mappings, *unknown.provider_mappings):
        mapping.in_library = True
    await mass.music.albums.add_item_to_library(identified)
    await mass.music.albums.add_item_to_library(unknown)
    selected_track = await _add_album_track(mass, "Plain", identified, "USRC17607831")
    await _add_album_track(
        mass, "Recorded", identified, "USRC17607832", "b1a9c0e9-d987-4042-ae91-78d6a3267d69"
    )
    await _add_album_track(mass, "Elsewhere", unknown, "USRC17607833")

    artists = await mass.music.artists.get_library_items_by_query(
        extra_query_parts=[_artists_to_identify_query()]
    )
    tracks = await mass.music.tracks.get_library_items_by_query(
        extra_query_parts=[_tracks_to_identify_query()]
    )

    assert [artist.name for artist in artists] == ["Identified Artist"]
    assert [track.item_id for track in tracks] == [selected_track.item_id]


async def test_link_run_looks_a_musicbrainz_id_up_by_its_item(mass: MusicAssistant) -> None:
    """The link run finds the MusicBrainz id of an item through the index on the item id."""
    # the test database has no table statistics, as on a new install
    plan = await mass.music.database.get_rows_from_query(
        f"EXPLAIN QUERY PLAN SELECT item_id FROM {DB_TABLE_TRACKS} "
        f"WHERE {_tracks_to_identify_query()}",
        limit=0,
    )

    lookups = [row["detail"] for row in plan if DB_TABLE_EXTERNAL_ID_LOOKUP in row["detail"]]
    assert lookups
    assert all(f"{DB_TABLE_EXTERNAL_ID_LOOKUP}_item_id_idx" in detail for detail in lookups)
