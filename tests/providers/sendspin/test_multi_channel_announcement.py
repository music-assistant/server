"""Tests for an announcement mixed into a Sendspin session that plays a 5.1 or 7.1 item."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock
from uuid import uuid4

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.helpers.audio import fold_pcm_to_stereo
from music_assistant.providers.sendspin.playback import _PipelineConfig
from tests.providers.sendspin.test_announcement_mix import (
    CLIP_FRAMES,
    CLIP_LEVEL,
    DUCK,
    LEAD_FRAMES,
    OVERLAY_FRAMES,
    RAMP_FRAMES,
    _MixHarness,
    _music,
    _overlay,
)
from tests.providers.sendspin.test_dsp_channel_alignment import (
    LEADER_ID,
    SAMPLE_RATE,
    SLICE_FRAMES,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

LAYOUT = 6
LAYOUT_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=SAMPLE_RATE, bit_depth=32, channels=LAYOUT
)


def _layout_music(first_frame: int, frames: int) -> np.ndarray:
    """Return frames of a 5.1 source: every channel plays the ramp at a level of its own."""
    levels = np.arange(1, LAYOUT + 1, dtype=np.float32) / LAYOUT
    return _music(first_frame, frames)[:, np.newaxis] * levels


def _overlay_gain() -> np.ndarray:
    """Return the gain of the music over a whole overlay, frame by frame."""
    gain = np.full(OVERLAY_FRAMES, DUCK)
    ramp = np.arange(RAMP_FRAMES) / RAMP_FRAMES
    gain[:RAMP_FRAMES] = 1 - (1 - DUCK) * ramp
    gain[OVERLAY_FRAMES - RAMP_FRAMES :] = DUCK + (1 - DUCK) * ramp
    return gain


class _LayoutMixHarness(_MixHarness):
    """A session that plays a 5.1 item to a leader with a 5.1 layout, through an identity chain."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        session = self.session
        monkeypatch.setattr(session, "_item_pull_channels", lambda _media: LAYOUT)
        monkeypatch.setattr(
            session,
            "_read_pipeline_config",
            lambda _player_id: _PipelineConfig(
                requires_transform=True,
                filter_params=("volume=1.0",),
                input_channels=LAYOUT,
                output_channels=LAYOUT,
                on_layout=True,
            ),
        )
        # the cache of the leader's channel is what the tests read its audio from
        self.layout_channel = uuid4()
        self.push_stream.enable_pcm_cache_for_channel(self.layout_channel)
        session._preassigned_channels[LEADER_ID] = self.layout_channel

    def frames(self, channel_id: UUID, channels: int) -> tuple[int, np.ndarray]:
        """Return when the committed audio of a channel starts, and its frames."""
        chunks = self.push_stream.get_cached_pcm_chunks(channel_id)
        end_us = chunks[0].timestamp_us
        for chunk in chunks:
            # every chunk follows the one before: nothing is missing or sent twice
            assert chunk.timestamp_us == end_us
            end_us += chunk.duration_us
        pcm = b"".join(chunk.pcm_data for chunk in chunks)
        return chunks[0].timestamp_us, np.frombuffer(pcm, dtype="<f4").reshape(-1, channels)

    async def _source(self) -> AsyncIterator[bytes]:
        index = 0
        while True:
            while self._source_limit is not None and index >= self._source_limit:
                if self.source_ended:
                    return
                self._source_wakeup.clear()
                await self._source_wakeup.wait()
            yield _layout_music(index * SLICE_FRAMES, SLICE_FRAMES).tobytes()
            index += 1


async def test_a_clip_plays_on_the_front_pair_of_audio_with_more_channels() -> None:
    """In 5.1 audio the music goes down on every channel and the clip is added to the first two."""
    overlay = _overlay()
    overlay.start(0)
    music = _layout_music(0, OVERLAY_FRAMES)

    mixed = np.frombuffer(overlay.mix(music.tobytes(), 0, LAYOUT_FORMAT), dtype="<f4").reshape(
        -1, LAYOUT
    )

    ducked = music * _overlay_gain()[:, np.newaxis]
    clip = np.zeros(OVERLAY_FRAMES)
    clip[LEAD_FRAMES : LEAD_FRAMES + CLIP_FRAMES] = CLIP_LEVEL
    np.testing.assert_allclose(mixed[:, 2:], ducked[:, 2:], atol=1e-6)
    np.testing.assert_allclose(mixed[:, :2], ducked[:, :2] + clip[:, np.newaxis], atol=1e-6)


async def test_a_clip_is_left_out_of_audio_at_another_rate_whatever_its_channels() -> None:
    """Audio at another sample rate than the clip is returned as it is."""
    overlay = _overlay()
    overlay.start(0)
    other_rate = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=LAYOUT
    )
    pcm = _layout_music(0, SLICE_FRAMES).tobytes()

    assert overlay.mix(pcm, 0, other_rate) is pcm


@pytest.mark.parametrize("level_offset", [None, -7.66])
async def test_an_announcement_in_a_5_1_item_plays_at_the_same_samples_on_every_member(
    monkeypatch: pytest.MonkeyPatch, level_offset: float | None
) -> None:
    """
    The clip is cut into the audio sent ahead of a 5.1 item, for stereo and 5.1 alike.

    It plays at its own level, also where the 5.1 item is turned down to that of its mix.
    """
    harness = _LayoutMixHarness(monkeypatch)
    # it plays item by item
    cast("Any", harness.session.player).flow_mode = False
    cast("Any", harness.session)._get_item_streamdetails.return_value = MagicMock()
    streams_audio = cast("Any", harness.session.player.mass.streams.audio)
    streams_audio.pulled_level_offset.return_value = level_offset
    try:
        await harness.start()
        await harness.commit(50)

        start_us = await harness.announce(_overlay(), commits=80)

        stereo_first_us, stereo = harness.frames(MAIN_CHANNEL, 2)
        layout_first_us, layout = harness.frames(harness.layout_channel, LAYOUT)
        assert layout_first_us == stereo_first_us
        assert len(layout) == len(stereo)
        music = _layout_music(0, len(layout))
        folded = np.frombuffer(
            fold_pcm_to_stereo(music.tobytes(), LAYOUT_FORMAT), dtype="<f4"
        ).reshape(-1, 2)
        music *= np.float32(10 ** ((level_offset or 0) / 20))
        start = (start_us - stereo_first_us) * SAMPLE_RATE // 1_000_000
        overlay = slice(start, start + OVERLAY_FRAMES)
        gain = _overlay_gain()[:, np.newaxis]
        clip = np.zeros((OVERLAY_FRAMES, 1))
        clip[LEAD_FRAMES : LEAD_FRAMES + CLIP_FRAMES] = CLIP_LEVEL
        # around the announcement both play the item as it is
        for played, source in ((layout, music), (stereo, folded)):
            np.testing.assert_array_equal(played[:start], source[:start])
            np.testing.assert_array_equal(
                played[start + OVERLAY_FRAMES :], source[start + OVERLAY_FRAMES :]
            )
        np.testing.assert_allclose(stereo[overlay], folded[overlay] * gain + clip, atol=1e-6)
        np.testing.assert_allclose(layout[overlay, 2:], (music[overlay] * gain)[:, 2:], atol=1e-6)
        np.testing.assert_allclose(
            layout[overlay, :2], (music[overlay] * gain)[:, :2] + clip, atol=1e-6
        )
    finally:
        await harness.close()
