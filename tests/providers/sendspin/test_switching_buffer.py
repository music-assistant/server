"""Tests for how far a Sendspin session buffers while it follows DSP changes live."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosendspin.clock import ManualClock
from aiosendspin.server.push_stream import PushStream
from music_assistant_models.dsp import DSPConfig, LoudnessFilter
from music_assistant_models.enums import MediaType

from music_assistant.controllers.streams.audio import LiveDspAnswer, StreamsAudio
from music_assistant.providers.sendspin.constants import MULTI_CHANNEL_ID_PREFIX
from music_assistant.providers.sendspin.multi_channel import SpeakerOutput
from music_assistant.providers.sendspin.playback import (
    _PRODUCER_BUFFER_LIMIT_US,
    _SWITCHING_BUFFER_LIMIT_US,
    SendspinPlaybackSession,
    _PipelineConfig,
)

from .test_dsp_channel_alignment import LEADER_ID, _SessionHarness
from .test_eof_drain import (
    SENDSPIN_FORMAT,
    SLICE_FRAMES,
    SLICE_US,
    _Client,
    _Group,
    _PlayerRole,
)


def test_switching_buffer_stays_above_the_lead_every_client_needs() -> None:
    """The short buffer of a session that follows DSP changes grows past the longest lead."""
    role = MagicMock()
    role.get_min_buffer_us.return_value = 500_000
    role.get_required_lead_time_us.return_value = 250_000
    client = MagicMock()
    client.roles_by_family.return_value = [role]
    session = object.__new__(SendspinPlaybackSession)
    session.player = MagicMock()
    session.player.api.group.clients = [MagicMock(), client]
    session.player.api.group.clients[0].roles_by_family.return_value = []

    assert session._switching_buffer_limit_us() == _SWITCHING_BUFFER_LIMIT_US

    role.get_required_lead_time_us.return_value = 4_000_000

    assert session._switching_buffer_limit_us() == 5_000_000


class _ClientWithRoles(_Client):
    """A client that also lists its roles by family."""

    def roles_by_family(self, family: str) -> list[_PlayerRole]:
        return [role for role in self.active_roles if role.role_family == family]


async def test_the_short_buffer_keeps_a_member_with_a_long_output_delay_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The output delay of a member comes on top of the short buffer, so no audio comes late."""
    clock = ManualClock(now_us_value=1_000_000)
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        clock.advance_us(round(seconds * 1_000_000))
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    group = _Group([_ClientWithRoles(_PlayerRole(0)), _ClientWithRoles(_PlayerRole(3_000_000))])
    push_stream = PushStream(loop=asyncio.get_running_loop(), clock=clock, group=group)  # type: ignore[arg-type]
    player = MagicMock()
    player.api.group = group
    session = SendspinPlaybackSession(player)
    # the lead of the delayed member is longer than the short buffer itself
    assert session._scheduled_lead_us() > session._switching_buffer_limit_us()
    try:
        expected_start_us = None
        for index in range(100):
            push_stream.prepare_audio(bytes([index + 1]) * (SLICE_FRAMES * 4), SENDSPIN_FORMAT)
            start_us = await push_stream.commit_audio()
            # a commit that does not start where the last one ended moved the play timeline on
            assert expected_start_us in (None, start_us)
            expected_start_us = start_us + SLICE_US
            await push_stream.sleep_to_limit_buffer(session._switching_buffer_limit_us())
        assert clock.now_us() > 1_000_000
    finally:
        push_stream.stop()


def _harness(monkeypatch: pytest.MonkeyPatch, client_ids: list[str]) -> _SessionHarness:
    """Return a session whose group holds these clients, each with a DSP config of its own."""
    harness = _SessionHarness(monkeypatch, dsp_ids=set())
    player = cast("Any", harness.session.player)
    player.provider.is_virtual_player.return_value = False
    player.provider.speaker_output.side_effect = SpeakerOutput
    player.mass.players.get_output_protocol.return_value = None
    clients = [MagicMock(client_id=client_id) for client_id in client_ids]
    for client in clients:
        client.roles_by_family.return_value = []
    player.api.group.clients = clients
    return harness


async def test_a_session_buffers_far_ahead_again_once_no_dsp_is_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session buffers little while a DSP is live, then far ahead for good, where it restarts."""
    harness = _harness(monkeypatch, [LEADER_ID])
    session = harness.session
    monkeypatch.setattr(
        session,
        "_read_pipeline_config",
        lambda player_id, **_kwargs: _PipelineConfig(False, (), dsp_config_id=player_id),
    )
    is_dsp_live = MagicMock(return_value=True)
    cast("Any", session.player).mass.streams.audio.is_dsp_live = is_dsp_live
    try:
        await harness.start()
        await harness.commit(2)
        assert await session._hand_over_dsp(LEADER_ID) == LiveDspAnswer(taken=True)
        is_dsp_live.return_value = False
        await harness.commit(2)
        # a save makes the DSP live again
        is_dsp_live.return_value = True
        await harness.commit(2)

        assert harness.buffer_limits_us == [
            *[_SWITCHING_BUFFER_LIMIT_US] * 3,
            *[_PRODUCER_BUFFER_LIMIT_US] * 4,
        ]
        assert await session._hand_over_dsp(LEADER_ID) == LiveDspAnswer(taken=False)
    finally:
        await harness.close()


async def test_a_session_that_started_with_the_long_buffer_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session that started while no DSP was live buffers far ahead until it ends."""
    harness = _harness(monkeypatch, [LEADER_ID])
    is_dsp_live = MagicMock(return_value=False)
    cast("Any", harness.session.player).mass.streams.audio.is_dsp_live = is_dsp_live
    try:
        await harness.start()
        await harness.commit(2)
        is_dsp_live.return_value = True
        await harness.commit(2)

        assert set(harness.buffer_limits_us) == {_PRODUCER_BUFFER_LIMIT_US}
    finally:
        await harness.close()


async def test_a_session_with_a_member_that_plays_loudness_keeps_the_long_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loudness that follows a member's volume never makes its session buffer little."""
    harness = _harness(monkeypatch, [LEADER_ID])
    mass = MagicMock()
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True, filters=[LoudnessFilter(enabled=True, reference_volume=40)]
    )
    player = cast("Any", harness.session.player)
    player.mass.streams.audio.is_dsp_live = StreamsAudio(mass).is_dsp_live
    monkeypatch.setattr(
        harness.session,
        "_read_pipeline_config",
        lambda player_id: _PipelineConfig(
            True, ("volume=1.0",), dsp_config_id=player_id, follows_volume=True
        ),
    )
    try:
        await harness.start()
        await harness.commit(2)

        assert set(harness.buffer_limits_us) == {_PRODUCER_BUFFER_LIMIT_US}
    finally:
        await harness.close()


@pytest.mark.parametrize("client_id", ["not-a-member-yet", "sendspin_mc_without-speakers-yet"])
async def test_a_session_follows_the_live_dsp_of_a_client_that_is_no_member_yet(
    monkeypatch: pytest.MonkeyPatch, client_id: str
) -> None:
    """A client of the group counts before the session has it, or its speakers, as a member."""
    harness = _harness(monkeypatch, [LEADER_ID, client_id])
    player = cast("Any", harness.session.player)
    player.provider.is_silent_client.side_effect = lambda player_id: player_id.startswith(
        MULTI_CHANNEL_ID_PREFIX
    )
    player.mass.streams.audio.is_dsp_live = lambda dsp_config_id: dsp_config_id == client_id
    try:
        await harness.start()

        assert harness.buffer_limits_us == [_SWITCHING_BUFFER_LIMIT_US]
    finally:
        await harness.close()


async def test_a_session_that_ended_leaves_its_filter_processes_to_no_later_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client has no filter process after the session that followed its live DSP ended."""
    harness = _harness(monkeypatch, [LEADER_ID])
    cast("Any", harness.session.player).mass.streams.audio.is_dsp_live.return_value = True
    try:
        await harness.start()
        assert harness.session._has_dsp_stage(LEADER_ID)
    finally:
        await harness.close()

    assert not harness.session._has_dsp_stage(LEADER_ID)


async def test_a_session_that_cannot_tell_whether_it_switches_closes_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A line-in opened for a session is closed when the session fails while it is set up."""
    harness = _harness(monkeypatch, [LEADER_ID])
    session = harness.session
    source_stream = MagicMock(aclose=AsyncMock())
    open_stream = AsyncMock(return_value=source_stream)
    cast("Any", session.player).mass.streams.open_audio_source_stream = open_stream
    monkeypatch.setattr(session, "_get_start_mixes", MagicMock(return_value=(False, False)))
    monkeypatch.setattr(session, "_has_live_switch", MagicMock(side_effect=RuntimeError))

    with pytest.raises(RuntimeError):
        await session._run_playback(MagicMock(media_type=MediaType.AUDIO_SOURCE))

    source_stream.aclose.assert_awaited_once()
