"""Tests for Pocket Casts playback status handling."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ProviderUnavailableError, RetriesExhausted
from music_assistant_models.media_items import BrowseFolder, PodcastEpisode

from music_assistant.providers.pocketcasts import SPECIAL_FOLDERS, PocketCastsProvider
from music_assistant.providers.pocketcasts.api_client import PocketCastsClient
from tests.common import use_real_create_task


@pytest.fixture
def client() -> AsyncMock:
    """Return a mocked Pocket Casts API client with no show notes or transcripts on offer."""
    client = AsyncMock()
    client.get_show_notes.return_value = {}
    client.get_podcast.return_value = {"uuid": "podcast-1", "title": "Podcast One"}
    client.has_paid_plan.return_value = False
    return client


@pytest.fixture
def provider(client: AsyncMock) -> PocketCastsProvider:
    """Return a PocketCastsProvider backed by the mocked API client and a cold cache."""
    mass = AsyncMock()
    # force a cache miss so the wrapped fetches always run
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    use_real_create_task(mass)
    manifest = MagicMock()
    manifest.domain = "pocketcasts"
    config = MagicMock()
    config.instance_id = "pocketcasts"
    config.get_value.return_value = None
    prov = PocketCastsProvider(mass, manifest, config)
    prov._client = client
    return prov


def _feed_episode(**overrides: Any) -> dict[str, Any]:
    """Build a full-podcast feed episode (snake_case schema, no playback status)."""
    return {
        "uuid": "episode-1",
        "title": "Episode 1",
        "url": "https://example.com/ep1.mp3",
        "file_type": "audio/mpeg",
        "duration": 1800,
        **overrides,
    }


async def test_sync_survives_episode_without_duration(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A feed episode with a null duration must not abort the episode listing."""
    client.get_podcast_episodes.return_value = (
        "Podcast One",
        [
            _feed_episode(uuid="episode-1", duration=None),
            _feed_episode(uuid="episode-2", duration=1800),
        ],
    )
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert [episode.item_id for episode in episodes] == [
        "podcast-1:episode-1",
        "podcast-1:episode-2",
    ]
    assert episodes[0].duration == 0
    assert episodes[0].fully_played is False
    assert episodes[0].resume_position_ms == 0


async def test_sync_survives_null_status_fields(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Null playedUpTo/duration on an in-progress entry must not abort the listing."""
    client.get_podcast_episodes.return_value = (
        "Podcast One",
        [_feed_episode(uuid="episode-1", duration=None)],
    )
    client.get_in_progress_episodes.return_value = [
        {"uuid": "episode-1", "playedUpTo": None, "duration": None}
    ]
    client.get_history.return_value = []

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert len(episodes) == 1
    assert episodes[0].fully_played is False
    assert episodes[0].resume_position_ms == 0


async def test_sync_still_marks_played_episodes(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """An episode played past the threshold is still reported as fully played."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(duration=1000)])
    client.get_in_progress_episodes.return_value = [
        {"uuid": "episode-1", "playedUpTo": 950, "duration": 1000}
    ]
    client.get_history.return_value = []

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert episodes[0].fully_played is True
    assert episodes[0].resume_position_ms == 0


async def test_sync_reports_resume_position(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A partially played episode keeps its resume position."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(duration=1000)])
    client.get_in_progress_episodes.return_value = [
        {"uuid": "episode-1", "playedUpTo": 300, "duration": 1000}
    ]
    client.get_history.return_value = []

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert episodes[0].fully_played is False
    assert episodes[0].resume_position_ms == 300000


async def test_listening_status_is_fetched_once_per_pass(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Listing podcasts back to back shares the account-wide status, and a save asks again."""
    stored: dict[str, Any] = {}

    async def get_with_freshness(key: str, **_kwargs: Any) -> tuple[Any, bool, bool]:
        return (stored[key], True, True) if key in stored else (None, False, False)

    async def store(key: str, data: Any, **_kwargs: Any) -> None:
        stored[key] = data

    async def drop(key: str, **_kwargs: Any) -> None:
        stored.pop(key, None)

    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(duration=1000)])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    cache = provider.mass.cache
    with (
        patch.object(cache, "get_with_freshness", get_with_freshness),
        patch.object(cache, "set", store),
        patch.object(cache, "delete", drop),
    ):
        episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]
        _ = [episode async for episode in provider.get_podcast_episodes("podcast-2")]
        await provider.get_resume_position("podcast-1:episode-1", MediaType.PODCAST_EPISODE)
        assert client.get_in_progress_episodes.await_count == 1
        assert client.get_history.await_count == 1

        await provider.on_played(
            MediaType.PODCAST_EPISODE, "podcast-1:episode-1", False, 300, episodes[0]
        )
        _ = [episode async for episode in provider.get_podcast_episodes("podcast-1")]
        assert client.get_in_progress_episodes.await_count == 2
        assert client.get_history.await_count == 2


@pytest.mark.parametrize(
    ("duration", "fully_played", "position", "played", "unplayed"),
    [
        (0, True, 0, 1, 0),
        (0, False, 0, 0, 1),
        # skipped near the start
        (1000, True, 100, 0, 0),
    ],
)
async def test_marking_an_episode(
    provider: PocketCastsProvider,
    client: AsyncMock,
    duration: int,
    fully_played: bool,
    position: int,
    played: int,
    unplayed: int,
) -> None:
    """An episode of unknown length is marked as the report says."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(duration=duration)])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    provider._announced_episodes = set()
    (episode,) = [x async for x in provider.get_podcast_episodes("podcast-1")]

    await provider.on_played(
        MediaType.PODCAST_EPISODE, "podcast-1:episode-1", fully_played, position, episode
    )

    assert client.mark_episode_played.await_count == played
    assert client.mark_episode_unplayed.await_count == unplayed


async def test_get_podcast_episode_handles_null_fields(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """The single-episode endpoint must tolerate null duration/playedUpTo."""
    client.get_episode_details.return_value = {
        "uuid": "episode-1",
        "title": "Episode 1",
        "url": "https://example.com/ep1.mp3",
        "fileType": "audio/mpeg",
        "duration": None,
        "playedUpTo": None,
        "playingStatus": 1,
    }

    # call the undecorated function so the @use_cache wrapper stays out of the test
    get_podcast_episode = cast("Any", PocketCastsProvider.get_podcast_episode).__wrapped__
    episode = await get_podcast_episode(provider, "podcast-1:episode-1")

    assert episode.fully_played is False
    assert episode.resume_position_ms == 0


async def test_get_resume_position_handles_null_fields(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A null playedUpTo/duration on an in-progress entry yields a zero resume point."""
    client.get_in_progress_episodes.return_value = [
        {"uuid": "episode-1", "playedUpTo": None, "duration": None}
    ]

    assert await provider.get_resume_position("podcast-1:episode-1", MediaType.PODCAST_EPISODE) == (
        False,
        0,
        None,
    )


async def test_episodes_get_their_own_description_and_artwork(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """An episode uses its own show notes and artwork when the podcast supplies them."""
    client.get_podcast_episodes.return_value = (
        "Podcast One",
        [
            _feed_episode(uuid="episode-1"),
            _feed_episode(uuid="episode-2"),
        ],
    )
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    client.get_show_notes.return_value = {
        "episode-1": {
            "description": "<p>All about episode one.</p>",
            "image": "https://example.com/ep1.jpg",
        }
    }

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert episodes[0].metadata.description == "<p>All about episode one.</p>"
    assert episodes[0].metadata.images is not None
    assert episodes[0].metadata.images[0].path == "https://example.com/ep1.jpg"


async def test_episodes_without_artwork_keep_the_podcast_cover(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Only some episodes have their own artwork, the rest fall back to the podcast cover."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(uuid="episode-2")])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    client.get_show_notes.return_value = {"episode-2": {"description": "Just notes."}}

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert episodes[0].metadata.description == "Just notes."
    assert episodes[0].metadata.images is not None
    assert episodes[0].metadata.images[0].path.endswith("/podcast-1.jpg")


async def test_sync_survives_unavailable_show_notes(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A failing show notes lookup must not abort the episode listing."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(uuid="episode-1")])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    client.get_show_notes.side_effect = RetriesExhausted("gave up")

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert [episode.item_id for episode in episodes] == ["podcast-1:episode-1"]
    assert episodes[0].metadata.description is None


async def test_single_episode_gets_its_description(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Fetching one episode also fills in its description."""
    client.get_episode_details.return_value = {
        "uuid": "episode-1",
        "title": "Episode 1",
        "url": "https://example.com/ep1.mp3",
        "duration": 1800,
    }
    client.get_show_notes.return_value = {"episode-1": {"description": "All about it."}}

    episode = await provider.get_podcast_episode("podcast-1:episode-1")

    assert episode.metadata.description == "All about it."


async def test_episodes_get_their_publish_date(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """An episode's publish date becomes its release date, and a malformed one is skipped."""
    client.get_podcast_episodes.return_value = (
        "Podcast One",
        [
            _feed_episode(uuid="episode-1", published="2026-09-16T22:55:58Z"),
            _feed_episode(uuid="episode-2", published="not a date"),
        ],
    )
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert episodes[0].metadata.release_date == datetime(2026, 9, 16, 22, 55, 58, tzinfo=UTC)
    assert episodes[1].metadata.release_date is None


async def test_episodes_get_the_publisher_episode_and_season_number(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """The feed's episode and season numbers are kept, and a zero season means none."""
    client.get_podcast_episodes.return_value = (
        "Podcast One",
        [
            _feed_episode(uuid="episode-1", number=5, season=17),
            _feed_episode(uuid="episode-2", number=710, season=0),
            _feed_episode(uuid="episode-3", number=None, season=None),
        ],
    )
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert [(ep.episode_number, ep.season) for ep in episodes] == [
        (5, 17),
        (710, None),
        (None, None),
    ]


async def test_single_episode_gets_its_publish_date(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Fetching one episode also fills in its release date."""
    client.get_episode_details.return_value = {
        "uuid": "episode-1",
        "title": "Episode 1",
        "url": "https://example.com/ep1.mp3",
        "published": "2026-09-16T22:55:58Z",
    }

    episode = await provider.get_podcast_episode("podcast-1:episode-1")

    assert episode.metadata.release_date == datetime(2026, 9, 16, 22, 55, 58, tzinfo=UTC)


async def test_single_episode_gets_the_publisher_episode_and_season_number(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Fetching one episode keeps its episode and season numbers."""
    client.get_episode_details.return_value = {
        "uuid": "episode-1",
        "title": "Episode 1",
        "url": "https://example.com/ep1.mp3",
        "episodeNumber": 14,
        "episodeSeason": 2,
    }

    episode = await provider.get_podcast_episode("podcast-1:episode-1")

    assert (episode.episode_number, episode.season) == (14, 2)


async def test_episodes_name_their_podcast(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """An episode carries its podcast's name, which players show next to the title."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(uuid="episode-1")])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert episodes[0].podcast.name == "Podcast One"


async def test_single_episode_names_its_podcast(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Fetching one episode also names its podcast."""
    client.get_episode_details.return_value = {
        "uuid": "episode-1",
        "title": "Episode 1",
        "url": "https://example.com/ep1.mp3",
        "duration": 1800,
    }

    episode = await provider.get_podcast_episode("podcast-1:episode-1")

    assert episode.podcast.name == "Podcast One"


async def test_special_folders_are_playable(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """The special folders at the root, such as Up Next, can be played as a whole."""
    client.get_subscribed_podcasts.return_value = []

    items = await provider.browse("pocketcasts://")

    folders = [item for item in items if isinstance(item, BrowseFolder)]
    assert [folder.item_id for folder in folders] == list(SPECIAL_FOLDERS)
    assert all(folder.is_playable for folder in folders)


async def test_special_folder_episodes_name_their_podcast(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Episodes in the mixed folders name the podcast they came from."""
    client.get_starred_episodes.return_value = [
        {
            "uuid": "episode-1",
            "title": "Episode 1",
            "url": "https://example.com/ep1.mp3",
            "podcast": {"uuid": "podcast-1", "title": "Podcast One"},
        }
    ]

    items = await provider.browse("pocketcasts://starred")

    episodes = [item for item in items if isinstance(item, PodcastEpisode)]
    assert [episode.podcast.name for episode in episodes] == ["Podcast One"]


async def test_special_folder_episodes_use_the_name_from_the_payload(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A podcast title carried by the folder payload is used without a podcast lookup."""
    client.get_history.return_value = [
        {
            "uuid": "episode-1",
            "title": "Episode 1",
            "url": "https://example.com/ep1.mp3",
            "podcastUuid": "podcast-1",
            "podcastTitle": "Podcast One",
        }
    ]

    items = await provider.browse("pocketcasts://history")

    episodes = [item for item in items if isinstance(item, PodcastEpisode)]
    assert [episode.podcast.name for episode in episodes] == ["Podcast One"]
    client.get_podcast.assert_not_called()


async def test_special_folder_looks_each_podcast_up_once(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Episodes of the same podcast share a single name lookup for the whole folder."""
    client.get_history.return_value = [
        {
            "uuid": f"episode-{index}",
            "title": f"Episode {index}",
            "url": f"https://example.com/ep{index}.mp3",
            "podcast": "podcast-1",
        }
        for index in (1, 2, 3)
    ]

    items = await provider.browse("pocketcasts://history")

    episodes = [item for item in items if isinstance(item, PodcastEpisode)]
    assert [episode.podcast.name for episode in episodes] == ["Podcast One"] * 3
    assert client.get_podcast.await_count == 1


async def test_podcast_gets_its_genres(provider: PocketCastsProvider, client: AsyncMock) -> None:
    """Each category line, sub-genres included, becomes a genre."""
    client.get_podcast.return_value = {
        "uuid": "podcast-1",
        "title": "Podcast One",
        "category": "Science\n  Physics\n  Mathematics",
    }

    podcast = await provider.get_podcast("podcast-1")

    assert podcast.metadata.genres == {"Science", "Physics", "Mathematics"}


async def test_podcast_without_category_is_spoken_word(provider: PocketCastsProvider) -> None:
    """A podcast without a category falls back to Spoken Word."""
    podcast = await provider.get_podcast("podcast-1")

    assert podcast.metadata.genres == {"Spoken Word"}


async def test_sync_flags_episodes_that_have_a_transcript(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """The episode listing reports transcript availability without fetching any of them."""
    client.get_podcast_episodes.return_value = (
        "Podcast One",
        [
            _feed_episode(uuid="episode-1"),
            _feed_episode(uuid="episode-2"),
        ],
    )
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    client.get_show_notes.return_value = {
        "episode-1": {"transcripts": [{"url": "https://example.com/ep1.vtt", "type": "text/vtt"}]}
    }

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert [episode.metadata.has_transcript for episode in episodes] == [True, False]
    cast("MagicMock", provider.mass.http_session).get.assert_not_called()
    client.get_show_notes.assert_awaited_once()


PUBLISHER_TRANSCRIPT = [{"url": "https://example.com/ep1.srt", "type": "application/srt"}]
GENERATED_TRANSCRIPT = [{"url": "https://example.com/ep1.vtt", "type": "text/vtt"}]


async def test_free_account_gets_no_generated_transcripts(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Generated transcripts are a paid perk, so a free account does not see them."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(uuid="episode-1")])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    client.get_show_notes.return_value = {
        "episode-1": {"generated_transcripts": GENERATED_TRANSCRIPT}
    }

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert episodes[0].metadata.has_transcript is False
    assert await provider.get_podcast_episode_transcript("podcast-1:episode-1") == (None, None)


async def test_paid_account_gets_generated_transcripts(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A paid account falls back to the generated transcript when the publisher has none."""
    client.has_paid_plan.return_value = True
    client.get_show_notes.return_value = {
        "episode-1": {"generated_transcripts": GENERATED_TRANSCRIPT}
    }
    with patch(
        "music_assistant.providers.pocketcasts.get_episode_transcript",
        AsyncMock(return_value=("Some words.", [])),
    ) as fetch:
        await provider.get_podcast_episode_transcript("podcast-1:episode-1")

    assert fetch.await_args is not None
    assert fetch.await_args.kwargs["transcripts"] == GENERATED_TRANSCRIPT


async def test_paid_account_prefers_the_publisher_transcript(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """The publisher's own transcript wins over the generated one."""
    client.has_paid_plan.return_value = True
    client.get_show_notes.return_value = {
        "episode-1": {
            "transcripts": PUBLISHER_TRANSCRIPT,
            "generated_transcripts": GENERATED_TRANSCRIPT,
        }
    }
    with patch(
        "music_assistant.providers.pocketcasts.get_episode_transcript",
        AsyncMock(return_value=("Some words.", [])),
    ) as fetch:
        await provider.get_podcast_episode_transcript("podcast-1:episode-1")

    assert fetch.await_args is not None
    assert fetch.await_args.kwargs["transcripts"] == PUBLISHER_TRANSCRIPT


async def test_unreadable_plan_is_treated_as_free(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """When the plan cannot be read, generated transcripts stay hidden."""
    client.has_paid_plan.side_effect = ProviderUnavailableError("boom")
    client.get_show_notes.return_value = {
        "episode-1": {"generated_transcripts": GENERATED_TRANSCRIPT}
    }

    assert await provider.get_podcast_episode_transcript("podcast-1:episode-1") == (None, None)


async def test_client_reports_a_paid_plan() -> None:
    """The client reads the paid flag from the subscription status."""
    client = PocketCastsClient(MagicMock(), MagicMock())
    client._request = AsyncMock(return_value={"paid": 1, "tier": "Plus"})  # type: ignore[method-assign]

    assert await client.has_paid_plan() is True
    client._request = AsyncMock(return_value={"paid": 0})  # type: ignore[method-assign]
    assert await client.has_paid_plan() is False


async def test_client_keeps_generated_transcripts_apart() -> None:
    """Show notes keep the generated transcripts separate from the publisher's."""
    client = PocketCastsClient(MagicMock(), MagicMock())
    client._request = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "podcast": {
                "episodes": [
                    {
                        "uuid": "episode-1",
                        "transcripts": PUBLISHER_TRANSCRIPT,
                        "pocket_casts_transcripts": GENERATED_TRANSCRIPT,
                    }
                ]
            }
        }
    )

    assert await client.get_show_notes("podcast-1") == {
        "episode-1": {
            "transcripts": PUBLISHER_TRANSCRIPT,
            "generated_transcripts": GENERATED_TRANSCRIPT,
        }
    }


async def test_sync_survives_unavailable_transcripts(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A failing transcript lookup must not abort the listing, and leaves the flag unknown."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(uuid="episode-1")])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    client.get_show_notes.side_effect = ProviderUnavailableError("boom")

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert [episode.item_id for episode in episodes] == ["podcast-1:episode-1"]
    assert episodes[0].metadata.has_transcript is None


async def test_sync_survives_exhausted_transcript_retries(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """A throttled-out transcript lookup must not abort the episode listing either."""
    client.get_podcast_episodes.return_value = ("Podcast One", [_feed_episode(uuid="episode-1")])
    client.get_in_progress_episodes.return_value = []
    client.get_history.return_value = []
    client.get_show_notes.side_effect = RetriesExhausted("gave up")

    episodes = [episode async for episode in provider.get_podcast_episodes("podcast-1")]

    assert [episode.item_id for episode in episodes] == ["podcast-1:episode-1"]


async def test_episode_transcript_is_fetched_on_demand(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """The transcript document is retrieved on demand, not with the episode."""
    client.get_show_notes.return_value = {
        "episode-1": {"transcripts": [{"url": "https://example.com/ep1.vtt", "type": "text/vtt"}]}
    }
    with patch(
        "music_assistant.providers.pocketcasts.get_episode_transcript",
        AsyncMock(return_value=("Some words.", [])),
    ) as fetch:
        text, _ = await provider.get_podcast_episode_transcript("podcast-1:episode-1")

    assert text == "Some words."
    assert fetch.await_args is not None
    assert fetch.await_args.kwargs["transcripts"] == [
        {"url": "https://example.com/ep1.vtt", "type": "text/vtt"}
    ]


async def test_episode_transcript_absent_yields_nothing(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """An episode without a transcript returns nothing rather than raising."""
    client.get_show_notes.return_value = {}
    assert await provider.get_podcast_episode_transcript("podcast-1:episode-1") == (None, None)


async def test_episode_no_longer_carries_the_transcript(
    provider: PocketCastsProvider, client: AsyncMock
) -> None:
    """Fetching an episode reports transcript availability without the transcript itself."""
    client.get_episode_details.return_value = {
        "uuid": "episode-1",
        "title": "Episode 1",
        "url": "https://example.com/ep1.mp3",
        "duration": 1800,
    }
    client.get_show_notes.return_value = {
        "episode-1": {"transcripts": [{"url": "https://example.com/ep1.vtt", "type": "text/vtt"}]}
    }

    episode = await provider.get_podcast_episode("podcast-1:episode-1")

    assert episode.metadata.has_transcript is True
    assert episode.metadata.transcript is None
    assert episode.metadata.transcript_cues is None
