"""Tests for the crossfade mode of a queue, and when smart crossfade uses the analysis."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import CrossfadeMode
from music_assistant_models.errors import QueueEmpty

from music_assistant.constants import CONF_CROSSFADE_MODE, CONF_PLAYER_QUEUES, CONF_VALUE_GLOBAL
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


@pytest.mark.parametrize(("use_analysis", "held_back"), [(True, 45), (False, 25)])
@pytest.mark.parametrize("flow", [True, False], ids=["flow stream", "item stream"])
async def test_a_smart_fade_without_analysis_holds_back_less_of_a_track(
    monkeypatch: pytest.MonkeyPatch, flow: bool, use_analysis: bool, held_back: int
) -> None:
    """Following the ending of a track takes less of its tail than planning a transition."""
    first, second = (
        flow_queue_item("item-1", "First", 120),
        flow_queue_item("item-2", "Second", 120),
    )
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second, load_next=[second, QueueEmpty], crossfade_mode=SMART
    )
    mass.streams.smart_fades_use_analysis = use_analysis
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
        stream = open_item_stream(audio, first, SMART)

    await drain_flow_stream(stream)

    build = cast("AsyncMock", audio.smart_fades_mixer.build).await_args
    assert build is not None
    size = held_back * TEST_PCM_FORMAT.pcm_sample_size
    assert len(build.kwargs["fade_out_data"]) == size
    assert build.kwargs["fade_in_bytes_len"] == size
    if flow:
        # as much of the next track was read ahead while the tail was collected
        assert size <= exhausted_at["item-1"]["item-2"] < size + TEST_PCM_FORMAT.pcm_sample_size
    else:
        await audio._crossfade_handover.pop(QUEUE_ID).close()


@pytest.mark.parametrize(
    ("provider", "held_back", "stretch"), [(True, 45, SMART_FADE_STRETCH), (False, 25, 0)]
)
async def test_a_mixed_file_counts_on_the_smart_fade_of_its_server(
    provider: bool, held_back: int, stretch: int
) -> None:
    """A file knows the tail its smart fade takes, and only a planned one makes it longer."""
    rig = CrossfadeQueueRig(
        make_mixed_pair(PCM_16), output_format=WAV_16, pcm_format=PCM_16, crossfade_mode=SMART
    )
    rig.ctrl._audio_analysis = MagicMock(smart_fades_provider_available=provider)
    await rig.decode()

    resp, _ = await rig.fetch("a", method="HEAD")

    assert resp.content_length == rig.offset(TRACK_SECONDS + stretch)
    mix = rig.file("a").mix
    assert mix is not None
    # one second more, for a track that is shorter than it says
    assert mix._tail_ms == (TRACK_SECONDS - held_back - 1) * 1000
