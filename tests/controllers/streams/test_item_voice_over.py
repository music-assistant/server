"""Tests for the per-item voice over: a declared tail overlap mixed between two item streams."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import CrossfadeMode, MediaType
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.streamdetails import TailOverlap

from music_assistant.controllers.streams.audio import CrossfadeHandover, StreamsAudio
from music_assistant.controllers.streams.constants import MIN_VOICE_OVER_DURATION, VOICE_OVER_RAMP
from music_assistant.models.music_provider import ProviderStreamLimitError
from tests.controllers.streams.route_rig import (
    FfmpegArgsCaptured,
    single_item_handler_stopping_early,
)
from tests.controllers.streams.transition_rig import (
    CLIP_MARKER,
    CLIP_SECONDS,
    FRAME_SIZE,
    OVERLAP,
    SAMPLE_SIZE,
    TEST_PCM_FORMAT,
    TRACK_MARKER,
    TRACK_SECONDS,
    drain_flow_stream,
    install_item_streams,
    open_item_stream,
    overlap_planned_track,
    reported_crossfade_modes,
    track_without_overlap,
    voice_over_clip,
    voice_over_item_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

NO_STREAM_SLOT = ProviderStreamLimitError(
    cast("Any", SimpleNamespace(name="Provider", instance_id="p--1", max_concurrent_streams=1)),
    5.0,
)


async def test_clip_plays_over_the_start_of_the_track_through_two_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The clip's stream carries the voice over the track's intro, the track's request the rest.

    The clip streams exactly its own length. The track's request plays the ramp back to
    full level, then its body from where the mix stopped reading it.
    """
    clip = voice_over_clip()
    track = overlap_planned_track()
    audio, mass = voice_over_item_audio(monkeypatch, next_item=track, load_next=[track, QueueEmpty])
    opened = install_item_streams(monkeypatch, audio)

    clip_output = await drain_flow_stream(open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER))

    build = cast("Any", audio.smart_fades_mixer.build)
    build.assert_awaited_once()
    assert build.await_args.kwargs["mode"] == CrossfadeMode.VOICE_OVER
    assert len(build.await_args.kwargs["fade_out_data"]) == OVERLAP * SAMPLE_SIZE
    assert len(clip_output) == CLIP_SECONDS * SAMPLE_SIZE
    handover = audio._crossfade_handover["queue-1"]
    assert handover.queue_item_id == "item-2"
    assert handover.crossfade_mode == CrossfadeMode.VOICE_OVER
    assert handover.elapsed_time_offset == OVERLAP

    track_output = await drain_flow_stream(open_item_stream(audio, track, CrossfadeMode.DISABLED))

    # the overlap is heard once, in the clip's stream
    assert len(track_output) == (TRACK_SECONDS - OVERLAP) * SAMPLE_SIZE
    assert opened == [
        ("item-1", 0),
        ("item-2", 0),
        ("item-2", pytest.approx(OVERLAP + VOICE_OVER_RAMP)),
    ]
    assert track.streamdetails.seek_position == OVERLAP
    assert clip.streamdetails.duration == CLIP_SECONDS
    assert track.streamdetails.duration == TRACK_SECONDS
    assert "queue-1" not in audio._crossfade_handover
    assert reported_crossfade_modes(mass) == [
        ("item-1", CrossfadeMode.DISABLED),
        ("item-1", CrossfadeMode.VOICE_OVER),
        ("item-2", CrossfadeMode.VOICE_OVER),
    ]


@pytest.mark.parametrize(
    "overlap",
    [2.0, 6.0],
    ids=["shorter than a crossfade", "more than half the clip"],
)
async def test_a_declared_overlap_is_held_back_exactly(
    monkeypatch: pytest.MonkeyPatch, overlap: float
) -> None:
    """The declaration sizes the hold-back, not the crossfade minimum or the clip's length."""
    clip = voice_over_clip()
    clip.streamdetails.tail_overlap = TailOverlap(duration=overlap, next_queue_item_id="item-2")
    track = overlap_planned_track()
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER))

    build = cast("Any", audio.smart_fades_mixer.build)
    build.assert_awaited_once()
    assert len(build.await_args.kwargs["fade_out_data"]) == overlap * SAMPLE_SIZE
    assert len(output) == CLIP_SECONDS * SAMPLE_SIZE
    await audio._crossfade_handover.pop("queue-1").close()


async def test_clip_tail_plays_plainly_when_another_item_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared overlap never plays into an item it was not planned against."""
    clip = voice_over_clip()
    other = track_without_overlap("item-3", "Other")
    other.streamdetails.duration = TRACK_SECONDS
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=other, load_next=[other, QueueEmpty]
    )
    install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER))

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert output == bytes([CLIP_MARKER]) * CLIP_SECONDS * SAMPLE_SIZE
    assert "queue-1" not in audio._crossfade_handover


async def test_an_overlap_below_the_floor_is_a_plain_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """A declared overlap too short to be heard holds nothing back and mixes nothing."""
    clip = voice_over_clip()
    clip.streamdetails.tail_overlap = TailOverlap(
        duration=MIN_VOICE_OVER_DURATION - 0.2, next_queue_item_id="item-2"
    )
    track = overlap_planned_track()
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER))

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert output == bytes([CLIP_MARKER]) * CLIP_SECONDS * SAMPLE_SIZE
    assert "queue-1" not in audio._crossfade_handover


async def test_a_rate_switch_the_player_cannot_play_gapless_is_a_plain_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A track at another rate than the clip gets no voice over on such a player.

    The clip plays whole, and a request for the track made while the clip still streams
    is let go at the clip's end to play the track from its start.
    """
    clip = voice_over_clip()
    track = overlap_planned_track()
    audio, mass = voice_over_item_audio(monkeypatch, next_item=track, load_next=[track, QueueEmpty])
    audio.select_pcm_format = AsyncMock(  # type: ignore[method-assign]
        return_value=replace(TEST_PCM_FORMAT, sample_rate=48000)
    )
    mass.config.get_protocol_value.return_value = False
    opened = install_item_streams(monkeypatch, audio)

    clip_stream = open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER)
    first_chunk = await anext(clip_stream)
    assert audio.fade_into_pending("queue-1", "item-2")
    track_request = asyncio.create_task(
        drain_flow_stream(open_item_stream(audio, track, CrossfadeMode.DISABLED))
    )
    await asyncio.sleep(0)
    clip_output = first_chunk + await drain_flow_stream(clip_stream)
    track_output = await track_request

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert clip_output == bytes([CLIP_MARKER]) * CLIP_SECONDS * SAMPLE_SIZE
    assert track_output == bytes([TRACK_MARKER]) * TRACK_SECONDS * SAMPLE_SIZE
    assert opened == [("item-1", 0), ("item-2", 0)]
    assert "queue-1" not in audio._crossfade_handover
    assert "queue-1" not in audio._crossfade_pending


@pytest.mark.parametrize(
    ("flow_mode", "player_plays_gapless_across_rates", "expected"),
    [
        pytest.param(False, False, False, id="per item, player cannot"),
        pytest.param(True, False, True, id="flow stream, player cannot"),
        pytest.param(False, True, True, id="per item, player can"),
    ],
)
def test_a_declared_overlap_follows_the_sample_rate_rule_of_the_player(
    monkeypatch: pytest.MonkeyPatch,
    flow_mode: bool,
    player_plays_gapless_across_rates: bool,
    expected: bool,
) -> None:
    """A rate switch only matters between item streams; a flow stream plays one rate."""
    track = overlap_planned_track()
    audio, mass = voice_over_item_audio(monkeypatch, next_item=track, load_next=[track])
    mass.config.get_protocol_value.return_value = player_plays_gapless_across_rates

    allowed = audio.crossfade_allowed(
        cast("Any", voice_over_clip()),
        crossfade_mode=CrossfadeMode.VOICE_OVER,
        protocol_id="player-1",
        flow_mode=flow_mode,
        next_queue_item=cast("Any", track),
        sample_rate=44100,
        next_sample_rate=48000,
    )

    assert allowed is expected


@pytest.mark.parametrize(
    "load_next",
    [
        pytest.param([NO_STREAM_SLOT], id="no stream slot"),
        pytest.param(
            [SimpleNamespace(queue_item_id="item-2", streamdetails=None)], id="no details"
        ),
    ],
)
async def test_the_voice_plays_whole_when_the_next_item_fails_to_load(
    monkeypatch: pytest.MonkeyPatch, load_next: list[Any]
) -> None:
    """A next item that cannot be loaded costs the voice over, never the end of the voice."""
    clip = voice_over_clip()
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=overlap_planned_track(), load_next=load_next
    )
    install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER))

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert output == bytes([CLIP_MARKER]) * CLIP_SECONDS * SAMPLE_SIZE
    assert clip.streamdetails.duration == CLIP_SECONDS


async def test_a_track_without_a_fade_out_never_loads_the_next_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that only picks up the fade into its item leaves the next item to its own."""
    track = overlap_planned_track()
    following = track_without_overlap("item-3", "Following")
    audio, mass = voice_over_item_audio(monkeypatch, next_item=following, load_next=[following])
    install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(open_item_stream(audio, track, CrossfadeMode.DISABLED))

    mass.player_queues.load_next_queue_item.assert_not_awaited()
    assert output == bytes([TRACK_MARKER]) * TRACK_SECONDS * SAMPLE_SIZE
    assert "queue-1" not in audio._crossfade_pending


async def test_a_fade_mixed_in_another_session_is_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A skip during the clip starts a new session, where the track plays from its start."""
    clip = voice_over_clip()
    track = overlap_planned_track()
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    install_item_streams(monkeypatch, audio)
    await drain_flow_stream(
        open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER, session_id="session-1")
    )
    stale = audio._crossfade_handover["queue-1"]

    output = await drain_flow_stream(
        open_item_stream(audio, track, CrossfadeMode.DISABLED, session_id="session-2")
    )

    assert output == bytes([TRACK_MARKER]) * TRACK_SECONDS * SAMPLE_SIZE
    assert track.streamdetails.seek_position == 0
    assert "queue-1" not in audio._crossfade_handover
    # released, not left to the garbage collector
    assert stale.stream is None
    assert stale.source is None


async def test_a_fade_landing_from_another_session_while_waiting_is_discarded() -> None:
    """A request that waits for its fade does not take one a previous session mixed."""
    audio = StreamsAudio(MagicMock())
    queue = cast("Any", SimpleNamespace(queue_id="queue-1", display_name="Queue"))
    item = cast("Any", SimpleNamespace(queue_item_id="item-2", name="Track", streamdetails=None))
    handoff = asyncio.Event()
    audio._crossfade_pending["queue-1"] = ("item-2", handoff)

    async def _mix() -> AsyncGenerator[bytes]:
        yield b"\x00" * FRAME_SIZE

    stale = CrossfadeHandover(
        stream=_mix(),
        fade_in_media_duration=0.0,
        pcm_format=TEST_PCM_FORMAT,
        queue_item_id="item-2",
        session_id="session-1",
    )

    async def _land_it() -> None:
        await asyncio.sleep(0)
        audio._crossfade_handover["queue-1"] = stale
        handoff.set()

    task = asyncio.create_task(_land_it())
    assert await audio._await_pending_crossfade(queue, item, "session-2") is None
    await task

    assert "queue-1" not in audio._crossfade_handover
    assert stale.stream is None


def test_a_fade_into_an_item_is_pending_once_mixed_or_being_mixed() -> None:
    """Only a fade into this very item, published or being mixed, counts as pending."""
    audio = StreamsAudio(MagicMock())
    assert not audio.fade_into_pending("queue-1", "item-2")

    audio._crossfade_pending["queue-1"] = ("item-2", asyncio.Event())
    assert audio.fade_into_pending("queue-1", "item-2")
    assert not audio.fade_into_pending("queue-1", "item-3")
    assert not audio.fade_into_pending("queue-2", "item-2")

    del audio._crossfade_pending["queue-1"]
    audio._crossfade_handover["queue-1"] = CrossfadeHandover(
        stream=None, fade_in_media_duration=0.0, pcm_format=TEST_PCM_FORMAT, queue_item_id="item-2"
    )
    assert audio.fade_into_pending("queue-1", "item-2")
    assert not audio.fade_into_pending("queue-1", "item-3")


# -- StreamsController.serve_queue_item_stream routing --


def _declare_clip(controller: Any) -> None:
    """Turn the handler's queue item into a clip that declares a tail overlap."""
    queue_item = controller.mass.player_queues.get_item.return_value
    queue_item.media_type = MediaType.SOUND_EFFECT
    queue_item.streamdetails.tail_overlap = TailOverlap(
        duration=OVERLAP, next_queue_item_id="item-2"
    )


async def test_a_declared_clip_is_mixed_on_a_gapless_player_with_crossfade_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The overlap is the clip's own transition, not the queue's crossfade."""
    controller, request, seen = single_item_handler_stopping_early(
        is_realtime=False, capture_ffmpeg=monkeypatch
    )
    _declare_clip(controller)
    controller.get_crossfade_mode.return_value = CrossfadeMode.DISABLED

    with pytest.raises(FfmpegArgsCaptured):
        await controller.serve_queue_item_stream(request)

    assert seen["crossfade_enabled"] is True
    smartfade = controller.audio.get_queue_item_stream_with_smartfade
    assert smartfade.call_args.kwargs["crossfade_mode"] == CrossfadeMode.VOICE_OVER
    controller.audio.get_queue_item_stream.assert_not_called()


async def test_a_declared_clip_plays_plainly_on_a_player_without_gapless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that leaves a gap between two items gets the clip whole."""
    controller, request, seen = single_item_handler_stopping_early(
        is_realtime=False, capture_ffmpeg=monkeypatch
    )
    _declare_clip(controller)
    controller.mass.players.get_output_protocol.return_value.supported_features = set()

    with pytest.raises(FfmpegArgsCaptured):
        await controller.serve_queue_item_stream(request)

    assert seen["crossfade_enabled"] is False
    controller.audio.get_queue_item_stream_with_smartfade.assert_not_called()
    controller.audio.get_queue_item_stream.assert_called_once()


@pytest.mark.parametrize("fade_in_pending", [True, False], ids=["fade pending", "nothing pending"])
async def test_a_track_with_crossfade_off_takes_the_fade_into_it(
    monkeypatch: pytest.MonkeyPatch, fade_in_pending: bool
) -> None:
    """A track whose queue does not crossfade still plays the voice over the item before mixed."""
    controller, request, seen = single_item_handler_stopping_early(
        is_realtime=False, capture_ffmpeg=monkeypatch
    )
    controller.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    controller.audio.fade_into_pending.return_value = fade_in_pending

    with pytest.raises(FfmpegArgsCaptured):
        await controller.serve_queue_item_stream(request)

    controller.audio.fade_into_pending.assert_called_once_with("queue-1", "item-1")
    assert seen["crossfade_enabled"] is fade_in_pending
    smartfade = controller.audio.get_queue_item_stream_with_smartfade
    if fade_in_pending:
        assert smartfade.call_args.kwargs["crossfade_mode"] == CrossfadeMode.DISABLED
        controller.audio.get_queue_item_stream.assert_not_called()
    else:
        smartfade.assert_not_called()
        controller.audio.get_queue_item_stream.assert_called_once()


async def test_an_early_request_for_the_track_waits_for_the_clips_mix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A player that fetches the track's url while the clip still streams gets the mix.

    The clip claims the boundary for the item its overlap names before its body goes
    out, so the track's request waits for the mix instead of playing the intro itself.
    """
    clip = voice_over_clip()
    track = overlap_planned_track()
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    opened = install_item_streams(monkeypatch, audio)

    clip_stream = open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER)
    first_chunk = await anext(clip_stream)
    assert audio.fade_into_pending("queue-1", "item-2")

    # the track's request arrives while the clip's body is still streaming
    track_request = asyncio.create_task(
        drain_flow_stream(open_item_stream(audio, track, CrossfadeMode.DISABLED))
    )
    await asyncio.sleep(0)
    clip_output = first_chunk + await drain_flow_stream(clip_stream)
    track_output = await track_request

    assert len(clip_output) == CLIP_SECONDS * SAMPLE_SIZE
    assert len(track_output) == (TRACK_SECONDS - OVERLAP) * SAMPLE_SIZE
    assert opened[-1][0] == "item-2"
    assert opened[-1][1] == pytest.approx(OVERLAP + VOICE_OVER_RAMP)
    assert track.streamdetails.seek_position == OVERLAP
    assert "queue-1" not in audio._crossfade_pending


async def test_a_clip_torn_down_before_its_boundary_releases_the_early_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clip whose stream ends early leaves nothing for the track's request to wait on."""
    clip = voice_over_clip()
    track = overlap_planned_track()
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    install_item_streams(monkeypatch, audio)

    clip_stream = open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER)
    await anext(clip_stream)
    assert audio.fade_into_pending("queue-1", "item-2")

    await clip_stream.aclose()

    assert not audio.fade_into_pending("queue-1", "item-2")
    assert "queue-1" not in audio._crossfade_pending


async def test_a_failed_next_item_load_releases_the_early_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load that blows up after the clip's body leaves nothing for the track's request to wait on."""
    clip = voice_over_clip()
    track = overlap_planned_track()
    audio, _mass = voice_over_item_audio(
        monkeypatch, next_item=track, load_next=[RuntimeError("boom")]
    )
    install_item_streams(monkeypatch, audio)

    clip_stream = open_item_stream(audio, clip, CrossfadeMode.VOICE_OVER)
    await anext(clip_stream)
    assert audio.fade_into_pending("queue-1", "item-2")

    with pytest.raises(RuntimeError):
        await drain_flow_stream(clip_stream)

    assert not audio.fade_into_pending("queue-1", "item-2")
    assert "queue-1" not in audio._crossfade_pending
