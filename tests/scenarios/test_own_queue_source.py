"""
The own queue of a player as its source, named the way a client names it.

Inside the server a player holds its own queue as active source by the queue's id, while its
source list and the clients name that queue by the id of the player. A command that names the
queue by the player's id finds it, and a player that is handed its own queue again keeps playing.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from music_assistant_models.enums import PlayerFeature, RepeatMode
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.models.player import PlayerMedia

from .harness import DEFAULT_FEATURES, FakeProtocol, Scenario
from .test_commands import _names, _speaker_with_an_input

# a streaming app on the device itself, which takes the player over
DEVICE_APP = "spotify"


async def _playing_speaker(scenario: Scenario) -> tuple[FakeProtocol, str, str]:
    """Return a speaker that plays its own queue, the id of its player and that of its queue."""
    speaker, player_id = await _speaker_with_an_input(scenario)
    # it takes the next track ahead, which a repeated queue hands it
    await scenario.report(
        speaker,
        supported_features={*DEFAULT_FEATURES, PlayerFeature.SELECT_SOURCE, PlayerFeature.ENQUEUE},
    )
    await scenario.play(player_id)
    return speaker, player_id, scenario.mass.player_queues.queue_id_for(player_id)


def _holds_its_queue(scenario: Scenario, player_id: str, queue_id: str) -> bool:
    """Return whether the player holds its own queue as active source and the queue follows it."""
    player = scenario.mass.players.get_player(player_id)
    queue = scenario.queue(queue_id)
    assert player is not None
    assert queue is not None
    return player.active_source == queue_id and queue.active


async def _taken_over_by_an_app(scenario: Scenario, speaker: FakeProtocol, queue_id: str) -> None:
    """Let an app on the device take the player away from its queue."""
    await scenario.report(speaker, active_source=DEVICE_APP)
    await scenario.idle()
    queue = scenario.queue(queue_id)
    assert queue is not None
    assert not queue.active


async def _aim_at_the_queue_by_the_player_id(
    scenario: Scenario, command: str, player_id: str
) -> None:
    """Send shuffle or repeat to the queue of a player, named by the id of the player."""
    players = scenario.mass.players
    if command == "shuffle":
        await players.cmd_shuffle(player_id, shuffle_enabled=True, source_id=player_id)
    else:
        await players.cmd_repeat(player_id, RepeatMode.ALL, source_id=player_id)


@pytest.mark.parametrize("source", ["player_id", None], ids=["by_the_player_id", "by_default"])
async def test_a_player_that_is_handed_its_own_queue_again_plays_on(
    scenario: Scenario, source: str | None
) -> None:
    """Selecting the queue a player plays, as a client names it, does not stop the player."""
    speaker, player_id, queue_id = await _playing_speaker(scenario)
    speaker.commands.clear()

    await scenario.mass.players.select_source(
        player_id, player_id if source == "player_id" else None
    )
    await scenario.idle()

    assert "stop" not in _names(speaker)
    assert _holds_its_queue(scenario, player_id, queue_id)
    # a client sees the queue as the source the player plays, by the id of the player
    sent = scenario.player_as_sent(player_id)
    assert sent is not None
    assert sent.active_source == player_id
    assert [source.id for source in sent.source_list] == ["hdmi", player_id]


@pytest.mark.parametrize("source", ["player_id", None], ids=["by_the_player_id", "by_default"])
async def test_a_player_that_selects_its_queue_back_holds_it_by_the_queue_id(
    scenario: Scenario, source: str | None
) -> None:
    """The queue a client selects by the id of its player is the one the player follows."""
    speaker, player_id, queue_id = await _playing_speaker(scenario)
    await _taken_over_by_an_app(scenario, speaker, queue_id)

    await scenario.mass.players.select_source(
        player_id, player_id if source == "player_id" else None
    )
    await scenario.idle()

    assert _holds_its_queue(scenario, player_id, queue_id)


async def test_a_resume_of_the_queue_by_the_player_id_plays_the_queue(
    scenario: Scenario,
) -> None:
    """A resume that names the queue by the id of its player starts the queue again."""
    speaker, player_id, queue_id = await _playing_speaker(scenario)
    await scenario.mass.player_queues.stop(queue_id)
    await scenario.idle()
    speaker.commands.clear()

    task = await scenario.command(scenario.mass.players.cmd_resume(player_id, source=player_id))
    await scenario.idle()
    await task

    assert "play_media" in _names(speaker)
    assert _holds_its_queue(scenario, player_id, queue_id)


async def test_media_a_client_hands_back_plays_as_the_queue_it_came_from(
    scenario: Scenario,
) -> None:
    """The current media a client holds names the queue by its player, and the queue resumes."""
    speaker, player_id, queue_id = await _playing_speaker(scenario)
    state = scenario.player(player_id)
    assert state is not None
    assert state.current_media is not None
    # what a client holds: the media as it was sent, with the queue named by the id of its player
    held_media = replace(PlayerMedia.from_dict(state.current_media.to_dict()), source_id=player_id)
    await _taken_over_by_an_app(scenario, speaker, queue_id)
    # the app shows what it plays itself
    await scenario.report(speaker, current_media=PlayerMedia(uri="spotify:track:1"))
    speaker.commands.clear()

    task = await scenario.command(scenario.mass.players.cmd_resume(player_id, media=held_media))
    # the device leaves the app for the stream it was handed
    await scenario.report(speaker, active_source=None)
    await scenario.idle()
    await task

    played = [command[1] for command in speaker.commands if command[0] == "play_media"]
    assert played
    # media of the playback session the queue runs now, which a device can fetch the stream of
    session_id = scenario.mass.player_queues.queue_data(queue_id).session_id
    assert session_id is not None
    assert (played[-1].source_id, played[-1].queue_session_id) == (queue_id, session_id)
    assert _holds_its_queue(scenario, player_id, queue_id)


@pytest.mark.parametrize("command", ["shuffle", "repeat"])
async def test_a_queue_command_aimed_at_the_queue_by_the_player_id_reaches_it(
    scenario: Scenario, command: str
) -> None:
    """Shuffle and repeat aimed at the queue by the id of its player change the queue."""
    _speaker, player_id, queue_id = await _playing_speaker(scenario)

    await _aim_at_the_queue_by_the_player_id(scenario, command, player_id)
    await scenario.idle()

    queue = scenario.queue(queue_id)
    assert queue is not None
    if command == "shuffle":
        assert queue.shuffle_enabled
    else:
        assert queue.repeat_mode == RepeatMode.ALL


@pytest.mark.parametrize("command", ["shuffle", "repeat"])
async def test_a_queue_command_aimed_at_a_queue_that_lost_the_player_is_refused(
    scenario: Scenario, command: str
) -> None:
    """Aimed at the queue after an app took the player over, the command reaches neither."""
    speaker, player_id, queue_id = await _playing_speaker(scenario)
    await _taken_over_by_an_app(scenario, speaker, queue_id)

    with pytest.raises(PlayerCommandFailed) as refused:
        await _aim_at_the_queue_by_the_player_id(scenario, command, player_id)

    assert refused.value.translation_key == "source_no_longer_playing"
    queue = scenario.queue(queue_id)
    assert queue is not None
    assert not queue.shuffle_enabled
    assert queue.repeat_mode != RepeatMode.ALL
