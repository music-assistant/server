"""Tests for translating player commands into commands for a Samsung WAM speaker."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.player import PlayerMedia
from pywam.lib.exceptions import PywamError

from music_assistant.providers.samsung_wam.player import WamPlayer

from .conftest import LEADER_MAC, MAC_ADDRESS, speaker_attributes

# speaker commands retry after a wait, which these tests skip
pytestmark = pytest.mark.usefixtures("no_retry_wait")

_MEDIA = PlayerMedia(
    uri="spotify://track/1",
    media_type=MediaType.TRACK,
    title="Solid Rock",
    artist="Goanna",
    image_url="http://images/solid-rock.jpg",
    duration=275.4,
)


async def test_stop_pauses_and_forgets_the_position(player: WamPlayer, speaker: MagicMock) -> None:
    """The speaker has no stop, so stop pauses it, ends our stream and clears the position."""
    player.stream_active = True
    player._attr_elapsed_time = 80.0

    await player.playback.stop()

    speaker.cmd_pause.assert_awaited_once()
    assert player.stream_active is False
    assert player.elapsed_time is None


@pytest.mark.parametrize(
    ("active_source", "resumes_queue"),
    [(MAC_ADDRESS, True), ("Bluetooth", False)],
    ids=["our_stream", "input"],
)
async def test_play_resumes_the_queue_or_the_speaker(
    player: WamPlayer, speaker: MagicMock, active_source: str, resumes_queue: bool
) -> None:
    """Play resumes the queue while our stream is the source, otherwise the speaker itself."""
    player._attr_active_source = active_source

    await player.playback.play()

    resume = cast("AsyncMock", player.mass.player_queues.resume)
    if resumes_queue:
        resume.assert_awaited_once_with("kitchen")
        speaker.cmd_play.assert_not_awaited()
    else:
        speaker.cmd_play.assert_awaited_once()
        resume.assert_not_awaited()


async def test_play_after_a_pause_leaves_out_the_paused_time(player: WamPlayer) -> None:
    """The time a speaker was paused is not counted once it plays again."""
    player._attr_active_source = "Bluetooth"
    player._attr_playback_state = PlaybackState.PAUSED
    player._attr_elapsed_time = 50.0
    player._attr_elapsed_time_last_updated = 1000.0

    with patch("time.time", return_value=1030.0):
        await player.playback.play()
        player._attr_playback_state = PlaybackState.PLAYING

        assert player.corrected_elapsed_time == 50.0


async def test_pause_reads_back_the_exact_position(player: WamPlayer, speaker: MagicMock) -> None:
    """After pausing, the position is read from the speaker so the shown time is right."""
    speaker.client.request.return_value = MagicMock(data={"playtime": "93"})

    await player.playback.pause()

    speaker.cmd_pause.assert_awaited_once()
    assert player.elapsed_time == 93


async def test_play_media_sends_the_stream_with_its_details(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A track is sent as a stream URL with its title, artist, length and cover."""
    player._attr_active_source = "Wi-Fi"

    await player.playback.play_media(_MEDIA)

    speaker.select_source.assert_not_awaited()
    item = speaker.play_url.await_args.args[0]
    assert (item.url, item.title, item.description, item.duration, item.thumbnail) == (
        "http://ma/single/kitchen.flac",
        "Solid Rock",
        "Goanna",
        "275",
        "http://images/solid-rock.jpg",
    )
    assert player.stream_active is True
    assert player.elapsed_time == 0


async def test_play_media_switches_to_wifi_first(player: WamPlayer, speaker: MagicMock) -> None:
    """A speaker on another input is switched to Wi-Fi before the stream is sent."""
    player._attr_active_source = "Bluetooth"

    def switch(source: str) -> None:
        speaker.attribute = speaker_attributes(source=source)
        player.state_sync.refresh_state(notify_provider=True)

    speaker.select_source.side_effect = switch

    await player.playback.play_media(_MEDIA)

    sent = [name for name, *_ in speaker.mock_calls if name in ("select_source", "play_url")]
    assert sent == ["select_source", "play_url"]
    speaker.select_source.assert_awaited_once_with("Wi-Fi")


async def test_play_media_on_a_group_member_is_refused(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A speaker that follows a group leader cannot play media of its own."""
    player.synced_to_internal = LEADER_MAC

    with pytest.raises(PlayerCommandFailed):
        await player.playback.play_media(_MEDIA)

    speaker.select_source.assert_not_awaited()
    speaker.play_url.assert_not_awaited()


async def test_failed_play_media_ends_our_stream(player: WamPlayer, speaker: MagicMock) -> None:
    """A stream the speaker refuses does not count as playing."""
    player._attr_active_source = "Wi-Fi"
    speaker.play_url.side_effect = PywamError("refused")

    with pytest.raises(PlayerCommandFailed):
        await player.playback.play_media(_MEDIA)

    assert player.stream_active is False


async def test_a_stream_the_speaker_refuses_once_is_sent_again(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A stream that fails to start once is sent again and plays."""
    player._attr_active_source = "Wi-Fi"
    speaker.play_url.side_effect = [PywamError("busy"), None]

    await player.playback.play_media(_MEDIA)

    assert speaker.play_url.await_count == 2
    assert player.stream_active is True


async def test_select_an_input_ends_our_stream(player: WamPlayer, speaker: MagicMock) -> None:
    """Choosing an input stops counting our stream as playing and shows the input right away."""
    player.stream_active = True
    player._attr_active_source = MAC_ADDRESS

    def switch(source: str) -> None:
        speaker.attribute = speaker_attributes(source=source, _playstatus="stop")
        player.state_sync.refresh_state(notify_provider=True)

    speaker.select_source.side_effect = switch

    await player.playback.select_source("Bluetooth")

    speaker.select_source.assert_awaited_once_with("Bluetooth")
    assert player.stream_active is False
    assert player.active_source == "Bluetooth"
    cast("MagicMock", player.player).set_active_mass_source.assert_called_once_with("Bluetooth")
    # our stream was ended on purpose, so nothing is cleaned up as if the speaker left by itself
    assert not cast("MagicMock", player.mass).started_tasks


async def test_select_the_current_input_sends_nothing(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """Choosing the input the speaker is already on only refreshes the state."""
    player._attr_active_source = "AUX"
    speaker.attribute = speaker_attributes(source="AUX", _playstatus="pause")

    await player.playback.select_source("AUX")

    speaker.select_source.assert_not_awaited()
    assert player.playback_state == PlaybackState.PAUSED


async def test_select_an_unknown_source_is_refused(player: WamPlayer, speaker: MagicMock) -> None:
    """A source the speaker does not have is refused without a command."""
    with pytest.raises(PlayerCommandFailed):
        await player.playback.select_source("HDMI")

    speaker.select_source.assert_not_awaited()


async def test_a_command_that_fails_once_is_retried(player: WamPlayer, speaker: MagicMock) -> None:
    """A speaker command that fails once is sent again and succeeds."""
    speaker.cmd_play.side_effect = [PywamError("busy"), None]
    player._attr_active_source = "Bluetooth"

    await player.playback.play()

    assert speaker.cmd_play.await_count == 2


async def test_a_lost_connection_is_reported_as_a_command_failure(
    player: WamPlayer, speaker: MagicMock, no_retry_wait: AsyncMock
) -> None:
    """A lost connection ends in a command failure after three tries, waiting longer each time."""
    speaker.cmd_pause.side_effect = ConnectionError("gone")

    with pytest.raises(PlayerCommandFailed, match="failed after 3 attempts"):
        await player.playback.pause()

    assert speaker.cmd_pause.await_count == 3
    assert [call.args[0] for call in no_retry_wait.await_args_list] == [1.0, 2.0]


async def test_a_refused_command_is_not_retried(
    player: WamPlayer, no_retry_wait: AsyncMock
) -> None:
    """A command the speaker can never carry out fails at once with its reason."""
    player.synced_to_internal = LEADER_MAC

    with pytest.raises(PlayerCommandFailed, match="is a group member"):
        await player.playback.play_media(_MEDIA)

    no_retry_wait.assert_not_awaited()


async def test_a_failing_input_switch_is_not_retried_by_play_media(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A switch to Wi-Fi that keeps failing is tried three times, not again for each play."""
    player._attr_active_source = "Bluetooth"
    speaker.select_source.side_effect = PywamError("busy")

    with pytest.raises(PlayerCommandFailed):
        await player.playback.play_media(_MEDIA)

    assert speaker.select_source.await_count == 3
    speaker.play_url.assert_not_awaited()
