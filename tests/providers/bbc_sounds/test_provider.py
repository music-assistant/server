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
    Progress,
    RadioClip,
    RadioSeries,
    RadioShow,
    Schedule,
    ScheduleItem,
    Season,
    Synopses,
    Titles,
)
from auntie_sounds.models import PodcastEpisode as SoundsPodcastEpisode
from auntie_sounds.playback import PlayStatus
from auntie_sounds.schedule import catch_up_dates, schedule_dates
from music_assistant_models.enums import MediaType, QueueOption
from music_assistant_models.errors import (
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
)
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

    @pytest.mark.parametrize(
        ("error", "raised"),
        [
            (exceptions.NetworkError("no connection"), ProviderUnavailableError),
            (exceptions.NotFoundError("no episode"), MediaNotFoundError),
        ],
    )
    async def test_a_failure_is_only_raised_when_the_episode_does_not_play(
        self,
        provider: BBCSoundsProvider,
        cache_tasks: list[asyncio.Future[Any]],
        error: exceptions.SoundsException,
        raised: type[MusicAssistantError],
    ) -> None:
        """Test a failure reaches who marked the episode, and the next report while it plays."""
        _mock(provider.client.content).get_vpid_from_pid.return_value = "vpid"
        _mock(provider.client.playback).update_episode_play_status.side_effect = error

        await provider.on_played(
            MediaType.PODCAST_EPISODE, "pid", False, 120, Mock(), is_playing=True
        )
        with pytest.raises(raised):
            await provider.on_played(MediaType.PODCAST_EPISODE, "pid", True, 120, Mock())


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
        assert episode.name == "Clip title"

    @pytest.mark.usefixtures("cache_tasks")
    async def test_radio_show_keeps_the_date_it_was_broadcast(
        self, provider: BBCSoundsProvider
    ) -> None:
        """Test a show played from a schedule is dated with its broadcast time."""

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

        assert episode.metadata.release_date == start
        assert (aired_show.start, aired_show.end) == (start, end)

    @pytest.mark.usefixtures("cache_tasks")
    async def test_other_types_are_rejected(self, provider: BBCSoundsProvider) -> None:
        """Test a pid that isn't an episode is reported by its type."""
        _mock(provider.client.content).get_by_pid.return_value = Container(id="pid", title="Brand")

        with pytest.raises(Exception, match="Unexpected type Container for episode pid"):
            await provider.get_podcast_episode("pid")


class TestPodcastSeasons:
    """Tests for the season numbers of a podcast's episodes."""

    @staticmethod
    def _season(name: str, episode_pid: str, episode_title: str, released: str) -> Season:
        """Return a season holding one numbered episode."""
        episode = SoundsPodcastEpisode(
            id=episode_pid,
            pid=episode_pid,
            titles=Titles(
                primary="Curious Cases",
                secondary=name,
                tertiary=episode_title,
                entity_title=episode_title,
            ),
            episode_number=1,
            release={"date": released},
            container=Podcast(id="brand_pid", titles=Titles(primary="Curious Cases")),
        )
        return Season(id=f"{name} pid", titles=Titles(secondary=name), sub_items=[episode])

    async def test_seasons_are_numbered_from_their_names(self, provider: BBCSoundsProvider) -> None:
        """Test "Series 25" is season 25 even when listed after a season with another name."""
        _mock(provider.client.content).get_podcast.return_value = Podcast(
            id="brand_pid",
            titles=Titles(primary="Curious Cases"),
            seasons=[
                self._season(
                    "Christmas Special", "special_pid", "Snowflakes", "2025-12-25T06:00:00Z"
                ),
                self._season("Series 25", "waves_pid", "Making Waves", "2026-10-10T06:00:00Z"),
            ],
        )

        episodes = {
            episode.item_id: episode async for episode in provider.get_podcast_episodes("brand_pid")
        }

        assert episodes["waves_pid"].season == 25
        assert episodes["waves_pid"].name.startswith("Making Waves")
        assert episodes["special_pid"].season is None
        assert episodes["special_pid"].name.startswith("Christmas Special • Snowflakes")


class TestResumePosition:
    """Tests for reading the signed-in listener's progress through an episode."""

    @pytest.mark.parametrize(
        ("progress", "position_ms"),
        [(Progress(label="11 mins left", value=1011), 1_011_000), (None, 0)],
        ids=["part_played", "not_played"],
    )
    async def test_progress_is_returned_in_milliseconds(
        self, provider: BBCSoundsProvider, progress: Progress | None, position_ms: int
    ) -> None:
        """Test the seconds played from the API are returned as a resume position."""
        _mock(provider.client.content).get_by_pid.return_value = RadioClip(
            id="vpid", pid="clip_pid", titles=Titles(), progress=progress
        )

        result = await provider.get_resume_position("clip_pid", MediaType.PODCAST_EPISODE)

        assert result == (False, position_ms, None)

    @pytest.mark.parametrize(
        ("signed_in", "item_id", "lookup_error"),
        [
            (False, "clip_pid", None),
            (True, LiveProgrammeId(RADIO_FOUR_SERVICE_ID, "m0031hzl", 0, 3600).item_id, None),
            (True, "clip_pid", exceptions.NotFoundError("Not found")),
        ],
        ids=["signed_out", "live_programme", "not_found"],
    )
    async def test_unknown_progress_is_not_implemented(
        self,
        provider: BBCSoundsProvider,
        monkeypatch: pytest.MonkeyPatch,
        signed_in: bool,
        item_id: str,
        lookup_error: exceptions.SoundsException | None,
    ) -> None:
        """Test a position the API can't give raises NotImplementedError, so MA uses its own."""
        monkeypatch.setattr(provider.client, "is_signed_in", signed_in)
        _mock(provider.client.content).get_by_pid.side_effect = lookup_error

        with pytest.raises(NotImplementedError):
            await provider.get_resume_position(item_id, MediaType.PODCAST_EPISODE)


class TestLibraryPodcasts:
    """Tests for the signed-in listener's subscriptions appearing in the library."""

    async def test_signed_out_has_no_subscriptions(self, provider: BBCSoundsProvider) -> None:
        """Test subscriptions aren't requested without login details."""
        provider.password = ""

        podcasts = [podcast async for podcast in provider.get_library_podcasts()]

        assert podcasts == []
        _mock(provider.client.personal).get_subscriptions.assert_not_called()

    async def test_subscriptions_are_returned_as_podcasts(
        self, provider: BBCSoundsProvider
    ) -> None:
        """Test subscribed podcasts and radio series are both returned as podcasts."""
        provider.password = "password"
        _mock(provider.client.personal).get_subscriptions.return_value = [
            Podcast(id="p02pc9pj", titles=Titles(primary="Curious Cases")),
            RadioSeries(id="b006qykl", titles=Titles(primary="In Our Time")),
        ]

        podcasts = [podcast async for podcast in provider.get_library_podcasts()]

        assert [(podcast.item_id, podcast.name) for podcast in podcasts] == [
            ("p02pc9pj", "Curious Cases"),
            ("b006qykl", "In Our Time"),
        ]


class TestPodcastEpisodePositions:
    """Tests for the position of each episode within its podcast."""

    async def test_positions_run_oldest_to_newest(self, provider: BBCSoundsProvider) -> None:
        """Test episodes listed out of date order are positioned by their release dates."""
        _mock(provider.client.content).get_podcast.return_value = Podcast(
            id="brand_pid",
            titles=Titles(primary="Curious Cases"),
            sub_items=[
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
            ],
        )

        episodes = [episode async for episode in provider.get_podcast_episodes("brand_pid")]

        assert [(episode.item_id, episode.position) for episode in episodes] == [
            ("middle_pid", 2),
            ("newest_pid", 3),
            ("oldest_pid", 1),
        ]

    async def test_episode_numbers_win_over_release_dates(
        self, provider: BBCSoundsProvider
    ) -> None:
        """Test a repeated first episode, released after the rest, is still positioned first."""
        _mock(provider.client.content).get_podcast.return_value = Podcast(
            id="brand_pid",
            titles=Titles(primary="Oliver Twist"),
            sub_items=[
                SoundsPodcastEpisode(
                    id=pid,
                    pid=pid,
                    titles=Titles(primary="Oliver Twist", tertiary=pid),
                    episode_number=number,
                    release={"date": released},
                    container=Podcast(id="brand_pid", titles=Titles(primary="Oliver Twist")),
                )
                for pid, number, released in [
                    ("first_pid", 1, "2015-01-16T00:00:00Z"),
                    ("second_pid", 2, "2013-01-25T00:00:00Z"),
                    ("third_pid", 3, "2013-02-01T00:00:00Z"),
                ]
            ],
        )

        episodes = [episode async for episode in provider.get_podcast_episodes("brand_pid")]

        assert [(episode.item_id, episode.position) for episode in episodes] == [
            ("first_pid", 1),
            ("second_pid", 2),
            ("third_pid", 3),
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

    async def test_programme_is_played_from_its_service(
        self, provider: BBCSoundsProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression test for live rewind for stations whose service ID differs from their network ID."""
        play_media = _open_radio_four(provider, monkeypatch)
        start = datetime.now(UTC) - timedelta(minutes=30)
        _mock(provider.client.schedules).on_air.return_value = ScheduleItem(
            id="p0p6m2kp",
            urn="urn:bbc:radio:episode:m0031hzl",
            titles=Titles(primary="Today"),
            network=Network(id="bbc_radio_four"),
            service_id=RADIO_FOUR_SERVICE_ID,
            start=start,
            end=start + timedelta(hours=1),
        )

        await provider.handle_menu_action("listen_from_start", "library://radio/1", "player")

        assert play_media.await_args is not None
        programme_id = LiveProgrammeId.parse(play_media.await_args.args[1].item_id)
        assert programme_id is not None
        assert programme_id.station_id == RADIO_FOUR_SERVICE_ID

    async def test_nothing_on_air_is_an_error(
        self, provider: BBCSoundsProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test a station with nothing on air raises an error and doesn't play."""
        play_media = _open_radio_four(provider, monkeypatch)
        _mock(provider.client.schedules).on_air.return_value = None

        with pytest.raises(MediaNotFoundError, match="Nothing is on air on BBC Radio 4"):
            await provider.handle_menu_action("listen_from_start", "library://radio/1", "player")

        play_media.assert_not_awaited()
