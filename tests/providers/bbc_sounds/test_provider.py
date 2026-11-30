"""Tests for the BBC Sounds provider's station, playback and on-demand handling."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, AsyncMock, Mock

import pytest
from auntie_sounds import exceptions
from auntie_sounds.models import (
    Container,
    Duration,
    Menu,
    MenuItem,
    Network,
    Playlist,
    Podcast,
    RadioClip,
    RadioShow,
    Schedule,
    ScheduleItem,
    Synopses,
    Titles,
)
from auntie_sounds.models import PodcastEpisode as SoundsPodcastEpisode
from auntie_sounds.playback import PlayStatus
from auntie_sounds.schedule import catch_up_dates, schedule_dates
from music_assistant_models.enums import MediaType, QueueOption
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import (
    BrowseFolder,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    Track,
)

from music_assistant.providers.bbc_sounds import BBCSoundsProvider
from music_assistant.providers.bbc_sounds.live_rewind import LiveProgrammeId

from .conftest import RADIO_FOUR_SERVICE_ID

if TYPE_CHECKING:
    from collections.abc import Callable


def _mock(service: object) -> AsyncMock:
    """Return a client service, which the client fixture replaces with a mock, as that mock."""
    assert isinstance(service, AsyncMock)
    return service


def _open_radio_four(provider: BBCSoundsProvider, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Resolve any uri to Radio 4 in the library, and return the queue's mocked play_media."""
    station = Radio(
        item_id="1",
        provider="library",
        name="BBC Radio 4",
        provider_mappings={
            ProviderMapping(
                item_id=RADIO_FOUR_SERVICE_ID,
                provider_domain="bbc_sounds",
                provider_instance=provider.instance_id,
            )
        },
    )
    monkeypatch.setattr(provider.mass.music, "get_item_by_uri", AsyncMock(return_value=station))
    play_media = AsyncMock()
    monkeypatch.setattr(provider.mass.player_queues, "play_media", play_media)
    return play_media


class TestOnPlayed:
    """Tests for reporting play progress back to BBC Sounds."""

    async def test_play_status_is_sent_with_the_vpid(
        self, provider: BBCSoundsProvider, cache_tasks: list[asyncio.Future[Any]]
    ) -> None:
        """Test playing an episode sends its pid and version pid."""
        _mock(provider.client.content).get_vpid_from_pid.return_value = "vpid"

        await provider.on_played(
            MediaType.PODCAST_EPISODE, "pid", False, 120, Mock(), is_playing=True
        )

        _mock(provider.client.playback).update_episode_play_status.assert_awaited_once_with(
            pid="pid", vpid="vpid", action=PlayStatus.HEARTBEAT, elapsed_time=120
        )

    @pytest.mark.usefixtures("cache_tasks")
    async def test_play_status_is_skipped_without_a_vpid(self, provider: BBCSoundsProvider) -> None:
        """Test nothing is sent for an episode the API has no version pid for."""
        _mock(provider.client.content).get_vpid_from_pid.return_value = None

        await provider.on_played(
            MediaType.PODCAST_EPISODE, "pid", False, 120, Mock(), is_playing=True
        )

        _mock(provider.client.playback).update_episode_play_status.assert_not_awaited()


class TestStationBrowsing:
    """Tests for the catch-up and schedule menus, which list each station's dates."""

    @pytest.mark.parametrize(
        ("menu_id", "dates_of"),
        [("catch_up", catch_up_dates), ("schedules", schedule_dates)],
    )
    async def test_station_lists_its_dates(
        self, provider: BBCSoundsProvider, menu_id: str, dates_of: Callable[[], list[Any]]
    ) -> None:
        """Test a station opens a folder for each date, starting from today."""
        path = f"{provider.instance_id}://{menu_id}/{RADIO_FOUR_SERVICE_ID}"

        folders = await provider.browse_manager.browse(path)

        assert all(isinstance(folder, BrowseFolder) for folder in folders)
        paths = [folder.path for folder in folders if isinstance(folder, BrowseFolder)]
        # the dates are worked out now: the tests can be collected on the day before
        assert paths == [f"{path}/{day}" for day in dates_of()]
        assert folders[0].name == "Today"

    @pytest.mark.parametrize("menu_id", ["catch_up", "schedules"])
    async def test_station_date_gets_the_schedule(
        self, provider: BBCSoundsProvider, menu_id: str
    ) -> None:
        """Test a station's date folder opens that day's schedule."""
        _mock(provider.client.schedules).get_schedule.return_value = None

        await provider.browse_manager.browse(
            f"{provider.instance_id}://{menu_id}/{RADIO_FOUR_SERVICE_ID}/2000-01-01"
        )

        _mock(provider.client.schedules).get_schedule.assert_awaited_once_with(
            station_id=RADIO_FOUR_SERVICE_ID, date="2000-01-01"
        )


class TestMenuPlaylists:
    """Playlists in the main menu come without their contents."""

    @pytest.mark.usefixtures("cache_tasks")
    async def test_playlist_in_a_rail_is_filled_in(self, provider: BBCSoundsProvider) -> None:
        """Test a playlist inside a menu rail lists the playlist's contents."""
        playlist = Playlist(id="playlist_pid", title="Playlist")
        provider.browse_manager.menu = Menu(
            sub_items=[
                MenuItem(
                    id="explore",
                    title="Explore",
                    sub_items=[MenuItem(id="podcasts", title="Podcasts", sub_items=[playlist])],
                )
            ]
        )
        clip = RadioClip(id="vpid", pid="clip_pid", titles=Titles(entity_title="Clip"))
        _mock(provider.client.content).get_playlist_contents.return_value = [clip]

        items = await provider.browse_manager.browse(
            f"{provider.instance_id}://explore/podcasts/playlist_pid"
        )

        _mock(provider.client.content).get_playlist_contents.assert_awaited_once_with(
            pid="playlist_pid"
        )
        assert [item.item_id for item in items] == ["clip_pid"]
        assert isinstance(items[0], Track)


class TestOnDemandEpisodes:
    """Tests for looking up an on-demand episode by its pid."""

    @pytest.mark.usefixtures("cache_tasks")
    async def test_radio_clip_is_returned_as_an_episode(self, provider: BBCSoundsProvider) -> None:
        """Test a clip listed as a podcast episode can be looked up, named with its programme."""
        _mock(provider.client.content).get_by_pid.return_value = RadioClip(
            id="vpid",
            pid="clip_pid",
            titles=Titles(entity_title="Clip title"),
            container=Podcast(
                type="brand",
                id="podcast_pid",
                title="Podcast",
                description=None,
                image_url=None,
                synopses=Synopses(),
                titles=Titles(),
                urn="urn:bbc:radio:brand:podcast_pid",
            ),
        )

        episode = await provider.get_podcast_episode("clip_pid")

        assert type(episode) is PodcastEpisode
        assert episode.name == "Podcast • Clip title"

    @pytest.mark.usefixtures("cache_tasks")
    async def test_radio_show_keeps_the_date_it_was_broadcast(
        self, provider: BBCSoundsProvider
    ) -> None:
        """Test a show played from a schedule is named with its broadcast date."""

        def show(start: datetime | None = None, end: datetime | None = None) -> RadioShow:
            return RadioShow(
                id="vpid",
                pid="show_pid",
                titles=Titles(primary="Today", secondary="Business news"),
                duration=Duration(label="", value=3600),
                container=Podcast(id="brand_pid", title="Today", titles=Titles(primary="Today")),
                start=start,
                end=end,
            )

        # 05:30 UTC is 06:30 in the UK in October
        start = datetime(2026, 10, 12, 5, 30, tzinfo=UTC)
        end = datetime(2026, 10, 12, 6, 30, tzinfo=UTC)
        _mock(provider.client.schedules).get_schedule.return_value = Schedule(
            id="schedule", sub_items=[show(start, end)]
        )
        await provider.browse_manager.browse(
            f"{provider.instance_id}://schedules/{RADIO_FOUR_SERVICE_ID}/2026-10-12"
        )
        aired_show = show()
        _mock(provider.client.content).get_by_pid.return_value = aired_show

        episode = await provider.get_podcast_episode("show_pid")

        assert episode.name == "Today • Business news · 12 Oct 2026"
        assert (aired_show.start, aired_show.end) == (start, end)

    @pytest.mark.usefixtures("cache_tasks")
    async def test_other_types_are_rejected(self, provider: BBCSoundsProvider) -> None:
        """Test a pid that isn't an episode is reported by its type."""
        _mock(provider.client.content).get_by_pid.return_value = Container(id="pid", title="Brand")

        with pytest.raises(Exception, match="Unexpected type Container for episode pid"):
            await provider.get_podcast_episode("pid")


class TestPodcastEpisodePositions:
    """Tests for the position of each episode within its podcast."""

    async def test_positions_run_oldest_to_newest(self, provider: BBCSoundsProvider) -> None:
        """Test episodes listed out of date order are positioned by their release dates."""
        _mock(provider.client.content).get_podcast_episodes.return_value = [
            SoundsPodcastEpisode(
                id=pid,
                pid=pid,
                titles=Titles(primary="Curious Cases", tertiary=pid),
                release={"date": released},
                container=Podcast(id="brand_pid", titles=Titles(primary="Curious Cases")),
            )
            for pid, released in [
                ("middle_pid", "2026-10-10T06:00:00Z"),
                ("newest_pid", "2026-10-17T06:00:00Z"),
                ("oldest_pid", "2026-10-03T06:00:00Z"),
            ]
        ]

        episodes = [episode async for episode in provider.get_podcast_episodes("brand_pid")]

        assert [(episode.item_id, episode.position) for episode in episodes] == [
            ("middle_pid", 2),
            ("newest_pid", 3),
            ("oldest_pid", 1),
        ]


@pytest.mark.usefixtures("cache_tasks")
class TestLookupErrors:
    """Tests for the API's errors being raised as Music Assistant's own when looking up an item."""

    @pytest.mark.parametrize(
        ("lookup", "service", "api_call"),
        [
            ("get_podcast", "content", "get_podcast"),
            ("get_radio", "stations", "get_station"),
            ("get_podcast_episode", "content", "get_by_pid"),
        ],
        ids=["podcast", "radio", "episode"],
    )
    @pytest.mark.parametrize(
        ("api_error", "expected_error"),
        [
            (exceptions.NotFoundError("Not found"), MediaNotFoundError),
            (exceptions.SoundsException("Server error"), MusicAssistantError),
        ],
        ids=["not_found", "other_error"],
    )
    async def test_api_errors_are_mapped(
        self,
        provider: BBCSoundsProvider,
        lookup: str,
        service: str,
        api_call: str,
        api_error: exceptions.SoundsException,
        expected_error: type[MusicAssistantError],
    ) -> None:
        """Test a missing item is MediaNotFoundError, and any other API error MusicAssistantError."""
        getattr(_mock(getattr(provider.client, service)), api_call).side_effect = api_error

        with pytest.raises(MusicAssistantError) as raised:
            await getattr(provider, lookup)("pid")

        # MediaNotFoundError is a MusicAssistantError, so check the exact type
        assert raised.type is expected_error


class TestMenuActionsListenFromStart:
    """Tests for the menu action that plays a station's currently on-air programme."""

    async def test_programme_on_air_is_played(
        self, provider: BBCSoundsProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test the programme on air is played on the player as a live programme."""
        play_media = _open_radio_four(provider, monkeypatch)
        start = datetime.now(UTC) - timedelta(minutes=30)
        end = start + timedelta(hours=1)
        _mock(provider.client.schedules).on_air.return_value = ScheduleItem(
            id="p0p6m2kp",
            urn="urn:bbc:radio:episode:m0031hzl",
            titles=Titles(primary="Today"),
            network=Network(id=RADIO_FOUR_SERVICE_ID),
            start=start,
            end=end,
        )

        await provider.handle_menu_action("listen_from_start", "library://radio/1", "player")

        _mock(provider.client.schedules).on_air.assert_awaited_once_with(RADIO_FOUR_SERVICE_ID)
        play_media.assert_awaited_once_with(
            "player", ANY, option=QueueOption.PLAY, start_position=0
        )
        assert play_media.await_args is not None
        episode = play_media.await_args.args[1]
        assert isinstance(episode, PodcastEpisode)
        programme = LiveProgrammeId(
            RADIO_FOUR_SERVICE_ID, "m0031hzl", int(start.timestamp()), int(end.timestamp())
        )
        assert episode.item_id == programme.item_id

    async def test_nothing_on_air_is_an_error(
        self, provider: BBCSoundsProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test a station with nothing on air raises an error and doesn't play."""
        play_media = _open_radio_four(provider, monkeypatch)
        _mock(provider.client.schedules).on_air.return_value = None

        with pytest.raises(MediaNotFoundError, match="Nothing is on air on BBC Radio 4"):
            await provider.handle_menu_action("listen_from_start", "library://radio/1", "player")

        play_media.assert_not_awaited()
