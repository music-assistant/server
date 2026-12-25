"""Tests for the playback quirks a user tries on a protocol until the server restarts."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import PlaybackState, PlayerFeature

from music_assistant.controllers.players.config_changes import CONFIG_CHANGE_RESUME_DELAY
from music_assistant.models.player_protocol import PlaybackQuirk
from tests.scenarios.harness import DEFAULT_FEATURES, FakeProtocol, Scenario

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant.models.player import Player

DECLARED = {PlaybackQuirk.FETCHES_FILES}


@pytest.fixture(autouse=True)
def declared_quirks() -> Iterator[None]:
    """Let every speaker of the scenario declare one quirk."""
    with patch.object(FakeProtocol, "default_playback_quirks", DECLARED):
        yield


async def _speaker(scenario: Scenario) -> tuple[FakeProtocol, Player]:
    """Return a DLNA speaker and its player."""
    provider = await scenario.add_provider("dlna")
    speaker = provider.protocol("dlna-kitchen", "Kitchen")
    await scenario.register(speaker)
    await scenario.idle()
    player = scenario.mass.players.get_player(scenario.single_player(speaker).player_id)
    assert player is not None
    return speaker, player


async def test_the_tried_quirks_replace_the_declared_ones(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """What the user tries is what the server delivers by, and is logged once."""
    speaker, _ = await _speaker(scenario)
    players = scenario.mass.players
    tried = {PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE, PlaybackQuirk.REQUIRES_CONTENT_LENGTH}
    assert players.get_playback_quirks_override("dlna-kitchen") is None

    with caplog.at_level(logging.INFO):
        for _ in range(2):
            await players.override_playback_quirks(speaker, tried)

    assert speaker.playback_quirks == tried
    assert speaker.declared_playback_quirks == DECLARED
    assert players.get_playback_quirks_override("dlna-kitchen") == tried
    (line,) = [r.getMessage() for r in caplog.records if "quirks override" in r.getMessage()]
    assert line == (
        "Playback quirks override of dlna-kitchen set (added: requires_content_length, "
        "requires_zero_wav_data_size, removed: fetches_files)"
    )


async def test_no_quirks_at_all_can_be_tried(scenario: Scenario) -> None:
    """A player whose only quirk is taken away has none."""
    speaker, _ = await _speaker(scenario)

    await scenario.mass.players.override_playback_quirks(speaker, set())

    assert speaker.playback_quirks == set()


async def test_the_declared_quirks_end_the_try(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """Exactly the declared quirks clear the override, which is logged with what it was."""
    speaker, _ = await _speaker(scenario)
    players = scenario.mass.players
    await players.override_playback_quirks(speaker, set())
    caplog.clear()

    with caplog.at_level(logging.INFO):
        await players.override_playback_quirks(speaker, set(DECLARED))

    assert speaker.playback_quirks == DECLARED
    assert players.get_playback_quirks_override("dlna-kitchen") is None
    (line,) = [r.getMessage() for r in caplog.records if "quirks override" in r.getMessage()]
    assert line == (
        "Playback quirks override of dlna-kitchen cleared, was "
        "(added: none, removed: fetches_files)"
    )


async def test_the_try_outlives_a_provider_reload_and_ends_at_a_restart(
    scenario: Scenario,
) -> None:
    """The override holds for the protocol its provider registers anew, until the server restarts."""
    speaker, _ = await _speaker(scenario)
    await scenario.mass.players.override_playback_quirks(speaker, set())

    await scenario.reload_provider(scenario.provider("dlna"))
    await scenario.idle()

    reloaded = scenario.protocol("dlna-kitchen")
    assert reloaded is not speaker
    assert reloaded.playback_quirks == set()
    await scenario.restart()
    await scenario.idle()
    assert scenario.protocol("dlna-kitchen").playback_quirks == DECLARED


async def test_what_plays_is_started_again_when_the_quirks_change(scenario: Scenario) -> None:
    """A queue that plays gets a new stream for other quirks, and is left alone without a change."""
    speaker, player = await _speaker(scenario)
    players = scenario.mass.players
    await scenario.play(player.player_id)
    states: list[PlaybackState] = []
    with patch.object(speaker, "play_media", AsyncMock(wraps=speaker.play_media)) as play_media:
        for quirks in (set(DECLARED), set()):
            await players.override_playback_quirks(speaker, quirks)
            states.append(player.playback_state)
        play_media.assert_not_awaited()
        await scenario.advance(CONFIG_CHANGE_RESUME_DELAY + 5)
        states.append(player.playback_state)

    assert states == [PlaybackState.PLAYING, PlaybackState.IDLE, PlaybackState.PLAYING]
    play_media.assert_awaited_once()


async def test_a_synced_player_ends_its_try_without_a_restart(scenario: Scenario) -> None:
    """The group plays on when a synced player stops trying: its leader fetches the audio."""
    provider = await scenario.add_provider("sonos")
    features = {*DEFAULT_FEATURES, PlayerFeature.SET_MEMBERS}
    leader, member = (
        provider.protocol(
            protocol_id, name, supported_features=set(features), can_group_with={other_id}
        )
        for protocol_id, name, other_id in (
            ("sonos-kitchen", "Kitchen", "sonos-office"),
            ("sonos-office", "Office", "sonos-kitchen"),
        )
    )
    for speaker in (leader, member):
        await scenario.register(speaker)
    await scenario.idle()
    leader_id, member_id = (
        scenario.single_player(speaker).player_id for speaker in (leader, member)
    )
    players = scenario.mass.players
    await players.override_playback_quirks(member, set())
    await players.cmd_set_members(leader_id, player_ids_to_add=[member_id])
    await scenario.idle()
    await scenario.play(leader_id)
    state = scenario.player(member_id)
    assert state is not None
    assert state.synced_to == leader_id
    leader.commands.clear()

    await players.override_playback_quirks(member, set(DECLARED))
    await scenario.advance(CONFIG_CHANGE_RESUME_DELAY + 5)

    assert players.get_playback_quirks_override(member.protocol_id) is None
    assert leader.commands == []
    queue = scenario.queue(leader_id)
    assert queue is not None
    assert queue.state == PlaybackState.PLAYING
