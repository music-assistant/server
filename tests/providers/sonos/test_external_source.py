"""Tests for playback that another controller loaded on a Sonos speaker over UPnP."""

from typing import TYPE_CHECKING, Any, cast

import pytest
from aiosonos.api.models import PlayBackState as SonosPlayBackState
from music_assistant_models.enums import PlaybackState

from music_assistant.providers.sonos.const import SOURCE_EXTERNAL
from tests.providers.sonos.test_foreign_session import (
    MEMBER,
    MEMBER_PLAYER,
    OUR_SESSION,
    SPEAKER,
    _cloud_queue_container,
    _evicted,
    _mass,
    _play,
    _player,
    _queue_id,
    _queue_media,
    _report,
    _speaker,
    _update,
)

if TYPE_CHECKING:
    from aiosonos.api.models import MetadataStatus, PlaybackStatus
    from aiosonos.group import SonosGroup

# what a speaker says it accepts while it plays a file, a radio stream and its own queue
FILE_ACTIONS = {"canPlay": True, "canPause": True, "canSeek": True, "canSkip": False}
STREAM_ACTIONS = {"canPlay": True, "canPause": False, "canSeek": False, "canSkip": False}
QUEUE_ACTIONS = {"canPlay": True, "canPause": True, "canSeek": True, "canSkip": True}


def _report_nameless(
    group: SonosGroup | None,
    state: SonosPlayBackState = SonosPlayBackState.PLAYBACK_STATE_PLAYING,
    actions: dict[str, bool] | None = None,
    track: dict[str, Any] | None = None,
) -> None:
    """Let the speaker report what it does for a load of another controller without a title."""
    assert group is not None
    group._handle_playback_status_update(
        cast(
            "PlaybackStatus",
            {
                "playbackState": state,
                "itemId": "xXmS8k5+ngWCVEw6M3Ef4qUYKkQ=",
                "positionMillis": 12000,
                "availablePlaybackActions": actions or FILE_ACTIONS,
                "playModes": {},
            },
        )
    )
    metadata: dict[str, Any] = {"container": {"_objectType": "container", "images": []}}
    if track is not None:
        metadata["currentItem"] = {"track": track}
    group._handle_metadata_status_update(cast("MetadataStatus", metadata))


@pytest.mark.parametrize(
    ("actions", "can_seek", "can_next_previous"),
    [(FILE_ACTIONS, True, False), (STREAM_ACTIONS, False, False), (QUEUE_ACTIONS, True, True)],
)
def test_a_nameless_load_is_an_external_source(
    actions: dict[str, bool], can_seek: bool, can_next_previous: bool
) -> None:
    """Test the load of another controller shows as a source with the controls that work."""
    mass = _mass()
    speaker = _speaker(mass)
    _report_nameless(speaker.client.player.group, actions=actions)

    queue = _update(mass, speaker)

    state = _player(speaker).state
    assert state.active_source == SOURCE_EXTERNAL
    assert state.playback_state == PlaybackState.PLAYING
    assert state.current_media is None
    assert queue.active is False
    source = next(x for x in state.source_list if x.id == SOURCE_EXTERNAL)
    assert source.name == "External source"
    assert source.passive is True
    assert source.can_play_pause is True
    assert source.can_seek is can_seek
    assert source.can_next_previous is can_next_previous


def test_a_track_the_speaker_names_is_shown() -> None:
    """Test a titled item in the speaker's own queue shows as what the source plays."""
    mass = _mass()
    speaker = _speaker(mass)
    _report_nameless(
        speaker.client.player.group,
        actions=QUEUE_ACTIONS,
        track={"type": "track", "name": "Shout", "durationMillis": 120000},
    )

    _update(mass, speaker)

    state = _player(speaker).state
    assert state.active_source == SOURCE_EXTERNAL
    assert state.current_media is not None
    assert (state.current_media.title, state.current_media.duration) == ("Shout", 120)


def test_the_external_source_lasts_through_a_pause_and_ends_with_a_stop() -> None:
    """Test a paused load is still the source, and a stopped one leaves the player's queue."""
    mass = _mass()
    speaker = _speaker(mass)
    group = speaker.client.player.group
    _report_nameless(group, SonosPlayBackState.PLAYBACK_STATE_PAUSED)
    _update(mass, speaker)
    paused = _player(speaker).state

    _report_nameless(group, SonosPlayBackState.PLAYBACK_STATE_IDLE)
    _update(mass, speaker)
    stopped = _player(speaker).state

    assert (paused.active_source, paused.playback_state) == (SOURCE_EXTERNAL, PlaybackState.PAUSED)
    assert stopped.active_source == _queue_id(mass)
    assert SOURCE_EXTERNAL not in [x.id for x in stopped.source_list]


async def test_a_queue_that_was_taken_over_is_no_longer_active() -> None:
    """Test our queue does not read as playing once another controller loaded something else."""
    mass = _mass()
    speaker = _speaker(mass)
    queue_id = _queue_id(mass)
    group = speaker.client.player.group
    assert group is not None
    await _play(speaker, _queue_media(queue_id), lambda: None)
    _player(speaker).set_active_mass_source(queue_id)
    _report(group, _cloud_queue_container(queue_id))
    was_active = _update(mass, speaker).active

    _evicted(speaker)
    _report_nameless(group)
    queue = _update(mass, speaker)

    assert was_active is True
    assert _player(speaker).state.active_source == SOURCE_EXTERNAL
    assert queue.active is False
    assert queue.state == PlaybackState.IDLE


def test_our_own_load_is_not_external_before_the_speaker_names_it() -> None:
    """Test a queue of ours stays the source while the speaker still reports the old container."""
    mass = _mass()
    speaker = _speaker(mass)
    group = speaker.client.player.group
    assert group is not None
    group.active_session_id = OUR_SESSION
    _report_nameless(group)

    _update(mass, speaker)

    assert _player(speaker).state.active_source == _queue_id(mass)


def test_our_queue_on_another_output_is_not_external() -> None:
    """Test our queue stays the source while another output, such as DLNA, plays it."""
    mass = _mass()
    speaker = _speaker(mass)
    queue_id = _queue_id(mass)
    _player(speaker).set_active_mass_source(queue_id)
    _player(speaker).set_active_output_protocol("dlna_protocol_player")
    _report_nameless(speaker.client.player.group)

    _update(mass, speaker)

    assert _player(speaker).state.active_source == queue_id


def test_a_member_follows_the_external_source_of_its_leader() -> None:
    """Test a grouped speaker shows the source its leader plays."""
    mass = _mass()
    leader = _speaker(mass)
    member = _speaker(mass, MEMBER, MEMBER_PLAYER, leader=SPEAKER)
    leader.client.player.group_members = [SPEAKER, MEMBER]  # type: ignore[misc]
    _report_nameless(leader.client.player.group)

    _update(mass, leader, member)

    assert _player(member).state.active_source == SOURCE_EXTERNAL
