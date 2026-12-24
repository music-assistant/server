"""Tests for a Sendspin session that plays a 5.1 or 7.1 source to a member with that layout."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.helpers.audio import fold_pcm_to_stereo
from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import (
    SendspinPlaybackSession,
    _HistoryChunk,
    _PipelineConfig,
)
from tests.providers.sendspin.test_per_track_playback import (
    _CHUNK_DURATION_US,
    _SAMPLE_RATE,
    _T0,
    _media,
    _next_item_in,
    _player,
    _session,
    _TailHoldingFFMpeg,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

    from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat

LEADER_ID = "leader"
MEMBER_ID = "member"
_CHUNK_FRAMES = _SAMPLE_RATE * _CHUNK_DURATION_US // 1_000_000
_CHUNKS_PER_ITEM = 3


def _pcm(channels: int) -> AudioFormat:
    """Return the session PCM format in a number of channels."""
    return AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=_SAMPLE_RATE,
        bit_depth=32,
        channels=channels,
    )


def _source_chunk(item_id: str, index: int, channels: int) -> bytes:
    """Return a chunk of an item whose every sample tells its item, chunk and channel apart."""
    seed = sum(item_id.encode()) * 1000 + index * 10 + channels
    samples = np.random.default_rng(seed).uniform(-0.1, 0.1, (_CHUNK_FRAMES, channels))
    return samples.astype("<f4").tobytes()


class _LayoutSession:
    """A session that plays items of given channel counts to members with given layouts."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        items: dict[str, int],
        layouts: dict[str, int | None],
        *,
        start_queue_us: int = 0,
    ) -> None:
        """
        Build the session.

        :param items: Per queue item id, in play order, the channel count of its source.
        :param layouts: Per client id the channel count of its layout, None for stereo.
        :param start_queue_us: The length of the audio the first commit waits for.
        """
        self.items = items
        self.media = [_media(item_id) for item_id in items]
        player = self.player = _player()
        player.protocol_id = LEADER_ID
        player.flow_mode = False
        player._attr_current_media = self.media[0]
        player.api.group.clients = [SimpleNamespace(client_id=client_id) for client_id in layouts]
        player.mass.player_queues.get_next_item.side_effect = _next_item_in(list(items))
        player.mass.streams.get_stream = MagicMock(side_effect=self._source)
        session, self.push_stream = self.session, _ = _session(monkeypatch, player)
        self.push_stream.commit_lag = 3
        # the audio prepared for each channel, with the channel count of its format
        self.audio: dict[UUID, list[tuple[bytes, int]]] = {}
        monkeypatch.setattr(self.push_stream, "prepare_audio", self._prepare_audio)
        monkeypatch.setattr(
            session,
            "_select_session_pcm_formats",
            lambda: playback._session_pcm_formats(_SAMPLE_RATE),
        )
        monkeypatch.setattr(playback, "_START_QUEUE_US", start_queue_us)
        monkeypatch.setattr(SendspinPlaybackSession, "_wait_for_buffer_drain", AsyncMock())
        monkeypatch.setattr(session, "_member_layout", layouts.get)
        monkeypatch.setattr(
            session,
            "_get_item_streamdetails",
            lambda media: SimpleNamespace(
                sample_rate=_SAMPLE_RATE,
                seek_position=0,
                is_realtime=False,
                decoded_audio_format=None,
                audio_format=_pcm(items[media.queue_item_id]),
            ),
        )
        monkeypatch.setattr(
            session, "_later_item_sample_rate", AsyncMock(return_value=_SAMPLE_RATE)
        )
        monkeypatch.setattr(session, "_follow_session_sample_rate", AsyncMock())
        self.history: list[_HistoryChunk] = []
        monkeypatch.setattr(
            session,
            "_fanout_history_chunk_to_join_processors",
            AsyncMock(side_effect=self.history.append),
        )

    async def play(self) -> None:
        """Play all items to the end."""
        for media in self.media[1:]:
            assert self.session.set_next_media(media)
        await self.session._run_playback(self.media[0])

    @property
    def pulled_channels(self) -> list[int]:
        """Return the channel count each item was asked from the streams controller in."""
        get_stream = cast("MagicMock", self.player.mass.streams.get_stream)
        return [call.args[1].channels for call in get_stream.call_args_list]

    def sent(self, channel_id: UUID = MAIN_CHANNEL) -> bytes:
        """Return all audio sent on a channel."""
        return b"".join(pcm for pcm, _ in self.audio.get(channel_id, []))

    def sent_channels(self, channel_id: UUID = MAIN_CHANNEL) -> set[int]:
        """Return the channel counts of the formats a channel was sent in."""
        return {channels for _, channels in self.audio.get(channel_id, [])}

    def source(self, item_id: str, channels: int) -> bytes:
        """Return all audio of an item as its source gives it in a number of channels."""
        return b"".join(
            _source_chunk(item_id, index, channels) for index in range(_CHUNKS_PER_ITEM)
        )

    def _prepare_audio(
        self, pcm: bytes, audio_format: SendspinAudioFormat, *, channel_id: UUID
    ) -> None:
        self.audio.setdefault(channel_id, []).append((pcm, audio_format.channels))

    async def _source(
        self, media: Any, pcm_format: AudioFormat, *_args: object
    ) -> AsyncIterator[bytes]:
        for index in range(_CHUNKS_PER_ITEM):
            yield _source_chunk(media.queue_item_id, index, pcm_format.channels)


@pytest.mark.parametrize("source_channels", [1, 2, 6, 8])
async def test_a_group_without_a_layout_pulls_every_source_in_stereo(
    monkeypatch: pytest.MonkeyPatch, source_channels: int
) -> None:
    """Without a member with a layout the session asks for stereo and never mixes down itself."""
    rig = _LayoutSession(monkeypatch, {"item-1": source_channels}, {LEADER_ID: None})
    monkeypatch.setattr(playback, "fold_pcm_to_stereo", MagicMock(side_effect=AssertionError))

    await rig.play()

    assert rig.pulled_channels == [2]
    assert rig.sent() == rig.source("item-1", 2)
    assert rig.sent_channels() == {2}
    assert all(chunk.pulled is None and chunk.pull_channels == 2 for chunk in rig.history)


@pytest.mark.parametrize(
    ("source_channels", "layout", "pulled"),
    [(6, 6, 6), (8, 8, 8), (6, 8, 6), (8, 6, 8)],
)
async def test_a_multi_channel_source_is_pulled_in_its_layout_and_sent_as_its_stereo_mix(
    monkeypatch: pytest.MonkeyPatch, source_channels: int, layout: int, pulled: int
) -> None:
    """With a layout member a 5.1 or 7.1 source keeps its layout, and stereo is its direct mix."""
    rig = _LayoutSession(
        monkeypatch, {"item-1": source_channels}, {LEADER_ID: None, MEMBER_ID: layout}
    )

    await rig.play()

    assert rig.pulled_channels == [pulled]
    source = rig.source("item-1", pulled)
    assert rig.sent() == fold_pcm_to_stereo(source, _pcm(pulled))
    assert rig.sent_channels() == {2}
    assert b"".join(chunk.pulled or b"" for chunk in rig.history) == source
    assert {chunk.pull_channels for chunk in rig.history} == {pulled}


@pytest.mark.parametrize("source_channels", [1, 2])
async def test_a_stereo_source_is_pulled_in_stereo_also_with_a_layout_member(
    monkeypatch: pytest.MonkeyPatch, source_channels: int
) -> None:
    """A mono or stereo source is asked in stereo and sent as it comes, whoever is in the group."""
    rig = _LayoutSession(monkeypatch, {"item-1": source_channels}, {LEADER_ID: 8, MEMBER_ID: None})
    monkeypatch.setattr(playback, "fold_pcm_to_stereo", MagicMock(side_effect=AssertionError))

    await rig.play()

    assert rig.pulled_channels == [2]
    assert rig.sent() == rig.source("item-1", 2)
    assert all(chunk.pulled is None for chunk in rig.history)


async def test_the_audio_of_the_start_queue_keeps_its_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chunks the first commit joins are joined in their pulled layout too."""
    rig = _LayoutSession(
        monkeypatch, {"item-1": 6}, {LEADER_ID: 6}, start_queue_us=2 * _CHUNK_DURATION_US
    )

    await rig.play()

    first = rig.history[0]
    assert first.duration_us == 2 * _CHUNK_DURATION_US
    assert first.pulled is not None
    assert first.pcm == fold_pcm_to_stereo(first.pulled, _pcm(6))


@pytest.mark.parametrize("items", [{"item-1": 2, "item-2": 6}, {"item-1": 8, "item-2": 2}])
async def test_an_item_in_another_layout_starts_the_member_pipelines_over(
    monkeypatch: pytest.MonkeyPatch, items: dict[str, int]
) -> None:
    """Between a stereo and a 5.1 or 7.1 item the pipelines play out and start over, gapless."""
    rig = _LayoutSession(monkeypatch, items, {LEADER_ID: None, MEMBER_ID: 8})
    session = rig.session
    monkeypatch.setattr(
        session,
        "_read_pipeline_config",
        lambda player_id: _PipelineConfig(
            requires_transform=player_id == LEADER_ID,
            filter_params=("volume=1.0",) if player_id == LEADER_ID else (),
        ),
    )
    ffmpegs: list[tuple[_TailHoldingFFMpeg, int]] = []
    flushed_when_replaced: list[bool] = []

    def _create_ffmpeg(_config: object) -> _TailHoldingFFMpeg:
        flushed_when_replaced.extend(ffmpeg._eof for ffmpeg, _ in ffmpegs)
        ffmpeg = _TailHoldingFFMpeg()
        ffmpegs.append((ffmpeg, session._pull_channels))
        return ffmpeg

    monkeypatch.setattr(session, "_create_member_ffmpeg", _create_ffmpeg)

    await rig.play()

    pulls = list(items.values())
    assert rig.pulled_channels == pulls
    assert [pull for _, pull in ffmpegs] == pulls
    assert flushed_when_replaced == [True]
    stereo = b"".join(
        rig.source(item_id, 2)
        if channels == 2
        else fold_pcm_to_stereo(rig.source(item_id, channels), _pcm(channels))
        for item_id, channels in items.items()
    )
    assert rig.sent() == stereo
    (dsp_channel,) = rig.audio.keys() - {MAIN_CHANNEL}
    # the pipeline of the stereo member with DSP loses and repeats nothing at the change
    assert rig.sent(dsp_channel) == stereo
    per_item = [
        {chunk.pull_channels for chunk in rig.history[index : index + _CHUNKS_PER_ITEM]}
        for index in (0, _CHUNKS_PER_ITEM)
    ]
    assert per_item == [{pull} for pull in pulls]


def _history(pull_channels: list[int]) -> list[_HistoryChunk]:
    """Return sent chunks, oldest first, each pulled in the given channel count."""
    return [
        _HistoryChunk(
            _T0 + index * _CHUNK_DURATION_US,
            _CHUNK_DURATION_US,
            bytes([index]),
            _T0,
            _pcm(2),
            pull_channels=channels,
        )
        for index, channels in enumerate(pull_channels)
    ]


def test_pipelines_that_start_over_warm_up_on_audio_of_the_layout_they_take() -> None:
    """The audio a pipeline settles its filters on ends where the pulled layout changes."""
    session = SendspinPlaybackSession(_player())
    session._pcm_format = _pcm(2)
    session._pull_channels = 6
    session._history.extend(_history([2, 2, 6, 6]))

    assert [chunk.pcm for chunk in session._dsp_warm_up_chunks()] == [bytes([2]), bytes([3])]


def test_an_announcement_replaces_sent_audio_of_the_layout_that_plays_only() -> None:
    """Audio sent before a change of the pulled layout is not sent again for an announcement."""
    session = SendspinPlaybackSession(_player())
    session._pcm_format = _pcm(2)
    session._pull_channels = 6
    session._history.extend(_history([2, 2, 6, 6]))
    push_stream = cast("Any", MagicMock())
    # early enough for the players to take other audio for every chunk
    push_stream.now_us.return_value = _T0 - 5_000_000
    session._announcement = cast("Any", MagicMock(lead_us=0))

    _, _, resend = session._replaceable_audio(push_stream)

    assert [chunk.pcm for chunk in resend] == [bytes([2]), bytes([3])]
