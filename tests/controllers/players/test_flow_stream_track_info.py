"""Tests for what a player is told about the media when it starts to play a queue."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import MediaType, PlayerFeature
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import CONF_PLAYBACK_METHOD, MASS_LOGO_ONLINE, PlaybackMethod

# the real server with fake providers
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.test_grouping import GROUPING, _group, _player_id, _speakers, _state

if TYPE_CHECKING:
    from tests.scenarios.harness import FakeProtocol, Scenario

OTHER_TRACK_URI = "test://track/0_0_1"


async def _kitchen(
    scenario: Scenario,  # noqa: F811
    method: PlaybackMethod = PlaybackMethod.CONTINUOUS,
) -> tuple[FakeProtocol, str]:
    """Attach the speaker Kitchen that plays a queue with the given method, with its player id."""
    _, (kitchen,) = await _speakers(scenario, "Kitchen")
    await _set_method(scenario, kitchen, method)
    return kitchen, _player_id(scenario, kitchen)


async def _set_method(
    scenario: Scenario,  # noqa: F811
    speaker: FakeProtocol,
    method: PlaybackMethod,
) -> None:
    """Set how a speaker plays a queue."""
    await scenario.report(speaker, supported_features={*GROUPING, PlayerFeature.ENQUEUE})
    scenario.mass.config.set_protocol_value(speaker.protocol_id, CONF_PLAYBACK_METHOD, method.value)
    assert speaker.playback_method is method


def _told(speaker: FakeProtocol) -> PlayerMedia:
    """Return the media a speaker was last told to play."""
    media = [command[1] for command in speaker.commands if command[0] == "play_media"][-1]
    assert isinstance(media, PlayerMedia)
    return media


async def test_a_continuous_stream_is_told_without_its_first_track(
    scenario: Scenario,  # noqa: F811
) -> None:
    """The player gets the whole queue as one stream, so it is not told of its first track."""
    kitchen, kitchen_id = await _kitchen(scenario)

    await scenario.play(kitchen_id)

    told = _told(kitchen)
    assert (told.title, told.image_url) == ("Music Assistant", MASS_LOGO_ONLINE)
    assert (told.artist, told.album, told.duration, told.stream_duration) == (None,) * 4
    queue = scenario.mass.player_queues.get_active_queue(kitchen_id)
    assert queue is not None
    assert queue.current_item is not None
    assert told.queue_item_id == queue.current_item.queue_item_id
    assert told.source_id == queue.queue_id
    assert told.media_type == MediaType.TRACK


async def test_the_player_shows_the_track_of_its_queue_during_a_continuous_stream(
    scenario: Scenario,  # noqa: F811
) -> None:
    """What Music Assistant shows follows the queue, whatever the speaker was told."""
    kitchen, kitchen_id = await _kitchen(scenario)

    for uri in ("test://track/0_0_0", OTHER_TRACK_URI):
        await scenario.play(kitchen_id, uri)
        await scenario.idle()

        assert _told(kitchen).title == "Music Assistant"
        queue = scenario.mass.player_queues.get_active_queue(kitchen_id)
        assert queue is not None
        assert queue.current_item is not None
        assert queue.current_item.media_item is not None
        shown = _state(scenario, kitchen_id).current_media
        assert shown is not None
        assert shown.title == queue.current_item.media_item.name
        assert shown.duration == queue.current_item.duration
        assert shown.artist


@pytest.mark.parametrize("method", [PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.PLAYER_QUEUE])
async def test_a_player_that_gets_every_track_is_told_the_track(
    scenario: Scenario,  # noqa: F811
    method: PlaybackMethod,
) -> None:
    """A player that gets a stream per track is told which track it is."""
    kitchen, kitchen_id = await _kitchen(scenario, method)

    await scenario.play(kitchen_id)

    _assert_is_the_track(scenario, _told(kitchen), kitchen_id)


@pytest.mark.parametrize(
    "media",
    [
        PlayerMedia(uri="station", media_type=MediaType.RADIO, title="Station", queue_item_id="q1"),
        PlayerMedia(uri="line_in", media_type=MediaType.AUDIO_SOURCE, title="Line-in"),
        PlayerMedia(uri="http://clip", media_type=MediaType.ANNOUNCEMENT, title="Doorbell"),
        PlayerMedia(uri="http://group", media_type=MediaType.FLOW_STREAM, title="Downstairs"),
    ],
    ids=lambda media: media.media_type.value,
)
async def test_what_is_no_track_of_a_continuous_stream_keeps_its_name(
    scenario: Scenario,  # noqa: F811
    media: PlayerMedia,
) -> None:
    """A station, a live source, an announcement and the stream of a group have their own name."""
    kitchen, kitchen_id = await _kitchen(scenario)

    await scenario.mass.players.play_media(kitchen_id, media)

    assert _told(kitchen) is media


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_group_gets_the_track_to_play(
    scenario: Scenario,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    group_type: str,
) -> None:
    """A group is no display: it gets the track, and a leader that plays it is told none."""
    _, speakers = await _speakers(scenario, "Kitchen", "Office")
    member_ids = [_player_id(scenario, speaker) for speaker in speakers]
    group_id = await _group(scenario, group_type, *member_ids, dynamic=False)
    # a sync group plays a queue as its leader does, which it has once it plays
    await scenario.play(group_id)
    player = scenario.mass.players.get_player(group_id)
    assert player is not None
    group = player.own_protocol
    assert group is not None
    assert group.flow_mode
    play_media = AsyncMock(side_effect=group.play_media)
    monkeypatch.setattr(group, "play_media", play_media)

    await scenario.play(group_id, OTHER_TRACK_URI)
    await scenario.idle()

    assert play_media.await_args is not None
    _assert_is_the_track(scenario, play_media.await_args.args[0], group_id)
    if group_type == "sync_group":
        assert _told(speakers[0]).title == "Music Assistant"
    await scenario.mass.players.cmd_stop(group_id)


async def test_a_player_without_an_http_stream_is_told_the_track(
    scenario: Scenario,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that is fed its audio keeps the track, as no request shows on its display."""
    kitchen, kitchen_id = await _kitchen(scenario)
    monkeypatch.setattr(type(kitchen), "uses_http_streaming", False)

    await scenario.play(kitchen_id)

    _assert_is_the_track(scenario, _told(kitchen), kitchen_id)


def _assert_is_the_track(
    scenario: Scenario,  # noqa: F811
    media: PlayerMedia,
    player_id: str,
) -> None:
    """Check that media tells which track the queue of a player plays."""
    queue = scenario.mass.player_queues.get_active_queue(player_id)
    assert queue is not None
    assert queue.current_item is not None
    assert queue.current_item.media_item is not None
    assert media.title == queue.current_item.media_item.name
    assert media.duration == queue.current_item.duration
