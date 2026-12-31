"""Test that every request ytmusicapi sends to YouTube Music takes a slot of the throttler."""

import asyncio
import json
import threading
from collections.abc import Generator
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from music_assistant_models.errors import RetriesExhausted

from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    ThrottlerManager,
    request_priority,
)
from music_assistant.providers.ytmusic import helpers

HEADERS = {
    "cookie": "__Secure-3PAPISID=abc",
    "authorization": "SAPISIDHASH 123_abc",
    "x-origin": "https://music.youtube.com",
    "X-Goog-Visitor-Id": "visitor",
}


class FakeClock:
    """Virtual monotonic clock of the throttler, advanced by its sleeps."""

    def __init__(self) -> None:
        """Initialize."""
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        """Advance the clock instead of waiting."""
        self.now += seconds

    def monotonic(self) -> float:
        """Return the current virtual time."""
        return self.now


@pytest.fixture
def fake_clock() -> Generator[FakeClock]:
    """Run the throttler on a virtual clock, so its waits cost no wall time."""
    clock = FakeClock()
    with (
        patch("music_assistant.helpers.throttle_retry.asyncio.sleep", clock.sleep),
        patch("music_assistant.helpers.throttle_retry.time.monotonic", clock.monotonic),
    ):
        yield clock


class FakeYouTubeMusic:
    """Answers the requests of a library playlists listing of the given number of pages."""

    def __init__(self, pages: int, clock: FakeClock | None = None) -> None:
        """
        Initialize the fake.

        :param pages: Number of pages of the listing.
        :param clock: Clock to note the time of each request on.
        """
        self.pages = pages
        self.clock = clock
        self.events: list[str] = []
        self.request_times: list[float] = []
        self.first_request_sent = threading.Event()
        self.on_request: Any = None

    def send(self, request: Any, **kwargs: Any) -> requests.Response:
        """Answer a request with the page it asks for."""
        self.events.append("request")
        if self.clock is not None:
            self.request_times.append(self.clock.now)
        self.first_request_sent.set()
        if self.on_request is not None:
            self.on_request()
        ctoken = parse_qs(urlparse(request.url).query).get("ctoken")
        page = int(ctoken[0]) + 1 if ctoken else 0
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(self._page(page)).encode()
        return response

    def _page(self, page: int) -> dict[str, Any]:
        """Return the response of a page of the listing."""
        grid: dict[str, Any] = {"items": [_playlist_item(page)]}
        if page < self.pages - 1:
            grid["continuations"] = [{"nextContinuationData": {"continuation": str(page)}}]
        if page:
            return {"continuationContents": {"gridContinuation": grid}}
        # the first item of the first page is the "new playlist" button
        grid["items"].insert(0, {})
        tab = {"content": {"sectionListRenderer": {"contents": [{"gridRenderer": grid}]}}}
        return {"contents": {"singleColumnBrowseResultsRenderer": {"tabs": [{"tabRenderer": tab}]}}}


@pytest.mark.usefixtures("fake_clock")
@pytest.mark.parametrize("priority", [RequestPriority.LOW, RequestPriority.NORMAL])
async def test_every_page_of_a_library_walk_takes_a_slot(priority: RequestPriority) -> None:
    """Each page request of a walk waits for a slot of its own, at the priority of the caller."""
    youtube = FakeYouTubeMusic(pages=4)
    throttler = helpers._YTMusicGate.throttler.throttler
    original_acquire = throttler.acquire
    slot_priorities: list[RequestPriority | None] = []

    async def acquire(priority: RequestPriority | None = None) -> float:
        slot_priorities.append(priority)
        youtube.events.append("slot")
        return await original_acquire(priority)

    with (
        patch.object(requests.adapters.HTTPAdapter, "send", youtube.send),
        patch.object(throttler, "acquire", acquire),
        request_priority(priority),
    ):
        playlists = await helpers.get_library_playlists(headers=HEADERS)

    assert [playlist["id"] for playlist in playlists] == ["PL0", "PL1", "PL2", "PL3"]
    assert youtube.events == ["slot", "request"] * 4
    assert slot_priorities == [priority] * 4


async def test_a_library_walk_keeps_the_pace_of_the_throttler(fake_clock: FakeClock) -> None:
    """A background walk sends its pages at the low priority pace, not in one burst."""
    youtube = FakeYouTubeMusic(pages=4, clock=fake_clock)
    # a low priority share of one request a second
    throttler = ThrottlerManager(rate_limit=2, period=1, retry_attempts=1)
    with (
        patch.object(requests.adapters.HTTPAdapter, "send", youtube.send),
        patch.object(helpers._YTMusicGate, "throttler", throttler),
        request_priority(RequestPriority.LOW),
    ):
        await helpers.get_library_playlists(headers=HEADERS)

    assert youtube.request_times == [0, 1, 2, 3]


async def test_a_cooldown_during_a_walk_ends_it() -> None:
    """A rate limit cooldown armed during a walk refuses its next page and fails the call."""
    youtube = FakeYouTubeMusic(pages=4)
    youtube.on_request = lambda: helpers._YTMusicGate.throttler.set_cooldown(3600)
    with (
        patch.object(requests.adapters.HTTPAdapter, "send", youtube.send),
        pytest.raises(RetriesExhausted),
    ):
        await helpers.get_library_playlists(headers=HEADERS)

    assert youtube.events == ["request"]


async def test_a_cancelled_walk_sends_no_more_pages() -> None:
    """Cancelling a call ends its walk in the worker thread and drops its wait for a slot."""
    youtube = FakeYouTubeMusic(pages=4)
    # a low priority share of one request a minute, so the second page waits
    throttler = ThrottlerManager(rate_limit=2, period=60, retry_attempts=1)
    walk_ended = threading.Event()
    original_wait = helpers._RequestPacer.wait_for_slot

    def wait_for_slot(pacer: helpers._RequestPacer) -> None:
        try:
            original_wait(pacer)
        except BaseException:
            walk_ended.set()
            raise

    with (
        patch.object(requests.adapters.HTTPAdapter, "send", youtube.send),
        patch.object(helpers._YTMusicGate, "throttler", throttler),
        patch.object(helpers._RequestPacer, "wait_for_slot", wait_for_slot),
        request_priority(RequestPriority.LOW),
    ):
        task = asyncio.create_task(helpers.get_library_playlists(headers=HEADERS))
        assert await asyncio.to_thread(youtube.first_request_sent.wait, 5)
        async with asyncio.timeout(5):
            while not throttler.throttler._waiters:
                await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(walk_ended.wait, 5)

    assert youtube.events == ["request"]
    assert not throttler.throttler._waiters
    # only the slot of the call itself was granted
    assert len(throttler.throttler._task_logs) == 1


async def test_a_request_outside_a_call_is_refused() -> None:
    """A client request that bypasses the gate fails instead of going out unthrottled."""
    youtube = FakeYouTubeMusic(pages=1)
    with (
        patch.object(requests.adapters.HTTPAdapter, "send", youtube.send),
        pytest.raises(LookupError),
    ):
        helpers._PacedSession().get("https://music.youtube.com")

    assert youtube.events == []


def _playlist_item(number: int) -> dict[str, Any]:
    """Return a library playlist as YouTube Music lists it."""
    title_run = {
        "text": f"Playlist {number}",
        "navigationEndpoint": {"browseEndpoint": {"browseId": f"VLPL{number}"}},
    }
    return {"musicTwoRowItemRenderer": {"title": {"runs": [title_run]}, "subtitle": {}}}
