"""Tests for a Sendspin multi-channel player whose set changes while it follows DSP changes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .test_member_dsp_handover import _PlayingMembers
from .test_multi_channel import (
    LEFT,
    PAN_LEFT,
    RIGHT,
    _compose,
    _go_away,
    _quick_speaker_changes,  # noqa: F401
    _sendspin,
    _set_of,
)

if TYPE_CHECKING:
    import pytest

    from music_assistant.mass import MusicAssistant

# On the real clock, unlike the other multi-channel tests: these wait on real filter processes,
# which a clock that jumps ahead whenever the loop waits would time out before they answer.


async def test_a_speaker_that_goes_away_while_the_set_follows_dsp_changes_switches_live(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    In a session that follows DSP changes, the speaker that plays on takes every channel live.

    It keeps its filter process, which plays without the pan of its own channel from then on,
    and the change counts as heard, so the playback does not start again.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    # combining the speakers has a change of channels waiting too, which is not the one to hear
    mass.cancel_timer(f"sendspin_mc_channels_{set_protocol.protocol_id}")
    session = set_protocol.playback_session
    mass.streams.audio.mark_dsp_live(mass.config.get_player_dsp_config_id(player.player_id))
    session._switching = session._short_buffer = True
    left = await session._sync_member_pipeline(LEFT)
    processor = left.processor
    assert PAN_LEFT in left.config.filter_params
    remove_handler = mass.streams.audio.add_live_dsp_handler(session._hand_over_dsp)
    hand_over_dsp = mass.streams.audio.hand_over_dsp
    heard: list[float | None] = []

    async def record_hand_over(dsp_config_id: str, **kwargs: bool) -> float | None:
        heard.append(await hand_over_dsp(dsp_config_id, **kwargs))
        return heard[-1]

    monkeypatch.setattr(mass.streams.audio, "hand_over_dsp", record_hand_over)
    playing = _PlayingMembers(session, [left])
    await playing.play(10)

    _go_away(sendspin, RIGHT)
    await playing.play_until(lambda: bool(heard))
    await playing.finish()
    remove_handler()

    # a time, not None, for a change every stream that plays took
    assert len(heard) == 1
    assert heard[0] is not None
    assert left.processor is processor
    assert left.config.requires_transform
    assert PAN_LEFT not in left.config.filter_params
