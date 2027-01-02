"""Tests for the background scan of local files that goes through a paired analysis worker."""

from __future__ import annotations

import asyncio
import contextlib
from collections import defaultdict
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat

import music_assistant.controllers.streams.audio_analysis as audio_analysis_mod
from music_assistant.constants import AnalysisSpeed
from music_assistant.controllers.streams import analysis_workers
from music_assistant.controllers.streams.audio_analysis import WORKER_SCAN_TASK_ID
from tests.controllers.streams import analysis_server_rig
from tests.controllers.streams.analysis_server_rig import (
    DOMAIN,
    OTHER,
    STREAM_CHUNKS,
    STREAM_FORMAT,
    VERSIONS,
    WORKER_ID,
    _Rig,
    _start,
    _until,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

# the in-process server that every test here talks to
rig = analysis_server_rig.rig

# the timer after which a worker that connected gets its scan
SETTLE_TIMER = f"{WORKER_SCAN_TASK_ID}_settle"
# the timer after which the worker of the rig, left without a link, is no longer connected
GONE_TIMER = analysis_workers._gone_timer_id(WORKER_ID)
# a second worker, which a test pairs
SECOND_WORKER_ID = "worker-2"


class _Library:
    """The local files a background scan finds: a track is decoded once the test lets it go."""

    def __init__(
        self,
        rig: _Rig,
        monkeypatch: pytest.MonkeyPatch,
        tracks: int,
        missing: tuple[str, ...] = (DOMAIN,),
    ) -> None:
        """
        Initialize the library on the server of the rig, which analyzes one track at a time.

        :param rig: The in-process server.
        :param monkeypatch: Pytest monkeypatch fixture.
        :param tracks: The number of tracks the scan finds.
        :param missing: The providers whose analysis every track misses.
        """
        self._rig = rig
        # the id of every track whose decoding started, in order
        self.decoding: list[str] = []
        self._may_go: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)
        controller = rig.controller
        self._tracks = [f"track-{i}" for i in range(tracks)]
        self._missing = missing
        self.find_candidates = AsyncMock(side_effect=self._find_candidates)
        monkeypatch.setattr(controller, "_find_candidates_missing_analysis", self.find_candidates)
        files = MagicMock(available=True)
        files.get_stream_details = AsyncMock(side_effect=self._get_stream_details)
        providers = {DOMAIN: rig.provider, OTHER: rig.other, "files": files}
        mass = cast("MagicMock", controller.mass)
        mass.get_provider.side_effect = lambda provider_id, **_: providers.get(provider_id)
        mass.streams.audio.get_media_stream = self._decode
        # at Fast the scan takes no rests, and on these cores it analyzes one track at a time
        monkeypatch.setattr(controller, "_get_analysis_speed", lambda: AnalysisSpeed.FAST)
        monkeypatch.setattr(controller, "playback_active", lambda: False)
        monkeypatch.setattr(controller, "_cpu_count", lambda: 2)
        monkeypatch.setattr(controller, "_aa_thread_budget", lambda: 2)
        monkeypatch.setattr(audio_analysis_mod, "DEFAULT_BACKGROUND_SCAN_CONCURRENCY", 1)

    @property
    def stored(self) -> list[tuple[str, str]]:
        """Return the track and the provider of every analysis that was stored, in order."""
        stored = self._rig.controller.set_audio_analysis.await_args_list  # type: ignore[attr-defined]
        return [(call.kwargs["item_id"], call.kwargs["aa_provider_domain"]) for call in stored]

    def let_go(self, item_id: str) -> None:
        """
        Let the decoding of a track go on to its end.

        :param item_id: The id of the track.
        """
        self._may_go[item_id].set()

    async def _find_candidates(
        self, versions: Mapping[str, int], limit: int
    ) -> list[dict[str, Any]]:
        missing = [domain for domain in self._missing if domain in versions]
        return [
            {"item_id": item_id, "provider_instance": "files", "missing_domains": [*missing]}
            for item_id in self._tracks
            if missing
        ]

    async def _get_stream_details(self, item_id: str, _media_type: MediaType) -> MagicMock:
        streamdetails = MagicMock()
        streamdetails.stream_type = StreamType.LOCAL_FILE
        streamdetails.path = f"/music/{item_id}.flac"
        streamdetails.uri = item_id
        streamdetails.item_id = item_id
        streamdetails.provider = "files"
        streamdetails.media_type = MediaType.TRACK
        streamdetails.duration = 3.0
        streamdetails.audio_format = AudioFormat(
            content_type=ContentType.FLAC,
            sample_rate=STREAM_FORMAT.sample_rate,
            bit_depth=STREAM_FORMAT.bit_depth,
            channels=STREAM_FORMAT.channels,
        )
        return streamdetails

    async def _decode(
        self, streamdetails: MagicMock, _pcm_format: AudioFormat, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        self.decoding.append(streamdetails.item_id)
        await self._may_go[streamdetails.item_id].wait()
        for chunk in STREAM_CHUNKS:
            yield chunk


async def _turns() -> None:
    """Let everything go on that does not wait for a link or for a track."""
    for _ in range(50):
        await asyncio.sleep(0)


async def _end(scan: asyncio.Future[None]) -> None:
    """End a scan that a test leaves underway."""
    scan.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await scan


async def _scan_until_a_track_waits(rig: _Rig, library: _Library) -> asyncio.Future[None]:
    """
    Start a nightly scan of two tracks with a worker that has one link, used for the first.

    :param rig: The in-process server.
    :param library: The library of two tracks.
    :returns: The scan, with its first track analyzed and the link of the worker gone with it.
    """
    await rig.connect_idle()
    scan = asyncio.ensure_future(rig.controller._run_nightly_scan())
    await _turns()
    assert library.decoding == ["track-0"]
    library.let_go("track-0")
    await _until(lambda: library.stored == [("track-0", DOMAIN)])
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    await _turns()
    return scan


async def test_scan_is_for_a_provider_that_a_connected_worker_runs(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider that does not analyze here is scanned for while a worker that runs it is up."""
    rig.provider.analyses_locally = False
    rig.other.analyses_locally = False
    library = _Library(rig, monkeypatch, tracks=0)

    await rig.controller._run_nightly_scan()

    library.find_candidates.assert_not_awaited()
    # the worker runs another version of the other provider than this server
    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN], OTHER: VERSIONS[OTHER] + 1})
    await rig.controller._run_nightly_scan()
    library.find_candidates.assert_awaited_once_with({DOMAIN: VERSIONS[DOMAIN]}, limit=0)


async def test_scanned_track_waits_for_a_link_of_the_worker(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track for a worker whose links are in use is analyzed on its next link, not here."""
    library = _Library(rig, monkeypatch, tracks=2)
    scan = await _scan_until_a_track_waits(rig, library)

    assert library.decoding == ["track-0"]
    assert not scan.done()
    await rig.connect_idle()
    await _turns()
    assert library.decoding == ["track-0", "track-1"]
    library.let_go("track-1")
    await scan
    await _until(lambda: library.stored == [("track-0", DOMAIN), ("track-1", DOMAIN)])
    assert rig.provider.started == []


@pytest.mark.parametrize("analyses_here", [True, False])
async def test_worker_that_leaves_ends_the_wait_for_its_link(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, analyses_here: bool
) -> None:
    """
    Once the worker is gone, a nightly scan analyzes its tracks here, on a server that can.

    :param rig: The in-process server.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param analyses_here: Whether the provider analyzes on this server.
    """
    rig.provider.analyses_locally = analyses_here
    library = _Library(rig, monkeypatch, tracks=2)
    scan = await _scan_until_a_track_waits(rig, library)
    assert library.decoding == ["track-0"]

    rig.fire_timer(GONE_TIMER)
    await _turns()

    library.let_go("track-1")
    await scan
    assert rig.provider.started == (["track-1"] if analyses_here else [])
    assert library.decoding == (["track-0", "track-1"] if analyses_here else ["track-0"])


async def test_scan_works_on_a_track_for_every_link(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan has as many tracks underway on a worker as the worker has links."""
    for _ in range(3):
        await rig.connect_idle()
    library = _Library(rig, monkeypatch, tracks=5)

    scan = asyncio.ensure_future(rig.controller._run_nightly_scan())
    await _turns()

    assert library.decoding == ["track-0", "track-1", "track-2"]
    await rig.connect_idle()
    await _turns()
    assert library.decoding == ["track-0", "track-1", "track-2", "track-3"]
    assert rig.provider.started == []
    await _end(scan)


async def test_worker_that_connects_during_a_scan_gets_its_tracks(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan that analyzes here hands the tracks that are left to a worker that connects."""
    library = _Library(rig, monkeypatch, tracks=2)
    scan = asyncio.ensure_future(rig.controller._run_nightly_scan())
    await _turns()
    assert rig.provider.started == ["track-0"]
    # the only link of the worker is taken by a track that plays
    await rig.connect_idle()
    await _start("playing", rig.provider)

    library.let_go("track-0")
    await _until(lambda: library.stored == [("track-0", DOMAIN)])
    await _turns()

    assert library.decoding == ["track-0"]
    await rig.connect_idle()
    await _turns()
    assert library.decoding == ["track-0", "track-1"]
    library.let_go("track-1")
    await scan
    assert rig.provider.started == ["track-0"]


async def test_worker_that_connects_starts_one_scan(rig: _Rig) -> None:
    """A worker gets a scan when it connects, not for every link it opens after that."""
    run_background_task = cast("MagicMock", rig.controller.mass).tasks.run_background_task
    await rig.connect_idle()
    await rig.connect_idle()

    assert SETTLE_TIMER in rig.timers
    rig.fire_timer(SETTLE_TIMER)

    run_background_task.assert_called_once()
    assert run_background_task.call_args.kwargs["task_id"] == WORKER_SCAN_TASK_ID
    assert run_background_task.call_args.kwargs["handler"] == rig.controller._run_worker_scan
    # the link it opens for its next track
    await rig.disconnect()
    await rig.connect_idle()
    assert SETTLE_TIMER not in rig.timers
    # it connects again after it was gone
    await rig.disconnect()
    rig.fire_timer(GONE_TIMER)
    await rig.connect_idle()
    assert SETTLE_TIMER in rig.timers


async def test_worker_that_connects_during_a_scan_gets_its_scan_after_it(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only one scan runs: the scan of a worker that connects during one starts once it ended."""
    run_background_task = cast("MagicMock", rig.controller.mass).tasks.run_background_task
    library = _Library(rig, monkeypatch, tracks=1)
    scan = asyncio.ensure_future(rig.controller._run_nightly_scan())
    await _turns()
    assert library.decoding == ["track-0"]

    await rig.connect_idle()
    rig.fire_timer(SETTLE_TIMER)
    # a scan for the workers that was started before this one
    await rig.controller._run_worker_scan()

    run_background_task.assert_not_called()
    library.find_candidates.assert_awaited_once()
    assert SETTLE_TIMER in rig.timers
    library.let_go("track-0")
    await scan
    rig.fire_timer(SETTLE_TIMER)
    run_background_task.assert_called_once()
    assert SETTLE_TIMER not in rig.timers


async def test_link_of_a_provider_that_a_worker_runs_already_asks_for_no_scan(rig: _Rig) -> None:
    """The next link of a worker, and a second worker that runs the same, start no scan."""
    second = rig.pool.add_worker(SECOND_WORKER_ID, "Second")
    await rig.connect_idle()
    del rig.timers[SETTLE_TIMER]

    await rig.connect_idle()
    await rig.connect({DOMAIN: VERSIONS[DOMAIN]}, worker_id=SECOND_WORKER_ID, key=second.key)
    await _until(lambda: bool(rig.pool.connections_of(SECOND_WORKER_ID)))

    assert SETTLE_TIMER not in rig.timers


async def test_provider_that_a_worker_has_loaded_asks_for_a_scan(rig: _Rig) -> None:
    """A worker that says hello with a provider it did not run before gets a scan for it."""
    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})
    del rig.timers[SETTLE_TIMER]

    await rig.connect_idle(VERSIONS)

    assert SETTLE_TIMER in rig.timers


async def test_provider_that_the_server_loads_after_its_worker_connected_gets_a_scan(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that connected before the server had its provider gets a scan once it loads."""
    mass = cast("MagicMock", rig.controller.mass)
    library = _Library(rig, monkeypatch, tracks=1)
    mass.get_providers.return_value = []
    await rig.connect_idle()
    rig.fire_timer(SETTLE_TIMER)
    await mass.tasks.run_background_task.call_args.kwargs["handler"]()
    library.find_candidates.assert_not_awaited()

    mass.get_providers.return_value = [rig.provider]
    await rig.controller.on_provider_loaded(rig.provider)

    assert SETTLE_TIMER in rig.timers
    rig.fire_timer(SETTLE_TIMER)
    assert mass.tasks.run_background_task.call_count == 2
    scan = asyncio.ensure_future(mass.tasks.run_background_task.call_args.kwargs["handler"]())
    await _turns()
    assert library.decoding == ["track-0"]
    library.let_go("track-0")
    await scan
    await _until(lambda: library.stored == [("track-0", DOMAIN)])
    assert rig.provider.started == []


async def test_provider_that_no_connected_worker_runs_asks_for_no_scan_when_it_loads(
    rig: _Rig,
) -> None:
    """A provider that loads on the server starts a scan only for a worker that runs it."""
    await rig.controller.on_provider_loaded(rig.provider)
    assert SETTLE_TIMER not in rig.timers
    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})
    del rig.timers[SETTLE_TIMER]

    await rig.controller.on_provider_loaded(rig.other)

    assert SETTLE_TIMER not in rig.timers


async def test_provider_that_a_worker_loads_during_its_scan_gets_a_scan_after_it(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan for the workers is followed by one for what a worker has loaded meanwhile."""
    run_background_task = cast("MagicMock", rig.controller.mass).tasks.run_background_task
    library = _Library(rig, monkeypatch, tracks=1)
    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})
    rig.fire_timer(SETTLE_TIMER)
    scan = asyncio.ensure_future(rig.controller._run_worker_scan())
    await _turns()
    assert library.decoding == ["track-0"]

    await rig.connect_idle(VERSIONS)
    assert SETTLE_TIMER in rig.timers
    rig.fire_timer(SETTLE_TIMER)

    assert run_background_task.call_count == 1
    library.let_go("track-0")
    await scan
    rig.fire_timer(SETTLE_TIMER)
    assert run_background_task.call_count == 2


async def test_worker_of_a_server_that_cannot_analyze_gets_its_scan_after_the_nightly_one(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nightly scan without the provider of a worker that connects is followed by its scan."""
    run_background_task = cast("MagicMock", rig.controller.mass).tasks.run_background_task
    rig.provider.analyses_locally = False
    library = _Library(rig, monkeypatch, tracks=1, missing=(DOMAIN, OTHER))
    nightly_scan = asyncio.ensure_future(rig.controller._run_nightly_scan())
    await _turns()
    library.find_candidates.assert_awaited_once_with({OTHER: VERSIONS[OTHER]}, limit=0)
    assert rig.other.started == ["track-0"]

    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})
    rig.fire_timer(SETTLE_TIMER)
    run_background_task.assert_not_called()
    library.let_go("track-0")
    await nightly_scan
    await _until(lambda: library.stored == [("track-0", OTHER)])

    assert SETTLE_TIMER in rig.timers
    rig.fire_timer(SETTLE_TIMER)
    await run_background_task.call_args.kwargs["handler"]()
    await _until(lambda: library.stored == [("track-0", OTHER), ("track-0", DOMAIN)])
    assert rig.provider.started == []


async def test_scan_for_the_workers_analyzes_nothing_here_when_a_worker_left_in_the_wait(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track that waits for a link is not analyzed here for the provider of a worker that left."""
    library = _Library(rig, monkeypatch, tracks=1, missing=(DOMAIN, OTHER))
    second = rig.pool.add_worker(SECOND_WORKER_ID, "Second")
    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})
    other_worker = await rig.connect(
        {OTHER: VERSIONS[OTHER]}, worker_id=SECOND_WORKER_ID, key=second.key
    )
    await _until(lambda: bool(rig.pool.connections_of(SECOND_WORKER_ID)))
    # the link of each worker is taken by a track that plays
    await _start("playing", rig.provider)
    await _start("plays as well", rig.other)
    scan = asyncio.ensure_future(rig.controller._run_worker_scan())
    await _turns()
    assert library.decoding == []

    await other_worker.link.close()
    await _until(lambda: not rig.pool.connections_of(SECOND_WORKER_ID))
    rig.fire_timer(analysis_workers._gone_timer_id(SECOND_WORKER_ID))
    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})
    await _turns()

    assert library.decoding == ["track-0"]
    assert rig.other.started == []
    library.let_go("track-0")
    await scan
    await _until(lambda: ("track-0", DOMAIN) in library.stored)
    assert library.stored == [("track-0", DOMAIN)]
    assert rig.provider.started == []


async def test_scan_for_the_workers_ends_when_the_worker_leaves(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan of a worker that connected analyzes nothing here and ends with its worker."""
    library = _Library(rig, monkeypatch, tracks=2, missing=(DOMAIN, OTHER))
    # a worker that does not run the other provider
    await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})

    scan = asyncio.ensure_future(rig.controller._run_worker_scan())
    await _turns()
    library.find_candidates.assert_awaited_once_with({DOMAIN: VERSIONS[DOMAIN]}, limit=0)
    library.let_go("track-0")
    await _until(lambda: library.stored == [("track-0", DOMAIN)])
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    await _turns()
    assert not scan.done()

    rig.fire_timer(GONE_TIMER)
    await _turns()

    assert library.decoding == ["track-0"]
    await scan
    assert rig.provider.started == []
    assert rig.other.started == []


async def test_nightly_scan_takes_over_from_a_scan_for_the_workers(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan for the workers starts no track once the nightly scan is due, which then runs."""
    library = _Library(rig, monkeypatch, tracks=2)
    await rig.connect_idle()
    worker_scan = asyncio.ensure_future(rig.controller._run_worker_scan())
    await _turns()
    assert library.decoding == ["track-0"]

    nightly_scan = asyncio.ensure_future(rig.controller._run_nightly_scan())
    # a link for the next track of the scan for the workers
    await rig.connect_idle()
    await _turns()

    assert library.decoding == ["track-0"]
    assert library.find_candidates.await_count == 1
    library.let_go("track-0")
    await worker_scan
    await _turns()
    assert library.find_candidates.await_count == 2
    await _end(nightly_scan)
