"""
Tests for the fade out of a Sendspin player that skips to another item.

The session runs against a real PushStream, as in test_pause_fade.py: the source is a ramp
whose sample value tells its frame, so the audio at each timestamp can be checked sample by
sample.
"""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, call

import numpy as np
import pytest
from aiosendspin.server.push_stream import PushStream
from aiosendspin.server.roles import MetadataGroupRole
from aiosendspin.server.roles.metadata.state import Metadata
from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia
from music_assistant_models.player_queue import PlayLogEntry

from music_assistant.providers.sendspin.pause_fade import SKIP_FADE_S, PauseFade
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from tests.providers.sendspin.test_announcement_mix import _left, _MixHarness, _music, _overlay
from tests.providers.sendspin.test_dsp_channel_alignment import SAMPLE_RATE
from tests.providers.sendspin.test_pause_fade import (
    _bridge_client,
    _smooth_transitions_off,
    _source_that_pauses_itself,
)
from tests.providers.sendspin.test_play_media_progress import _media, _play_media, _player

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiosendspin.server import SendspinGroup

    from music_assistant.providers.sendspin.player import SendspinPlayer

FADE_FRAMES = int(SAMPLE_RATE * SKIP_FADE_S)
FADE_US = int(SKIP_FADE_S * 1_000_000)
# a player drops its audio from the start of the encoded frame that holds a cut
ENCODED_FRAME_US = 25_000


def _expected_fade(music: np.ndarray, start: int) -> np.ndarray:
    """Return the music with the fade of a skip from frame `start` on."""
    gain = np.ones(len(music))
    progress = np.arange(FADE_FRAMES) / FADE_FRAMES
    gain[start : start + FADE_FRAMES] = 0.5 + 0.5 * np.cos(np.pi * progress)
    gain[start + FADE_FRAMES :] = 0.0
    return np.asarray(music * gain)


async def _skip(harness: _MixHarness) -> None:
    """Skip to another item, committing until the session is done with its playback."""
    skipping = asyncio.create_task(
        harness.session.cancel("new media requested", keep_stream=True, fade_out=True)
    )
    await _commit_until_done(harness, skipping)
    await skipping


async def _commit_until_done(harness: _MixHarness, task: asyncio.Task[None]) -> None:
    """Let the session of a harness commit until a task is done."""
    for _ in range(1000):
        if task.done():
            return
        harness.commit_permits.release()
        await harness.settle()
    raise AssertionError("the session did not get there")


def _record_stops(
    harness: _MixHarness, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[bool, int, np.ndarray]]:
    """Record each stop of the push stream, with the audio it sent by then."""
    stops: list[tuple[bool, int, np.ndarray]] = []
    stop = harness.push_stream.stop

    def _stop(*, keep_stream: bool = False) -> None:
        stops.append((keep_stream, *harness.timeline()))
        stop(keep_stream=keep_stream)

    monkeypatch.setattr(harness.push_stream, "stop", _stop)
    return stops


def _cut_at_once(harness: _MixHarness) -> bool:
    """Return whether the session had the players drop the audio it sent at once."""
    stop_push_stream = cast("MagicMock", harness.session._stop_push_stream)
    return call(keep_stream=True) in stop_push_stream.call_args_list


def _next_push_stream(harness: _MixHarness, monkeypatch: pytest.MonkeyPatch) -> PushStream:
    """Give the next playback of the session of a harness a push stream of its own."""
    push_stream = PushStream(
        loop=asyncio.get_running_loop(),
        clock=harness.clock,
        group=SimpleNamespace(clients=[]),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(push_stream, "sleep_to_limit_buffer", AsyncMock())
    monkeypatch.setattr(push_stream, "commit_audio", AsyncMock(wraps=push_stream.commit_audio))
    monkeypatch.setattr(push_stream, "clear", MagicMock(wraps=push_stream.clear))
    monkeypatch.setattr(push_stream, "clear_from", AsyncMock(wraps=push_stream.clear_from))
    monkeypatch.setattr(push_stream, "stop", MagicMock(wraps=push_stream.stop))
    monkeypatch.setattr(harness.session, "_create_push_stream", MagicMock(return_value=push_stream))
    return push_stream


def _flow_queue(player: SendspinPlayer, entry: PlayLogEntry | None) -> SimpleNamespace:
    """
    Let the queue of the player play as one flow stream, and return its record.

    :param entry: The entry of the log of the stream the queue last found its position in.
    """
    queue_data = SimpleNamespace(flow_log_entry_playing=entry)
    cast("MagicMock", player.mass.player_queues.queue_data_or_none).return_value = queue_data
    return queue_data


async def test_skip_fades_out_and_cuts_the_stream_in_the_silence_after_the_fade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio sent ahead fades out from the cut; the players keep it up to the silence."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)
        hard_clear = MagicMock(wraps=harness.push_stream.clear)
        monkeypatch.setattr(harness.push_stream, "clear", hard_clear)
        stops = _record_stops(harness, monkeypatch)
        task = harness.session.playback_task
        assert task is not None

        await _skip(harness)

        assert task.done()
        assert harness.session.playback_task is None
        placed_us, cut_us = (args.args[0] for args in cleared.await_args_list)
        assert placed_us + FADE_US + ENCODED_FRAME_US < cut_us
        assert harness.session._play_not_before_us == cut_us
        hard_clear.assert_not_called()
        assert not _cut_at_once(harness)
        ((keep_stream, sent_first_us, sent),) = stops
        assert keep_stream
        assert sent_first_us == first_us
        start = (placed_us - first_us) * SAMPLE_RATE // 1_000_000
        assert len(sent) == (cut_us - first_us) * SAMPLE_RATE // 1_000_000
        np.testing.assert_array_equal(sent[:start], before[:start])
        np.testing.assert_allclose(sent, _expected_fade(_music(0, len(sent)), start), atol=1e-7)
        assert not sent[start + FADE_FRAMES :].any()
    finally:
        await harness.close()


@pytest.mark.parametrize("late", [False, True])
async def test_next_playback_starts_where_the_faded_audio_was_cut(
    monkeypatch: pytest.MonkeyPatch, *, late: bool
) -> None:
    """
    The first audio of the next item plays from the cut on, so the players play the fade out.

    :param late: The next item sends its first audio only after the cut played.
    """
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        await _skip(harness)
        cut_us = harness.session._play_not_before_us
        assert cut_us is not None
        next_stream = _next_push_stream(harness, monkeypatch)
        if late:
            harness.clock.advance_us(cut_us - harness.clock.now_us())

        await harness.session.start(MagicMock())
        await harness._until(lambda: cast("AsyncMock", next_stream.commit_audio).await_count > 0)

        first_commit = cast("AsyncMock", next_stream.commit_audio).await_args_list[0]
        assert first_commit.kwargs == ({} if late else {"play_start_us": cut_us})
        assert harness.session._play_not_before_us is None
    finally:
        await harness.close()


async def test_skip_before_the_next_item_sent_audio_leaves_the_fade_to_the_players(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second skip clears nothing of the fade, and its item starts after the fade too."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        await _skip(harness)
        cut_us = harness.session._play_not_before_us
        next_stream = _next_push_stream(harness, monkeypatch)
        harness.allow_source(0)
        await harness.session.start(MagicMock())
        await harness.settle()

        await asyncio.wait_for(
            harness.session.cancel("new media requested", keep_stream=True, fade_out=True), 1
        )

        cast("MagicMock", next_stream.clear).assert_not_called()
        cast("AsyncMock", next_stream.clear_from).assert_not_awaited()
        cast("MagicMock", next_stream.stop).assert_called_once_with(keep_stream=True)
        assert not _cut_at_once(harness)
        assert harness.session._play_not_before_us == cut_us
        assert harness.session.playback_task is None
    finally:
        await harness.close()


async def test_seek_before_the_next_item_sent_audio_drops_the_fade_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cut drops the fade the players still play, so the item after it starts at once."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        await _skip(harness)
        next_stream = _next_push_stream(harness, monkeypatch)
        harness.allow_source(0)
        await harness.session.start(MagicMock())
        await harness.settle()
        monkeypatch.setattr(
            harness.session,
            "_stop_push_stream",
            partial(SendspinPlaybackSession._stop_push_stream, harness.session),
        )

        await asyncio.wait_for(harness.session.cancel("new media requested", keep_stream=True), 1)

        cast("MagicMock", next_stream.clear).assert_called_once()
        assert harness.session._play_not_before_us is None
    finally:
        await harness.close()


async def test_skip_whose_stream_takes_no_cut_after_the_fade_cuts_the_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the players cannot keep the fade, the skip drops the audio sent ahead at once."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        clear_from = harness.push_stream.clear_from
        cuts: list[int] = []

        async def _refuse_the_cut_after_the_fade(timestamp_us: int) -> bool:
            cuts.append(timestamp_us)
            return len(cuts) == 1 and await clear_from(timestamp_us)

        monkeypatch.setattr(harness.push_stream, "clear_from", _refuse_the_cut_after_the_fade)
        stops = _record_stops(harness, monkeypatch)

        await _skip(harness)

        assert len(cuts) == 2
        assert _cut_at_once(harness)
        assert stops == []
        assert harness.session._play_not_before_us is None
    finally:
        await harness.close()


async def test_skip_called_off_while_its_fade_is_sent_still_cuts_after_the_fade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quick second skip breaks off the first one, whose fade still plays to its end."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)
        stops = _record_stops(harness, monkeypatch)
        task = harness.session.playback_task
        assert task is not None
        skipping = asyncio.create_task(
            harness.session.cancel("new media requested", keep_stream=True, fade_out=True)
        )
        await harness.settle()
        assert isinstance(harness.session._announcement, PauseFade)

        skipping.cancel()
        await _commit_until_done(harness, task)

        assert skipping.cancelled()
        placed_us, cut_us = (args.args[0] for args in cleared.await_args_list)
        assert placed_us + FADE_US + ENCODED_FRAME_US < cut_us
        assert harness.session._play_not_before_us == cut_us
        assert [keep_stream for keep_stream, _, _ in stops] == [True]
        assert not _cut_at_once(harness)
    finally:
        await harness.close()


async def test_skip_whose_audio_ends_while_its_fade_is_sent_leaves_no_fade_to_the_next_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The next item plays in full when the audio of the skipped item ends while its fade is sent.

    A queue ends its flow stream once it moves to another item, so that playback can end by
    itself just before the skip cuts it.
    """
    harness = _MixHarness(monkeypatch)
    try:
        # 30 chunks wait for commit: with the audio the fade sends again, the queue is full
        await harness.start(source_limit=80)
        await harness.commit(50)
        task = harness.session.playback_task
        assert task is not None
        skipping = asyncio.create_task(
            harness.session.cancel("new media requested", keep_stream=True, fade_out=True)
        )
        await harness.settle()
        fade = harness.session._announcement
        assert isinstance(fade, PauseFade)
        harness.commit_permits.release()
        await harness.settle()
        assert not fade.pending

        harness.end_source()
        await harness.settle()
        await _commit_until_done(harness, skipping)
        await skipping
        next_stream = _next_push_stream(harness, monkeypatch)
        harness.source_ended = False
        harness.allow_source(40)
        await harness.session.start(MagicMock())
        await harness._until(lambda: len(next_stream.get_cached_pcm_chunks()) >= 30)

        assert task.done()
        assert fade.cancelled
        assert harness.session._announcement is None
        heard = np.concatenate(
            [_left(chunk.pcm_data) for chunk in next_stream.get_cached_pcm_chunks()]
        )
        np.testing.assert_array_equal(heard, _music(0, len(heard)))
    finally:
        await harness.close()


async def test_skip_that_another_play_takes_over_leaves_that_playback_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A play that cuts the audio while a skip waits for its fade ends that skip's part in it."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        skipping = asyncio.create_task(
            harness.session.cancel("new media requested", keep_stream=True, fade_out=True)
        )
        await harness.settle()
        assert isinstance(harness.session._announcement, PauseFade)

        await asyncio.wait_for(harness.session.cancel("new media requested", keep_stream=True), 1)
        _next_push_stream(harness, monkeypatch)
        await harness.session.start(MagicMock())
        await asyncio.wait_for(skipping, 1)

        stop_push_stream = cast("MagicMock", harness.session._stop_push_stream)
        assert stop_push_stream.call_args_list.count(call(keep_stream=True)) == 1
        assert not harness.session._cancel_requested
        task = harness.session.playback_task
        assert task is not None
        assert not task.done()
    finally:
        await harness.close()


async def test_skip_leaves_a_scheduled_track_change_of_the_players(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The progress runs on through the fade, and the next item's metadata takes over."""
    harness = _MixHarness(monkeypatch)
    group = SimpleNamespace(
        _server=SimpleNamespace(clock=harness.clock, loop=asyncio.get_running_loop()),
        _signal_event=lambda _event: None,
    )
    metadata_role = MetadataGroupRole(cast("SendspinGroup", group))
    metadata_role.set_metadata(
        Metadata(title="Old", track_progress=60_000, track_duration=240_000, playback_speed=1000)
    )
    cast("MagicMock", harness.session.player)._metadata_role = metadata_role
    try:
        await harness.start()
        await harness.commit(50)
        metadata_role.set_metadata(
            Metadata(title="Next", track_progress=0, track_duration=180_000, playback_speed=1000),
            timestamp_us=harness.clock.now_us() + 2_000_000,
        )

        await _skip(harness)
        harness.clock.advance_us(1_000_000)
        assert metadata_role.track_progress == 61_000
        harness.clock.advance_us(1_000_000)

        assert metadata_role.metadata is not None
        assert metadata_role.metadata.title == "Next"
    finally:
        await harness.close()


def _player_client(
    *, lead_us: int = 0, timed_clears: bool = True, old_wire: bool = False
) -> SimpleNamespace:
    """Return a client whose player is not a bridge."""
    role = SimpleNamespace(
        get_audio_requirements=object,
        supports_timestamped_clear=lambda: timed_clears,
        get_min_buffer_us=lambda: 0,
        get_required_lead_time_us=lambda: lead_us,
        get_output_delay_us=lambda: 0,
    )
    connection = SimpleNamespace(uses_pre_spec_177_wire=True) if old_wire else None
    return SimpleNamespace(active_roles=[role], connection=connection)


def _bridged_player(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session.player).api.group.clients = [_bridge_client(timed_clears=True)]


def _player_without_timed_clears(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session.player).api.group.clients = [_player_client(timed_clears=False)]


def _player_on_an_old_wire(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session.player).api.group.clients = [_player_client(old_wire=True)]


def _player_that_takes_its_audio_a_while_ahead(session: SendspinPlaybackSession) -> None:
    # within the 2 seconds of a pause, beyond the second of a skip
    client = _player_client(lead_us=1_200_000)
    cast("MagicMock", session.player).api.group.clients = [client]


def _announcement_playing(session: SendspinPlaybackSession) -> None:
    assert session.mix_announcement(_overlay())


@pytest.mark.parametrize(
    "setup",
    [
        _smooth_transitions_off,
        _bridged_player,
        _player_without_timed_clears,
        _player_on_an_old_wire,
        _player_that_takes_its_audio_a_while_ahead,
        _source_that_pauses_itself,
        _announcement_playing,
    ],
)
async def test_skip_that_does_not_fade_cuts_the_audio(
    monkeypatch: pytest.MonkeyPatch, setup: Callable[[SendspinPlaybackSession], None]
) -> None:
    """Without a fade the skip drops the audio sent ahead at once."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)
        setup(harness.session)
        fades: list[PauseFade | None] = []
        start_fade = harness.session._start_fade

        def _record_fade(*args: Any, **kwargs: Any) -> PauseFade | None:
            fades.append(start_fade(*args, **kwargs))
            return fades[-1]

        monkeypatch.setattr(harness.session, "_start_fade", _record_fade)

        await asyncio.wait_for(
            harness.session.cancel("new media requested", keep_stream=True, fade_out=True), 1
        )

        assert not any(fades)
        cleared.assert_not_awaited()
        assert _cut_at_once(harness)
        assert harness.session._play_not_before_us is None
        assert harness.session.playback_task is None
    finally:
        await harness.close()


@pytest.mark.parametrize(
    ("before", "fades"),
    [
        (_media(1), True),
        # a seek, or a previous that starts the item over
        (_media(2), False),
        (
            PlayerMedia(
                uri="track-1",
                media_type=MediaType.TRACK,
                source_id="queue-2",
                queue_item_id="item-1",
            ),
            False,
        ),
        (PlayerMedia(uri="radio", media_type=MediaType.RADIO), False),
        (None, False),
    ],
)
async def test_only_a_skip_to_another_item_of_the_queue_fades(
    before: PlayerMedia | None, *, fades: bool
) -> None:
    """
    The player fades out for another item of the queue it plays, and cuts for anything else.

    :param before: What the player plays when the next item comes.
    :param fades: Whether it fades out.
    """
    player, _create_task, _send_metadata, session = _player(
        media_before=before, media_after=_media(2)
    )
    player._attr_current_media = before

    await _play_media(player, _media(2), synced_to=None)

    session.cancel.assert_awaited_once_with("new media requested", keep_stream=True, fade_out=fades)
    session.start.assert_awaited_once()


@pytest.mark.parametrize(
    ("item", "fades"),
    [
        # a seek, or a previous that starts the item over
        (2, False),
        # back to the item the stream started with
        (1, True),
        (3, True),
    ],
)
async def test_a_flow_stream_skips_from_the_item_it_plays_now(item: int, *, fades: bool) -> None:
    """
    On a flow stream, the player fades out for another item than the one the stream plays now.

    The stream started with the first item of the queue, and the queue found its position in the
    second item since.

    :param item: The item of the queue that is to play.
    :param fades: Whether the player fades out.
    """
    player, _create_task, _send_metadata, session = _player(
        media_before=_media(1), media_after=_media(item)
    )
    queue_data = _flow_queue(player, PlayLogEntry("item-0"))
    await _play_media(player, _media(1), synced_to=None)
    queue_data.flow_log_entry_playing = PlayLogEntry("item-2")
    session.cancel.reset_mock()

    await _play_media(player, _media(item), synced_to=None)

    session.cancel.assert_awaited_once_with("new media requested", keep_stream=True, fade_out=fades)


@pytest.mark.parametrize("entry_found", ["none yet", "no entry"])
@pytest.mark.parametrize(
    ("item", "fades"),
    [
        # a seek, or a previous that starts the item over
        (2, False),
        (1, True),
    ],
)
async def test_a_new_flow_stream_plays_the_item_it_started_with_until_the_queue_places_it(
    item: int, entry_found: str, *, fades: bool
) -> None:
    """
    Until the queue finds the position of a new flow stream in its log, it plays its first item.

    The stream started with the second item of the queue, while the queue still had the position
    of the stream before in the first item.

    :param item: The item of the queue that is to play.
    :param entry_found: What the queue found the position of the new stream in: no new entry
        yet, or no entry, as before the stream logged its first item.
    :param fades: Whether the player fades out.
    """
    player, _create_task, _send_metadata, session = _player(
        media_before=_media(2), media_after=_media(item)
    )
    queue_data = _flow_queue(player, PlayLogEntry("item-1"))
    await _play_media(player, _media(2), synced_to=None)
    if entry_found == "no entry":
        queue_data.flow_log_entry_playing = None
    session.cancel.reset_mock()

    await _play_media(player, _media(item), synced_to=None)

    session.cancel.assert_awaited_once_with("new media requested", keep_stream=True, fade_out=fades)
