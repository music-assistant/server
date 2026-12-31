"""
Tests for the fade to silence of a Sendspin player that pauses.

The session runs against a real PushStream, whose PCM cache holds every committed chunk
per channel. The source is a ramp whose sample value tells its frame, so the audio at
each timestamp can be checked sample by sample.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from aiosendspin.server.roles import MetadataGroupRole
from aiosendspin.server.roles.metadata.state import Metadata
from music_assistant_models.enums import MediaType

from music_assistant.providers.sendspin.bridge_role import BridgePlayerRole
from music_assistant.providers.sendspin.constants import CONF_SMOOTH_TRANSITIONS
from music_assistant.providers.sendspin.pause_fade import PAUSE_FADE_S, PauseFade
from music_assistant.providers.sendspin.player import SendspinPlayer
from tests.providers.sendspin.test_announcement_mix import _left, _MixHarness, _music
from tests.providers.sendspin.test_dsp_channel_alignment import LEADER_ID, PCM_FORMAT, SAMPLE_RATE
from tests.providers.sendspin.test_explicit_stop_bridge_notify import _player_mock

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiosendspin.server import SendspinGroup

    from music_assistant.providers.sendspin.playback import SendspinPlaybackSession

FADE_FRAMES = int(SAMPLE_RATE * PAUSE_FADE_S)
FADE_US = int(PAUSE_FADE_S * 1_000_000)


def _expected_fade(music: np.ndarray, start: int) -> np.ndarray:
    """Return the music with the fade from frame `start` on, computed frame by frame."""
    gain = np.ones(len(music))
    progress = np.arange(FADE_FRAMES) / FADE_FRAMES
    gain[start : start + FADE_FRAMES] = 0.5 + 0.5 * np.cos(np.pi * progress)
    gain[start + FADE_FRAMES :] = 0.0
    return np.asarray(music * gain)


async def _start_fade(harness: _MixHarness, commits: int) -> asyncio.Task[None]:
    """Start a fade on the session of a harness and let it commit; return the fade's task."""
    fading = asyncio.create_task(harness.session.fade_out())
    await asyncio.sleep(0)
    assert isinstance(harness.session._announcement, PauseFade)
    await harness.commit(commits)
    return fading


def _cut_frame(harness: _MixHarness, cleared: AsyncMock, first_us: int) -> int:
    """Return the frame of the session audio the fade starts at, where the players were cut."""
    assert cleared.await_args is not None
    cut_us: int = cleared.await_args.args[0]
    fade = harness.session._announcement
    assert isinstance(fade, PauseFade)
    assert fade.start_offset_us == cut_us - first_us
    return (cut_us - first_us) * SAMPLE_RATE // 1_000_000


async def test_fade_goes_down_to_silence_and_stays_there() -> None:
    """The audio before the fade is untouched, goes down over a second, then is silent."""
    fade = PauseFade(PCM_FORMAT)
    fade.start(1_000_000)
    music = _music(0, 4 * SAMPLE_RATE)
    pcm = np.repeat(music, 2).tobytes()

    mixed = _left(fade.mix(pcm, 0, PCM_FORMAT))

    np.testing.assert_allclose(mixed, _expected_fade(music, SAMPLE_RATE), atol=1e-7)
    np.testing.assert_array_equal(mixed[: SAMPLE_RATE + 1], music[: SAMPLE_RATE + 1])
    assert not mixed[SAMPLE_RATE + FADE_FRAMES :].any()
    # chunks of any size get the fade of the audio as a whole
    pieces = [
        fade.mix(pcm[frame * 8 : (frame + 4800) * 8], frame * 1_000_000 // SAMPLE_RATE, PCM_FORMAT)
        for frame in range(0, 4 * SAMPLE_RATE, 4800)
    ]
    assert b"".join(pieces) == fade.mix(pcm, 0, PCM_FORMAT)


async def test_fade_ends_when_the_audio_that_holds_its_end_plays() -> None:
    """The wait for the fade ends at the server-clock time its last audio plays at."""
    fade = PauseFade(PCM_FORMAT)
    fade.start(200_000)
    now_us = 5_000_000
    ended = asyncio.create_task(fade.wait_ended(lambda: now_us))

    fade.on_committed(0, 5_000_000, 1_000_000)
    await asyncio.sleep(0.05)
    assert not ended.done()
    # the end is in this audio, which was sent 30 ms later than back to back
    end_us = 6_030_000 + 200_000 + FADE_US - 1_000_000
    now_us = end_us - 50_000
    fade.on_committed(1_000_000, 6_030_000, 1_000_000)
    await asyncio.sleep(0)
    assert not ended.done()

    now_us = end_us
    await asyncio.wait_for(ended, 1)


async def test_cancelled_fade_ends_every_wait() -> None:
    """Waits on a fade return once the audio it plays over stopped."""
    fade = PauseFade(PCM_FORMAT)
    ended = asyncio.create_task(fade.wait_ended(lambda: 0))
    await asyncio.sleep(0)

    fade.cancel()

    await asyncio.wait_for(ended, 1)
    await asyncio.wait_for(fade.wait_placed(), 1)
    assert fade.cancelled


async def test_pause_fades_the_audio_sent_ahead_from_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio sent ahead is replaced from the cut on: faded, then silent."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)

        fading = await _start_fade(harness, commits=60)

        cleared.assert_awaited_once()
        start = _cut_frame(harness, cleared, first_us)
        assert cleared.await_args is not None
        assert harness.clock.now_us() + 300_000 <= cleared.await_args.args[0]
        _, mixed = harness.timeline()
        assert len(mixed) > start + FADE_FRAMES + SAMPLE_RATE
        np.testing.assert_array_equal(mixed[:start], before[:start])
        np.testing.assert_allclose(mixed, _expected_fade(_music(0, len(mixed)), start), atol=1e-7)
        assert not mixed[start + FADE_FRAMES :].any()
        assert not fading.done()
    finally:
        await harness.close()
    # a playback that ends meanwhile ends the wait for the fade
    await asyncio.wait_for(fading, 1)
    assert harness.session._announcement is None


async def test_member_dsp_gets_the_same_fade_as_the_main_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio a player's DSP processes fades out at the same samples."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID})
    try:
        await harness.start()
        await harness.commit(50)
        assert harness.dsp_channel is not None
        first_us, _ = harness.timeline()
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)

        await _start_fade(harness, commits=80)

        start = _cut_frame(harness, cleared, first_us)
        main_first_us, main = harness.timeline()
        dsp_first_us, dsp = harness.timeline(harness.dsp_channel)
        assert dsp_first_us == main_first_us
        assert len(dsp) > start + FADE_FRAMES
        np.testing.assert_array_equal(dsp, main[: len(dsp)])
        np.testing.assert_allclose(dsp, _expected_fade(_music(0, len(dsp)), start), atol=1e-7)
    finally:
        await harness.close()


async def test_shown_progress_stays_where_the_pause_was_pressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The progress the players show stands still at the pause, through the fade and the stop."""
    harness = _MixHarness(monkeypatch)
    metadata_role = _counting_metadata_role(harness)
    try:
        await harness.start()
        await harness.commit(50)
        harness.clock.advance_us(500_000)
        pause_ms = metadata_role.track_progress

        await _start_fade(harness, commits=60)
        harness.clock.advance_us(3_000_000)
        assert metadata_role.track_progress == pause_ms
        # as the stop of the group after the fade does
        metadata_role.freeze_progress()
        harness.clock.advance_us(1_000_000)

        assert metadata_role.track_progress == pause_ms == 60_500
    finally:
        await harness.close()


async def test_audio_that_fades_out_publishes_no_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The player shows the pause, not where the audio that fades out plays."""
    harness = _MixHarness(monkeypatch)
    player = cast("MagicMock", harness.session.player)
    try:
        await harness.start()
        await harness.commit(50)
        # far enough for a new position, short of the audio that was sent
        harness.clock.advance_us(1_200_000)
        player.update_state.reset_mock()

        await _start_fade(harness, commits=30)

        player.update_state.assert_not_called()
    finally:
        await harness.close()


def _counting_metadata_role(harness: _MixHarness) -> MetadataGroupRole:
    """Give the player of a harness a metadata role that shows a track counting from 1:00."""
    group = SimpleNamespace(
        _server=SimpleNamespace(clock=harness.clock), _signal_event=lambda _event: None
    )
    metadata_role = MetadataGroupRole(cast("SendspinGroup", group))
    metadata_role.set_metadata(
        Metadata(track_progress=60_000, track_duration=240_000, playback_speed=1000)
    )
    cast("MagicMock", harness.session.player)._metadata_role = metadata_role
    return metadata_role


def _bridge_client(*, timed_clears: bool, replace_lead_ms: int = 0) -> SimpleNamespace:
    """Return a client whose player is a bridge, which may take timed clears."""
    role = BridgePlayerRole(client=MagicMock())
    role.setup_audio_requirements()
    if timed_clears:
        role.take_timed_clears(MagicMock(), lambda: replace_lead_ms)
    return SimpleNamespace(active_roles=[role], connection=None)


def _bridge_without_timed_clears(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session.player).api.group.clients = [_bridge_client(timed_clears=False)]


def _client_on_an_old_wire(session: SendspinPlaybackSession) -> None:
    client = _bridge_client(timed_clears=True)
    client.connection = SimpleNamespace(uses_pre_spec_177_wire=True)
    cast("MagicMock", session.player).api.group.clients = [client]


def _player_that_takes_its_audio_long_ahead(session: SendspinPlaybackSession) -> None:
    client = _bridge_client(timed_clears=True, replace_lead_ms=2500)
    cast("MagicMock", session.player).api.group.clients = [client]


def _source_that_pauses_itself(session: SendspinPlaybackSession) -> None:
    session._item_starts[0][1].media_type = MediaType.AUDIO_SOURCE


def _smooth_transitions_off(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session.player).config.get_value = {CONF_SMOOTH_TRANSITIONS: False}.get


@pytest.mark.parametrize(
    "setup",
    [
        _bridge_without_timed_clears,
        _client_on_an_old_wire,
        _player_that_takes_its_audio_long_ahead,
        _source_that_pauses_itself,
        _smooth_transitions_off,
    ],
)
async def test_pause_that_does_not_fade_leaves_the_audio_as_it_is(
    monkeypatch: pytest.MonkeyPatch, setup: Callable[[SendspinPlaybackSession], None]
) -> None:
    """Without a fade the pause cuts the audio as the stop after it does."""
    harness = _MixHarness(monkeypatch)
    metadata_role = _counting_metadata_role(harness)
    try:
        await harness.start()
        await harness.commit(50)
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)
        setup(harness.session)

        await asyncio.wait_for(harness.session.fade_out(), 1)
        await harness.commit(20)

        assert harness.session._announcement is None
        cleared.assert_not_awaited()
        _, audio = harness.timeline()
        np.testing.assert_array_equal(audio, _music(0, len(audio)))
        assert metadata_role.metadata is not None
        assert metadata_role.metadata.playback_speed == 1000
    finally:
        await harness.close()


async def test_hold_ends_the_stream_once_the_audio_faded_out() -> None:
    """A pause fades the audio out before it ends the group stream; a stop does not."""
    mock = _player_mock()
    mock._play_generation = 0
    order: list[str] = []
    mock.playback_session.fade_out.side_effect = lambda: order.append("fade_out")
    mock.api.group.stop.side_effect = lambda **_kwargs: order.append("group_stop")
    mock.playback_session.cancel.side_effect = lambda _reason: order.append("cancel")

    await SendspinPlayer.hold(mock)
    await SendspinPlayer.stop(mock)

    assert order == ["fade_out", "group_stop", "cancel", "group_stop", "cancel"]


async def test_player_that_moves_to_another_group_during_the_fade_leaves_it_playing() -> None:
    """A player that joins another group during the fade does not stop that group after it."""
    mock = _player_mock()
    mock._play_generation = 0
    mock._pending_cast_app_ready = None
    new_group = MagicMock(stop=AsyncMock())

    async def move_during_the_fade() -> None:
        # as the player handles the change of its group
        mock.api.group = new_group
        SendspinPlayer._abort_pending_cast_start(mock)

    mock.playback_session.fade_out.side_effect = move_during_the_fade

    await SendspinPlayer.hold(mock)

    mock.playback_session.fade_out.assert_awaited_once()
    new_group.stop.assert_not_awaited()
    mock.playback_session.cancel.assert_not_awaited()
    mock._notify_bridges_explicit_stop.assert_not_called()
