"""Moving the music of a player to another one."""

from __future__ import annotations

import pytest
from music_assistant_models.enums import PlaybackState

from .harness import Scenario
from .test_grouping import (
    _group,
    _grouping_commands,
    _player_id,
    _report_releases_late,
    _speakers,
    _state,
    _stop,
)


@pytest.mark.parametrize("dynamic", [False, True], ids=["fixed", "dynamic"])
@pytest.mark.parametrize(
    ("target_names", "reported"),
    [
        (("Kitchen", "Office", "Den", "Living"), "one by one"),
        (("Living", "Kitchen", "Office", "Den"), "one by one"),
        (("Living", "Kitchen", "Office", "Den"), "at once"),
    ],
    ids=["same_leader_late", "new_leader_late", "new_leader_at_once"],
)
async def test_a_move_between_sync_groups_that_share_speakers_plays_on_all_of_the_target(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    target_names: tuple[str, ...],
    reported: str,
    dynamic: bool,
) -> None:
    """
    The music of a sync group that Kitchen leads moves to one that shares its speakers.

    The leader of the target gets all other members in one command, so no speaker is left out
    or joins later.

    :param target_names: The speakers of the target, its leader first.
    :param reported: When Kitchen reports that it let go of the members of the source.
    :param dynamic: Whether the members of the two groups can change.
    """
    names = ("Kitchen", "Office", "Den", "Living")
    _, speakers = await _speakers(scenario, *names)
    by_name = dict(zip(names, speakers, strict=True))
    ids = {name: _player_id(scenario, speaker) for name, speaker in by_name.items()}
    source_id = await _group(
        scenario, "sync_group", *(ids[name] for name in names[:3]), dynamic=dynamic
    )
    target_id = await _group(
        scenario, "sync_group", *(ids[name] for name in target_names), dynamic=dynamic
    )
    await scenario.play(source_id)
    await scenario.idle()
    if reported == "one by one":
        _report_releases_late(scenario, monkeypatch, by_name["Kitchen"], interval=0.1)

    move = await scenario.command(scenario.mass.player_queues.transfer_queue(source_id, target_id))
    await scenario.idle()
    await move

    leader_name, *member_names = target_names
    target_ids = [ids[name] for name in target_names]
    assert _state(scenario, target_id).group_members == target_ids
    assert _state(scenario, target_id).playback_state == PlaybackState.PLAYING
    assert [_state(scenario, x).synced_to for x in target_ids[1:]] == [ids[leader_name]] * 3
    assert _grouping_commands(by_name[leader_name])[-1] == (
        "set_members",
        [by_name[name].protocol_id for name in member_names],
        None,
    )
    await _stop(scenario, target_id)
