"""Tests for the paged podcast episodes listing, its refresh and the episode iterator."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from copy import deepcopy
from itertools import pairwise
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType, ProviderType, SortField, TaskStatus
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import Podcast, PodcastEpisode, ProviderMapping

from music_assistant.constants import DB_TABLE_MEDIA_PROGRESS, DB_TABLE_PLAY_HISTORY
from music_assistant.controllers.cache import BYPASS_CACHE
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType

    from music_assistant.mass import MusicAssistant

INSTANCE = "rss_1"
PODCAST_ID = "show-1"
USER_A = User(user_id="user-a", username="user-a", role=UserRole.USER)
USER_B = User(user_id="user-b", username="user-b", role=UserRole.USER)


class _StubPodcastProvider(MusicProvider):
    """Music provider listing the episodes of one podcast, counting how often it is asked."""

    def __init__(self, episodes: list[PodcastEpisode]) -> None:
        """
        Initialize the stub provider.

        :param episodes: The episodes of the podcast, as the provider lists them.
        """
        self.episodes = episodes
        self.failing_after: int | None = None
        self.listings = 0
        # per listing whether it was asked past the provider's own cache
        self.bypassed: list[bool] = []
        self.played: list[tuple[str, bool]] = []
        self.report_error: Exception | None = None
        self.played_reports_held: asyncio.Event | None = None
        self.config = MagicMock()
        self.config.instance_id = INSTANCE
        self.manifest = MagicMock()
        self.manifest.domain = "rss"
        self.manifest.type = ProviderType.MUSIC
        self.logger = MagicMock()
        self.available = True

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Yield the podcast, with the number of episodes it holds."""
        yield await self.get_podcast(PODCAST_ID)

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Return the podcast, with the number of episodes it holds."""
        return _podcast(total_episodes=len(self.episodes))

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Yield new copies of the episodes, failing part way when the test says so."""
        self.listings += 1
        self.bypassed.append(BYPASS_CACHE.get())
        for index, episode in enumerate(self.episodes):
            if index == self.failing_after:
                raise ResourceTemporarilyUnavailable("rate limited")
            yield deepcopy(episode)

    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType,
        is_playing: bool = False,
    ) -> None:
        """Take a play report in as progress of its own, as Audiobookshelf does."""
        self.played.append((prov_item_id, fully_played))
        if fully_played and self.played_reports_held:
            await self.played_reports_held.wait()
        if self.report_error:
            raise self.report_error
        for episode in self.episodes:
            if episode.item_id == prov_item_id:
                episode.fully_played = fully_played
                episode.resume_position_ms = position * 1000


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_cache: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store: episode listings are cached."""
    return music_mass_with_cache


def _podcast(total_episodes: int | None = None) -> Podcast:
    return Podcast(
        item_id=PODCAST_ID,
        provider=INSTANCE,
        name="My Podcast",
        total_episodes=total_episodes,
        provider_mappings={
            ProviderMapping(item_id=PODCAST_ID, provider_domain="rss", provider_instance=INSTANCE)
        },
    )


def _episodes(count: int) -> list[PodcastEpisode]:
    """Return the episodes of a podcast, the newest (highest position) listed first."""
    episodes = []
    for position in range(count, 0, -1):
        item_id = f"ep{position}"
        episodes.append(
            PodcastEpisode(
                item_id=item_id,
                provider=INSTANCE,
                name=f"Episode {(position * 7) % count:02d}",
                duration=1000 + (position * 3) % count,
                provider_mappings={
                    ProviderMapping(
                        item_id=item_id, provider_domain="rss", provider_instance=INSTANCE
                    )
                },
                position=position,
                podcast=_podcast(),
            )
        )
    return episodes


def _with_provider(mass: MusicAssistant, provider: _StubPodcastProvider) -> Any:
    """Load the given provider as the only one, under its instance id and its domain."""

    def _get_provider(provider_id: str, *_args: Any, **_kwargs: Any) -> Any:
        return provider if provider_id in (provider.instance_id, provider.domain) else None

    return patch.object(mass, "get_provider", side_effect=_get_provider)


@contextmanager
def _held_play_reports(mass: MusicAssistant) -> Iterator[Callable[[], Awaitable[None]]]:
    """Hold the play reports to the providers until the function this yields delivers them."""
    reports: list[Coroutine[Any, Any, None]] = []

    async def _deliver() -> None:
        while reports:
            await reports.pop(0)

    with patch.object(
        mass, "create_task", side_effect=lambda coro, *_a, **_k: reports.append(coro)
    ):
        yield _deliver


@contextmanager
def _turns_of_a_busy_task(provider: _StubPodcastProvider) -> Iterator[list[int]]:
    """Run a task that takes every turn it gets; yield its turn count at each listed episode."""
    turns = 0
    turns_per_episode: list[int] = []

    async def _busy_task() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    list_episodes = provider.get_podcast_episodes

    async def _recording(prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        async for episode in list_episodes(prov_podcast_id):
            turns_per_episode.append(turns)
            yield episode

    busy_task = asyncio.create_task(_busy_task())
    try:
        with patch.object(provider, "get_podcast_episodes", _recording):
            yield turns_per_episode
    finally:
        busy_task.cancel()


def _as_user(user: User | None) -> Any:
    return patch(
        "music_assistant.controllers.music.media.podcasts.get_current_user", return_value=user
    )


async def _add_progress(
    mass: MusicAssistant, item_id: str, userid: str, seconds_played: int, fully_played: bool
) -> None:
    """Store the playlog row a user's listening leaves for an episode."""
    await mass.music.database.insert(
        DB_TABLE_MEDIA_PROGRESS,
        {
            "item_id": item_id,
            "provider": INSTANCE,
            "media_type": MediaType.PODCAST_EPISODE.value,
            "name": item_id,
            "userid": userid,
            "seconds_played": seconds_played,
            "fully_played": fully_played,
            "timestamp": 1000,
        },
        allow_replace=True,
    )


async def _reports_delivered(mass: MusicAssistant) -> None:
    """Wait until the marked items were reported to their music sources."""
    async with asyncio.timeout(5):
        while any(
            task.status in (TaskStatus.PENDING, TaskStatus.RUNNING)
            for task in mass.tasks.get_tasks_by_metadata(task_domain="report_played_items")
        ):
            await asyncio.sleep(0.01)


def _ids(episodes: list[PodcastEpisode]) -> list[str]:
    return [episode.item_id for episode in episodes]


async def test_podcast_episodes_follow_the_listing_contract(mass: MusicAssistant) -> None:
    """The episodes are searched, filtered, sorted and paged on the server, from one walk."""
    provider = _StubPodcastProvider(_episodes(6))
    db_podcast = await mass.music.podcasts.add_item_to_library(_podcast())
    await _add_progress(mass, "ep2", USER_A.user_id, seconds_played=60, fully_played=True)
    await _add_progress(mass, "ep3", USER_A.user_id, seconds_played=30, fully_played=False)

    async def _episodes_of(**kwargs: Any) -> list[str]:
        with _as_user(USER_A):
            episodes = await mass.music.podcasts.episodes(db_podcast.item_id, "library", **kwargs)
        return _ids(episodes)

    with _with_provider(mass, provider):
        # the newest first
        assert await _episodes_of() == ["ep6", "ep5", "ep4", "ep3", "ep2", "ep1"]
        assert await _episodes_of(sort_field=SortField.NAME) == [
            "ep6",
            "ep1",
            "ep2",
            "ep3",
            "ep4",
            "ep5",
        ]
        assert await _episodes_of(sort_field=SortField.DURATION, limit=2, offset=1) == [
            "ep4",
            "ep2",
        ]
        assert await _episodes_of(search="episode 01") == ["ep1"]
        assert await _episodes_of(fully_played=True) == ["ep2"]
        # a part-played episode is not played to the end
        assert await _episodes_of(fully_played=False) == ["ep6", "ep5", "ep4", "ep3", "ep1"]
        assert await _episodes_of(limit=0) == ["ep6", "ep5", "ep4", "ep3", "ep2", "ep1"]
        assert await _episodes_of(exclude_item_id="ep5", limit=2, offset=1) == [
            "ep4",
            "ep3",
        ]
        with pytest.raises(InvalidDataError):
            await _episodes_of(sort_field=SortField.YEAR)
    assert provider.listings == 1


async def test_podcast_episodes_serve_a_first_page_of_500(mass: MusicAssistant) -> None:
    """Without a limit a caller gets the 500 newest episodes; 0 returns them all."""
    provider = _StubPodcastProvider(_episodes(600))
    with _with_provider(mass, provider):
        first_page = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        everything = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, limit=0)
    assert _ids(first_page) == [f"ep{position}" for position in range(600, 100, -1)]
    assert len(everything) == 600
    assert provider.listings == 1


async def test_an_episode_played_within_the_cache_window_shows_as_played(
    mass: MusicAssistant,
) -> None:
    """The progress a user makes after the listing was cached shows on the next request."""
    provider = _StubPodcastProvider(_episodes(3))
    with _with_provider(mass, provider), _as_user(USER_A):
        before = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        await _add_progress(mass, "ep2", USER_A.user_id, seconds_played=90, fully_played=True)
        after = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        unplayed = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, fully_played=False)
    assert [episode.fully_played for episode in before] == [None, None, None]
    assert [episode.fully_played for episode in after] == [None, True, None]
    assert after[1].resume_position_ms == 90000
    assert _ids(unplayed) == ["ep3", "ep1"]
    assert provider.listings == 1


async def test_progress_on_a_cached_listing_is_the_calling_users(mass: MusicAssistant) -> None:
    """A listing one user filled carries the progress of whoever asks for it."""
    provider = _StubPodcastProvider(_episodes(2))
    await _add_progress(mass, "ep1", USER_A.user_id, seconds_played=45, fully_played=False)
    with _with_provider(mass, provider):
        with _as_user(USER_A):
            for_a = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        with _as_user(USER_B):
            for_b = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        with _as_user(USER_A):
            for_a_again = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
    assert [episode.resume_position_ms for episode in for_a] == [None, 45000]
    assert [episode.resume_position_ms for episode in for_b] == [None, None]
    assert [episode.resume_position_ms for episode in for_a_again] == [None, 45000]
    assert provider.listings == 1


async def test_the_users_progress_wins_over_what_the_provider_reports(
    mass: MusicAssistant,
) -> None:
    """The progress Music Assistant recorded for the user wins over the provider's own."""
    provider = _StubPodcastProvider(_episodes(1))
    provider.episodes[0].fully_played = False
    provider.episodes[0].resume_position_ms = 5000
    await _add_progress(mass, "ep1", USER_A.user_id, seconds_played=90, fully_played=True)
    with _with_provider(mass, provider):
        for _ in range(2):
            with _as_user(USER_A):
                (episode,) = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
            assert episode.fully_played is True
            assert episode.resume_position_ms == 90000
        # a user without progress of their own sees what the provider reports
        with _as_user(USER_B):
            (episode,) = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        assert episode.fully_played is False
        assert episode.resume_position_ms == 5000
    assert provider.listings == 1


async def test_a_marked_episode_shows_so_on_the_next_request(mass: MusicAssistant) -> None:
    """
    An episode marked played or unplayed shows so on the very next request.

    Marking returns once the provider, which keeps progress of its own, has taken it in.
    """
    provider = _StubPodcastProvider(_episodes(2))
    provider.episodes[0].fully_played = False
    provider.episodes[0].resume_position_ms = 5000
    episode = provider.episodes[0]

    async def _listed_episode() -> PodcastEpisode:
        return (await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE))[0]

    def _provider_played() -> bool | None:
        return episode.fully_played

    with (
        _with_provider(mass, provider),
        # nothing is left to the background: a report held there never reaches the provider
        _held_play_reports(mass),
        _as_user(USER_A),
        patch.object(mass.webserver.auth, "get_user", AsyncMock(return_value=USER_A)),
        # the user may play from the provider, which is not configured here
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        assert (await _listed_episode()).fully_played is False
        await mass.music.mark_item_played(episode, fully_played=True, userid=USER_A.user_id)
        assert _provider_played() is True
        assert (await _listed_episode()).fully_played is True
        await mass.music.mark_item_unplayed(episode, userid=USER_A.user_id)
        assert _provider_played() is False
        # what the provider lists now shows, as the user's progress is gone
        assert (await _listed_episode()).fully_played is False
    assert provider.played == [("ep2", True), ("ep2", False)]
    assert provider.listings == 3


async def test_marking_older_episodes_played(mass: MusicAssistant) -> None:
    """Every older episode is played on the next request, without counting as a play."""
    provider = _StubPodcastProvider(_episodes(5))
    # finished already, so it is not reported again
    provider.episodes[3].fully_played = True

    async def _played() -> list[str]:
        return _ids(await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, fully_played=True))

    with (
        _with_provider(mass, provider),
        _as_user(USER_A),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=USER_A),
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        await _add_progress(mass, "ep1", USER_A.user_id, 60, False)
        assert await _played() == ["ep2"]
        marked = await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "ep4")
        assert marked == 2
        # they show as played before their provider knows
        assert provider.played == []
        assert await _played() == ["ep3", "ep2", "ep1"]
        await _reports_delivered(mass)
        assert await _played() == ["ep3", "ep2", "ep1"]
        assert provider.played == [("ep3", True), ("ep1", True)]

        with pytest.raises(MediaNotFoundError):
            await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "gone")

        await mass.music.mark_items_unplayed([provider.episodes[2], provider.episodes[4]])
        assert await _played() == ["ep2"]

        # local files without a track number: whether they are older is unknown
        for episode in provider.episodes[1:]:
            episode.position = 0
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, force_refresh=True)
        assert not await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "ep5")
    assert not await mass.music.database.get_rows(DB_TABLE_PLAY_HISTORY)


@pytest.mark.parametrize("one_by_one", [False, True])
async def test_undoing_marked_episodes_while_they_are_reported(
    mass: MusicAssistant, one_by_one: bool
) -> None:
    """Episodes marked as unplayed stay so, also while their played report still runs."""
    provider = _StubPodcastProvider(_episodes(4))
    provider.played_reports_held = asyncio.Event()
    with (
        _with_provider(mass, provider),
        _as_user(USER_A),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=USER_A),
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "ep4")
        async with asyncio.timeout(5):
            while not provider.played:
                await asyncio.sleep(0.01)
        older = provider.episodes[1:]
        undo = asyncio.gather(
            *(mass.music.mark_item_unplayed(episode) for episode in older)
            if one_by_one
            else [mass.music.mark_items_unplayed([*older])]
        )
        # let it come as far as it can while the first report is held
        await asyncio.sleep(0.1)
        provider.played_reports_held.set()
        await undo
        await _reports_delivered(mass)
        assert not await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, fully_played=True)


async def test_marking_as_unplayed_does_not_wait_for_another_provider(
    mass: MusicAssistant,
) -> None:
    """A long report to one provider does not hold up an episode of another one."""
    busy = _StubPodcastProvider(_episodes(4))
    busy.played_reports_held = asyncio.Event()
    other = _StubPodcastProvider(_episodes(1))
    other.config.instance_id = "other_1"
    other.manifest.domain = "other"
    (episode,) = other.episodes
    episode.provider = "other_1"
    episode.provider_mappings = {
        ProviderMapping(item_id="ep1", provider_domain="other", provider_instance="other_1")
    }
    providers = {INSTANCE: busy, "other_1": other}
    with (
        patch.object(mass, "get_provider", side_effect=lambda x, *_a, **_k: providers.get(x)),
        _as_user(USER_A),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=USER_A),
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "ep4")
        async with asyncio.timeout(5):
            while not busy.played:
                await asyncio.sleep(0.01)
        async with asyncio.timeout(1):
            await mass.music.mark_item_unplayed(episode)
        assert other.played == [("ep1", False)]
        assert busy.played == [("ep3", True)]
        busy.played_reports_held.set()
        await _reports_delivered(mass)


async def test_undoing_marked_episodes_before_they_are_reported(mass: MusicAssistant) -> None:
    """A report that waits for a free slot leaves out the episodes that changed since."""
    provider = _StubPodcastProvider(_episodes(4))
    with (
        _with_provider(mass, provider),
        _as_user(USER_A),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=USER_A),
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        with patch.object(mass.tasks, "_max_concurrent_tasks", 0):
            await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "ep4")
            await mass.music.mark_item_unplayed(provider.episodes[1])
            await mass.music.mark_items_unplayed([provider.episodes[2]])
        mass.tasks._start_pending_tasks()
        await _reports_delivered(mass)
        listed = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, fully_played=True)
    assert provider.played == [("ep3", False), ("ep2", False), ("ep1", True)]
    assert _ids(listed) == ["ep1"]


@pytest.mark.parametrize(
    ("error", "reported"),
    [
        (InvalidDataError("bad episode"), ["ep3", "ep2", "ep1"]),
        # the account is asked to wait, so the other episodes are not tried
        (ResourceTemporarilyUnavailable("rate limited"), ["ep3"]),
        (TimeoutError(), ["ep3"]),
        (aiohttp.ClientConnectionError("offline"), ["ep3"]),
    ],
)
async def test_failing_reports_of_marked_episodes(
    mass: MusicAssistant, error: Exception, reported: list[str]
) -> None:
    """The episodes stay played, and the task tells that their provider was not reached."""
    provider = _StubPodcastProvider(_episodes(4))
    provider.report_error = error
    with (
        _with_provider(mass, provider),
        _as_user(USER_A),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=USER_A),
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "ep4")
        await _reports_delivered(mass)
        listed = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, fully_played=True)
    assert _ids(listed) == ["ep3", "ep2", "ep1"]
    assert [item_id for item_id, _ in provider.played] == reported
    (task,) = mass.tasks.get_tasks_by_metadata(task_domain="report_played_items")
    assert task.failure_count == len(reported)


@pytest.mark.parametrize(
    ("limit", "reported", "issues"),
    [(2, ["ep3", "ep2"], 1), (3, ["ep3", "ep2", "ep1"], 0)],
)
async def test_marked_episodes_are_reported_up_to_a_limit(
    mass: MusicAssistant, limit: int, reported: list[str], issues: int
) -> None:
    """The newest episodes are reported, and the task tells how many were left out."""
    provider = _StubPodcastProvider(_episodes(4))
    provider.play_report_limit = limit
    with (
        _with_provider(mass, provider),
        _as_user(USER_A),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=USER_A),
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        await mass.music.podcasts.mark_older_episodes_played(PODCAST_ID, INSTANCE, "ep4")
        await _reports_delivered(mass)
        listed = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, fully_played=True)
    assert _ids(listed) == ["ep3", "ep2", "ep1"]
    assert [item_id for item_id, _ in provider.played] == reported
    (task,) = mass.tasks.get_tasks_by_metadata(task_domain="report_played_items")
    assert task.failure_count == issues


async def test_more_unplayed_episodes_than_the_limit_are_refused(mass: MusicAssistant) -> None:
    """Nothing changes, as the episodes left out would show up as played again."""
    provider = _StubPodcastProvider(_episodes(3))
    provider.play_report_limit = 2
    for episode in provider.episodes:
        episode.fully_played = True
        await _add_progress(mass, episode.item_id, USER_A.user_id, 60, True)

    async def _played() -> list[str]:
        return _ids(await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, fully_played=True))

    with (
        _with_provider(mass, provider),
        _as_user(USER_A),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=USER_A),
        patch(
            "music_assistant.controllers.music.controller.visible_playback_sources",
            return_value=None,
        ),
    ):
        with pytest.raises(InvalidDataError):
            await mass.music.mark_items_unplayed([*provider.episodes])
        assert provider.played == []
        assert await _played() == ["ep3", "ep2", "ep1"]
        assert len(await mass.music.database.get_rows(DB_TABLE_MEDIA_PROGRESS)) == 3

        await mass.music.mark_items_unplayed([*provider.episodes[:2]])
        assert await _played() == ["ep1"]


async def test_the_progress_of_a_playing_episode_keeps_the_cached_listing(
    mass: MusicAssistant,
) -> None:
    """The progress reports while an episode plays keep the listing; a stop drops it."""
    provider = _StubPodcastProvider(_episodes(2))
    with _with_provider(mass, provider), _held_play_reports(mass) as deliver_reports:
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        await mass.music.mark_item_played(
            provider.episodes[0], fully_played=False, seconds_played=30, is_playing=True
        )
        await deliver_reports()
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        assert provider.listings == 1
        # the provider takes a stop in before the call returns
        await mass.music.mark_item_played(
            provider.episodes[0], fully_played=False, seconds_played=60
        )
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
    assert provider.played == [("ep2", False), ("ep2", False)]
    assert provider.listings == 2


async def test_a_podcast_a_provider_delivers_in_part_is_not_kept(mass: MusicAssistant) -> None:
    """A listing that fails part way is served as far as it got, and fetched again next time."""
    provider = _StubPodcastProvider(_episodes(3))
    provider.failing_after = 2
    with _with_provider(mass, provider):
        for _ in range(2):
            assert _ids(await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)) == [
                "ep3",
                "ep2",
            ]
        # without anything to serve the failure surfaces
        provider.failing_after = 0
        with pytest.raises(ResourceTemporarilyUnavailable):
            await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
    assert provider.listings == 3


async def test_podcast_episodes_of_a_provider_not_loaded(mass: MusicAssistant) -> None:
    """Without the provider the request is refused, and nothing is kept as the listing."""
    with pytest.raises(ProviderUnavailableError):
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
    provider = _StubPodcastProvider(_episodes(1))
    with _with_provider(mass, provider):
        assert _ids(await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)) == ["ep1"]


async def test_a_forced_refresh_lists_the_episodes_past_every_cache(mass: MusicAssistant) -> None:
    """A forced refresh asks the provider past its own cache and replaces the cached listing."""
    provider = _StubPodcastProvider(_episodes(2))
    with _with_provider(mass, provider):
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        provider.episodes = _episodes(3)
        cached = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        refreshed = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE, force_refresh=True)
        after_refresh = await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
    assert _ids(cached) == ["ep2", "ep1"]
    assert _ids(refreshed) == ["ep3", "ep2", "ep1"]
    assert _ids(after_refresh) == ["ep3", "ep2", "ep1"]
    assert provider.bypassed == [False, True]


@pytest.mark.parametrize("in_library", [False, True], ids=["provider podcast", "library podcast"])
async def test_refreshing_a_podcast_lists_its_episodes_past_every_cache(
    mass: MusicAssistant, in_library: bool
) -> None:
    """A refresh of a podcast lists its episodes anew, past the provider's own cache."""
    provider = _StubPodcastProvider(_episodes(2))
    podcast: Podcast = _podcast()
    if in_library:
        podcast = await mass.music.podcasts.add_item_to_library(podcast)
    with (
        _with_provider(mass, provider),
        patch.object(mass.metadata, "update_metadata", AsyncMock()),
    ):
        await mass.music.podcasts.episodes(podcast.item_id, podcast.provider)
        provider.episodes = _episodes(3)
        await mass.music.refresh_item(podcast)
        episodes = await mass.music.podcasts.episodes(podcast.item_id, podcast.provider)
    assert _ids(episodes) == ["ep3", "ep2", "ep1"]
    assert provider.bypassed == [False, True]


async def test_refreshing_a_podcast_keeps_its_other_sources(mass: MusicAssistant) -> None:
    """A refresh of a podcast from one source keeps its link to another one."""
    podcast = await mass.music.podcasts.add_item_to_library(_podcast())
    other = ProviderMapping(item_id="other", provider_domain="abs", provider_instance="abs_1")
    await mass.music.podcasts.add_provider_mapping(podcast.item_id, other)
    with (
        _with_provider(mass, _StubPodcastProvider(_episodes(2))),
        patch.object(mass.metadata, "update_metadata", AsyncMock()),
    ):
        await mass.music.refresh_item(podcast)
    podcast = await mass.music.podcasts.get_library_item(podcast.item_id)
    assert {x.provider_instance for x in podcast.provider_mappings} == {INSTANCE, "abs_1"}


async def test_refreshing_a_podcast_whose_episodes_fail_to_list(mass: MusicAssistant) -> None:
    """A refresh of a podcast whose provider fails to list the episodes still succeeds."""
    provider = _StubPodcastProvider(_episodes(2))
    provider.failing_after = 0
    with _with_provider(mass, provider):
        refreshed = await mass.music.refresh_item(_podcast())
    assert refreshed is not None
    assert refreshed.item_id == PODCAST_ID
    assert provider.bypassed == [True]


async def test_the_library_sync_drops_the_cached_episodes(mass: MusicAssistant) -> None:
    """After a library sync the episodes are listed anew, also when their count is unchanged."""
    provider = _StubPodcastProvider(_episodes(2))
    provider.mass = mass
    with _with_provider(mass, provider):
        (db_id,) = await provider._sync_library_podcasts()
        await mass.music.podcasts.episodes(str(db_id), "library")
        # the feed gains an episode and drops its oldest one
        provider.episodes = _episodes(3)[:2]
        with patch.object(mass.music.podcasts, "update_item_in_library") as update:
            await provider._sync_library_podcasts()
        episodes = await mass.music.podcasts.episodes(str(db_id), "library")
    update.assert_not_called()
    assert _ids(episodes) == ["ep3", "ep2"]


async def test_a_new_episode_count_lists_the_episodes_past_the_provider_cache(
    mass: MusicAssistant,
) -> None:
    """A library sync that finds a new episode count lists the episodes past the provider cache."""
    provider = _StubPodcastProvider(_episodes(2))
    provider.mass = mass
    with _with_provider(mass, provider):
        await provider._sync_library_podcasts()
        provider.episodes = _episodes(3)
        await provider._sync_library_podcasts()
        await provider._sync_library_podcasts()
    # added, then a new episode count, then unchanged
    assert provider.bypassed == [False, True, False]


async def test_iter_episodes_walks_the_provider_with_the_users_progress(
    mass: MusicAssistant,
) -> None:
    """The iterator yields every episode as the provider lists it, past the listing cache."""
    provider = _StubPodcastProvider(_episodes(3))
    db_podcast = await mass.music.podcasts.add_item_to_library(_podcast())
    await _add_progress(mass, "ep2", USER_A.user_id, seconds_played=30, fully_played=False)
    with _with_provider(mass, provider), _as_user(USER_A):
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
        walked = [x async for x in mass.music.podcasts.iter_episodes(db_podcast.item_id, "library")]
    assert _ids(walked) == ["ep3", "ep2", "ep1"]
    assert walked[1].resume_position_ms == 30000
    assert provider.listings == 2


async def test_podcast_episodes_let_other_tasks_run_while_listing(mass: MusicAssistant) -> None:
    """Other tasks run between the episodes of a provider that never suspends on its own."""
    provider = _StubPodcastProvider(_episodes(10))
    with _with_provider(mass, provider), _turns_of_a_busy_task(provider) as turns:
        await mass.music.podcasts.episodes(PODCAST_ID, INSTANCE)
    assert len(turns) == 10
    assert all(later > earlier for earlier, later in pairwise(turns)), turns


async def test_iter_episodes_lets_other_tasks_run_while_walking(mass: MusicAssistant) -> None:
    """Other tasks run between the episodes of a provider that never suspends on its own."""
    provider = _StubPodcastProvider(_episodes(10))
    with _with_provider(mass, provider), _turns_of_a_busy_task(provider) as turns:
        async for _ in mass.music.podcasts.iter_episodes(PODCAST_ID, INSTANCE):
            pass
    assert len(turns) == 10
    assert all(later > earlier for earlier, later in pairwise(turns)), turns
