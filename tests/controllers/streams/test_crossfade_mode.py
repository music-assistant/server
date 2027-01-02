"""Tests for the crossfade mode of a queue, and when smart crossfade uses the analysis."""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import CrossfadeMode
from music_assistant_models.errors import QueueEmpty

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_PLAYER_QUEUES,
    CONF_SMART_CROSSFADE_STYLE,
    CONF_VALUE_GLOBAL,
    SmartCrossfadeStyle,
)
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.controllers.streams.constants import CONF_BUFFER_SIZE, BufferSize
from music_assistant.controllers.streams.mixed_track import SMART_FADE_STRETCH
from tests.controllers.streams.route_rig import (
    PCM_16,
    TRACK_SECONDS,
    WAV_16,
    CrossfadeQueueRig,
    make_mixed_pair,
)
from tests.controllers.streams.stream_slot_rig import (
    PCM_FORMAT,
    SESSION_ID,
    SlotRig,
    UnlimitedProvider,
    drain,
    install_mixer,
    source,
)
from tests.controllers.streams.transition_rig import (
    TEST_PCM_FORMAT,
    drain_flow_stream,
    flow_queue_item,
    install_flow_item_streams,
    install_item_streams,
    open_item_stream,
    two_track_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.player_queue import PlayerQueue

    from music_assistant.controllers.streams import StreamsController

QUEUE_ID = "queue-1"
SMART = CrossfadeMode.SMART_CROSSFADE
STANDARD = CrossfadeMode.STANDARD_CROSSFADE


def _server(
    monkeypatch: pytest.MonkeyPatch,
    streams: StreamsController,
    *,
    provider: bool,
    buffer_size: BufferSize = BufferSize.BALANCED,
) -> PlayerQueue:
    """Set up whether the analysis provider is loaded and the buffer size, and return a queue."""
    monkeypatch.setattr(AudioAnalysisController, "smart_fades_provider_available", provider)
    streams.mass.config.set_raw_core_config_value("streams", CONF_BUFFER_SIZE, buffer_size)
    return cast("PlayerQueue", SimpleNamespace(queue_id=QUEUE_ID, crossfade_enabled=True))


@pytest.mark.parametrize(
    ("provider", "buffer_size", "use_analysis"),
    [
        (True, BufferSize.BALANCED, True),
        (True, BufferSize.MAXIMUM, True),
        (True, BufferSize.MINIMAL, False),
        (False, BufferSize.BALANCED, False),
        (False, BufferSize.MINIMAL, False),
    ],
)
async def test_a_queue_that_chose_nothing_only_gets_smart_crossfade_with_analysis(
    monkeypatch: pytest.MonkeyPatch,
    streams_controller: StreamsController,
    provider: bool,
    buffer_size: BufferSize,
    use_analysis: bool,
) -> None:
    """The default is smart where the tracks are analysed and the buffer has room for a plan."""
    queue = _server(monkeypatch, streams_controller, provider=provider, buffer_size=buffer_size)

    assert streams_controller.smart_fades_use_analysis is use_analysis
    assert streams_controller.get_crossfade_mode(queue) == (SMART if use_analysis else STANDARD)
    assert streams_controller.is_smart_fades_active(queue) is use_analysis


@pytest.mark.parametrize("buffer_size", [BufferSize.MINIMAL, BufferSize.BALANCED])
@pytest.mark.parametrize("provider", [False, True])
@pytest.mark.parametrize("per_queue", [False, True], ids=["global", "queue"])
async def test_a_chosen_crossfade_mode_is_used_on_every_server(
    monkeypatch: pytest.MonkeyPatch,
    streams_controller: StreamsController,
    per_queue: bool,
    provider: bool,
    buffer_size: BufferSize,
) -> None:
    """Smart and standard crossfade can both be chosen, whatever the server analyses."""
    queue = _server(monkeypatch, streams_controller, provider=provider, buffer_size=buffer_size)
    config = streams_controller.mass.config

    for mode in (SMART, STANDARD):
        if per_queue:
            config.set(f"{CONF_PLAYER_QUEUES}/{QUEUE_ID}/values/{CONF_CROSSFADE_MODE}", mode.value)
        else:
            config.set(
                f"{CONF_PLAYER_QUEUES}/{QUEUE_ID}/values/{CONF_CROSSFADE_MODE}", CONF_VALUE_GLOBAL
            )
            config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, mode.value)
        assert streams_controller.get_crossfade_mode(queue) == mode

    queue.crossfade_enabled = False
    assert streams_controller.get_crossfade_mode(queue) == CrossfadeMode.DISABLED


@pytest.mark.parametrize(
    ("global_style", "queue_style", "planned"),
    [
        (None, None, True),
        ("automatic", None, True),
        ("radio", None, False),
        ("radio", CONF_VALUE_GLOBAL, False),
        ("radio", "automatic", True),
        ("automatic", "radio", False),
    ],
)
async def test_radio_style_plans_no_smart_fades(
    monkeypatch: pytest.MonkeyPatch,
    streams_controller: StreamsController,
    global_style: str | None,
    queue_style: str | None,
    planned: bool,
) -> None:
    """A queue has a style of its own or follows the global one, and the mode is left as it is."""
    queue = _server(monkeypatch, streams_controller, provider=True)
    config = streams_controller.mass.config
    if global_style:
        config.set_raw_core_config_value(
            CONF_PLAYER_QUEUES, CONF_SMART_CROSSFADE_STYLE, global_style
        )
    if queue_style:
        config.set(
            f"{CONF_PLAYER_QUEUES}/{QUEUE_ID}/values/{CONF_SMART_CROSSFADE_STYLE}", queue_style
        )

    assert streams_controller.plans_smart_fades(QUEUE_ID) is planned
    assert streams_controller.plays_radio_style(QUEUE_ID) is not planned
    assert streams_controller.get_crossfade_mode(queue) == SMART

    # nothing is planned without the analysis, and the style stays as it is
    monkeypatch.setattr(AudioAnalysisController, "smart_fades_provider_available", False)
    assert streams_controller.plans_smart_fades(QUEUE_ID) is False
    assert streams_controller.plays_radio_style(QUEUE_ID) is not planned


@pytest.mark.parametrize(("planned", "held_back"), [(True, 45), (False, 25)])
@pytest.mark.parametrize("flow", [True, False], ids=["flow stream", "item stream"])
async def test_a_smart_fade_that_is_not_planned_holds_back_less_of_a_track(
    monkeypatch: pytest.MonkeyPatch, flow: bool, planned: bool, held_back: int
) -> None:
    """Listening to the ending of a track takes less of its tail than planning a transition."""
    first, second = (
        flow_queue_item("item-1", "First", 120),
        flow_queue_item("item-2", "Second", 120),
    )
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second, load_next=[second, QueueEmpty], crossfade_mode=SMART
    )
    mass.streams.plans_smart_fades.return_value = planned
    exhausted_at: dict[str, dict[str, int]] = {}
    if flow:
        _, _, exhausted_at = install_flow_item_streams(
            monkeypatch, audio, {"item-1": 120, "item-2": 120}
        )
        stream = audio.get_queue_flow_stream(
            cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT, session_id="session-1"
        )
    else:
        audio.select_pcm_format = AsyncMock(return_value=TEST_PCM_FORMAT)  # type: ignore[method-assign]
        mass.player_queues.index_by_id.return_value = 1
        install_item_streams(monkeypatch, audio)
        stream = open_item_stream(audio, first, SMART, with_analysis=planned)

    await drain_flow_stream(stream)

    build = cast("AsyncMock", audio.smart_fades_mixer.build).await_args
    assert build is not None
    assert build.kwargs["with_analysis"] is planned
    size = held_back * TEST_PCM_FORMAT.pcm_sample_size
    assert len(build.kwargs["fade_out_data"]) == size
    assert build.kwargs["fade_in_bytes_len"] == size
    if flow:
        # as much of the next track was read ahead while the tail was collected
        assert size <= exhausted_at["item-1"]["item-2"] < size + TEST_PCM_FORMAT.pcm_sample_size
    else:
        await audio._crossfade_handover.pop(QUEUE_ID).close()


@pytest.mark.parametrize(
    ("planned", "held_back"), [((True, False), 45), ((False, True), 25)], ids=["radio", "automatic"]
)
async def test_a_flow_stream_fades_in_the_style_that_was_chosen_while_a_track_played(
    monkeypatch: pytest.MonkeyPatch, planned: tuple[bool, bool], held_back: int
) -> None:
    """A new style makes the next fade, from the tail that was held back under the old one."""
    first, second = (
        flow_queue_item("item-1", "First", 120),
        flow_queue_item("item-2", "Second", 120),
    )
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second, load_next=[second, QueueEmpty], crossfade_mode=SMART
    )
    mass.streams.plans_smart_fades.side_effect = planned
    install_flow_item_streams(monkeypatch, audio, {"item-1": 120, "item-2": 120})

    emitted = await drain_flow_stream(
        audio.get_queue_flow_stream(
            cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT, session_id="session-1"
        )
    )

    build = cast("AsyncMock", audio.smart_fades_mixer.build).await_args
    assert build is not None
    assert build.kwargs["with_analysis"] is planned[1]
    assert len(build.kwargs["fade_out_data"]) == held_back * TEST_PCM_FORMAT.pcm_sample_size
    assert build.kwargs["fade_in_bytes_len"] == 25 * TEST_PCM_FORMAT.pcm_sample_size
    assert len(emitted) == 240 * TEST_PCM_FORMAT.pcm_sample_size


@pytest.mark.parametrize("rig", [UnlimitedProvider], indirect=True)
@pytest.mark.parametrize(
    ("mode", "standard_duration", "held_back", "seekable"),
    [
        (SMART, 8, 25, True),
        (STANDARD, 15, 15, True),
        (STANDARD, 8, 8, True),
        (STANDARD, 8, 8, False),
    ],
)
async def test_the_smallest_buffer_has_room_for_a_fade_in_a_flow_stream(
    rig: SlotRig,
    monkeypatch: pytest.MonkeyPatch,
    mode: CrossfadeMode,
    standard_duration: int,
    held_back: int,
    seekable: bool,
) -> None:
    """Reading the next track ahead leaves the start of it in its buffer, for the fade."""
    outgoing, incoming = rig.play("track 0", "track 1", realtime=False)
    for item in (outgoing, incoming):
        rig.sources[item.name] = partial(source, 120)
        assert item.streamdetails is not None
        item.duration = item.streamdetails.duration = 120
    install_mixer(rig, monkeypatch)
    rig.mass.streams.get_crossfade_mode.return_value = mode
    rig.mass.streams.plans_smart_fades.return_value = False
    settings = {CONF_BUFFER_SIZE: BufferSize.MINIMAL, CONF_CROSSFADE_DURATION: standard_duration}
    rig.mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default=None: (
        settings.get(key, default)
    )
    queue = rig.queues._queue_data[outgoing.queue_id].queue
    assert incoming.streamdetails is not None
    incoming.streamdetails.allow_seek = seekable
    # the next track is prepared long before the one that plays ends
    prepared = await rig.capture(incoming)
    await prepared.filled_up.wait()

    emitted = await drain(rig.audio.get_queue_flow_stream(queue, outgoing, PCM_FORMAT, SESSION_ID))

    # the fade is made of the audio that was prepared, not of a second capture of the track
    assert rig.buffer(incoming) is prepared
    assert rig.opened[incoming.name] == 1
    build = cast("AsyncMock", rig.audio.smart_fades_mixer.build)
    build.assert_awaited_once()
    assert build.await_args is not None
    assert build.await_args.kwargs["mode"] == mode
    # less than a second of the tail can play out while the fade is prepared
    tail = len(build.await_args.kwargs["fade_out_data"])
    assert held_back - 1 < tail / PCM_FORMAT.pcm_sample_size <= held_back
    assert build.await_args.kwargs["fade_in_bytes_len"] == tail
    assert emitted == 240 * PCM_FORMAT.pcm_sample_size


@pytest.mark.parametrize("rig", [UnlimitedProvider], indirect=True)
async def test_a_track_whose_source_failed_while_it_was_read_ahead_is_opened_again(
    rig: SlotRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read ahead that waits for its track to play hands over nothing of a failed source."""
    outgoing, incoming = rig.play("track 0", "track 1", realtime=False)
    breaks_off = asyncio.Event()
    # past the 12 seconds that are read before the track plays
    captures = [source(16, gate=breaks_off, fails=True), source(120)]

    async def _outgoing_source() -> AsyncGenerator[bytes]:
        async for second in source(100):
            yield second
        # the read ahead has its seconds, and the source it reads from fails before the end
        while prepared._read_position < 11:
            await asyncio.sleep(0)
        breaks_off.set()
        while not prepared.has_error:
            await asyncio.sleep(0)
        async for second in source(20):
            yield second

    rig.sources[outgoing.name] = _outgoing_source
    rig.sources[incoming.name] = lambda: captures.pop(0)
    for item in (outgoing, incoming):
        assert item.streamdetails is not None
        item.duration = item.streamdetails.duration = 120
    install_mixer(rig, monkeypatch)
    rig.mass.streams.get_crossfade_mode.return_value = SMART
    rig.mass.streams.plans_smart_fades.return_value = False
    settings = {CONF_BUFFER_SIZE: BufferSize.MINIMAL}
    rig.mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default=None: (
        settings.get(key, default)
    )
    queue = rig.queues._queue_data[outgoing.queue_id].queue
    prepared = await rig.capture(incoming)

    async with asyncio.timeout(5):
        emitted = await drain(
            rig.audio.get_queue_flow_stream(queue, outgoing, PCM_FORMAT, SESSION_ID)
        )

    assert rig.opened[incoming.name] == 2
    assert emitted == 240 * PCM_FORMAT.pcm_sample_size


@pytest.mark.parametrize(
    ("provider", "style", "held_back", "stretch"),
    [
        (True, SmartCrossfadeStyle.AUTOMATIC, 45, SMART_FADE_STRETCH),
        (True, SmartCrossfadeStyle.RADIO, 25, 0),
        (False, SmartCrossfadeStyle.AUTOMATIC, 25, 0),
    ],
)
async def test_a_mixed_file_counts_on_the_smart_fade_of_its_queue(
    provider: bool, style: SmartCrossfadeStyle, held_back: int, stretch: int
) -> None:
    """A file knows the tail its smart fade takes, and only a planned one makes it longer."""
    rig = CrossfadeQueueRig(
        make_mixed_pair(PCM_16), output_format=WAV_16, pcm_format=PCM_16, crossfade_mode=SMART
    )
    rig.ctrl._audio_analysis = MagicMock(smart_fades_provider_available=provider)
    config = cast("MagicMock", rig.mass.config)
    config.get_effective_player_queue_config_value.return_value = style
    await rig.decode()

    resp, _ = await rig.fetch("a", method="HEAD")

    assert resp.content_length == rig.offset(TRACK_SECONDS + stretch)
    mix = rig.file("a").mix
    assert mix is not None
    # one second more, for a track that is shorter than it says
    assert mix._tail_ms == (TRACK_SECONDS - held_back - 1) * 1000

    await rig.fetch("a", wanted=1)
    # the file is made the way its length was declared, also when the style changes meanwhile
    config.get_effective_player_queue_config_value.return_value = next(
        other for other in SmartCrossfadeStyle if other != style
    )
    await rig.fetch("a", f"bytes={rig.offset(1.0)}-")

    assert rig.mixes.await_args is not None
    assert rig.mixes.await_args.kwargs["with_analysis"] is bool(stretch)
