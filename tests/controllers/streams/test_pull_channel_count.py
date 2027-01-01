"""Tests for a protocol that pulls its audio in a channel count of its own."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    PlayerType,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import AudioFormat, UniqueList
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYER_QUEUES,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    PlaybackMethod,
)
from music_assistant.models.player_protocol import PlayableFormat
from tests.controllers.streams.multi_channel_rig import (
    OTHER_TONES,
    RATE,
    SESSION_ID,
    TONES,
    add_demo_players,
    assert_tones,
    channel_tones,
    in_place,
    load_files,
    wait_for_queue,
    write_tones,
)
from tests.controllers.streams.test_stream_channel_count import (
    STEREO,
    WIDE,
    _hi_res_details,
    _Protocol,
    _Rig,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol

PLAYER_ID = "demo_0"
MEMBER_ID = "demo_1"
# a player that plays stereo only, in a first format that is not the fallback of the core
STEREO_48K = [PlayableFormat(ContentType.FLAC, (48000, 96000), (24,))]


def _keeps_wide_sources(source_channels: int | None) -> int:
    """Return stereo for a source of two channels or fewer, else the nearest of 5.1 and 7.1."""
    if source_channels is None:
        return 8
    return 2 if source_channels <= 2 else 6 if source_channels <= 6 else 8


class _PullingProtocol(_Protocol):
    """A protocol that pulls its audio and converts it for its players itself."""

    # the channel count it pulls a source in, by the channel count of that source
    pulls: Callable[[int | None], int | None]
    asked: list[int | None]

    def pull_channel_count(
        self, source_channels: int | None, joining: Sequence[PlayerProtocol] = ()
    ) -> int | None:
        """Return the answer the test gave."""
        self.asked.append(source_channels)
        return self.pulls(source_channels)


class _LedProtocol(_Protocol):
    """A group whose leader renders its streams."""

    leader: PlayerProtocol

    def resolve_output_protocol(self) -> PlayerProtocol:
        """Return the leader the test gave."""
        return self.leader


@pytest.fixture
def rig() -> _Rig:
    """Return a rig without players."""
    rig = _Rig()
    rig.audio.needs_normalization_headroom = MagicMock(return_value=False)
    rig.audio.dsp_may_process = MagicMock(return_value=False)
    return rig


def _pulling(
    rig: _Rig,
    formats: list[PlayableFormat],
    pulls: Callable[[int | None], int | None],
    output_channels: str | None = None,
    *,
    leads_others: bool = False,
) -> _PullingProtocol:
    """
    Attach a protocol that pulls its audio in the channel count a test gives.

    :param rig: The rig the protocol is attached in.
    :param formats: The formats its player plays.
    :param pulls: The channel count it pulls a source in.
    :param output_channels: The output channels stored for it, None for nothing.
    :param leads_others: Whether its player leads another player.
    """
    protocol = rig.protocol("player", formats, output_channels, protocol_class=_PullingProtocol)
    assert isinstance(protocol, _PullingProtocol)
    protocol.pulls = pulls
    protocol.asked = []
    if leads_others:
        assert protocol.player is not None
        protocol.player._state = replace(
            protocol.player._state, group_members=UniqueList(["player", "member"])
        )
    return protocol


@pytest.mark.parametrize(
    ("output_channels", "formats", "leads_others", "answer"),
    [
        # stereo for a player that asks for 5.1 and plays alone
        ("5.1", WIDE, False, 2),
        # more than two channels for a player that leads others, and for one that lists
        # no such format
        ("5.1", WIDE, True, 6),
        (None, STEREO, True, 8),
    ],
)
def test_the_audio_of_an_item_is_kept_in_the_width_its_protocol_pulls(
    rig: _Rig,
    output_channels: str | None,
    formats: list[PlayableFormat],
    leads_others: bool,
    answer: int,
) -> None:
    """The stream a queue item is prepared for has the most channels its protocol pulls."""
    protocol = _pulling(
        rig, formats, lambda _source: answer, output_channels, leads_others=leads_others
    )

    assert rig.audio.queue_item_channel_count(rig.queue_item(protocol, MediaType.TRACK)) == answer
    assert protocol.asked == [None]


def test_the_audio_of_an_item_of_a_group_is_kept_in_the_width_its_leader_pulls(
    rig: _Rig,
) -> None:
    """The stream a queue item of a group is prepared for has the channels its leader pulls."""
    leader = _pulling(rig, WIDE, lambda _source: 6, "5.1", leads_others=True)
    group = rig.protocol("group", STEREO, player_type=PlayerType.GROUP, protocol_class=_LedProtocol)
    assert isinstance(group, _LedProtocol)
    group.leader = leader

    item = rig.queue_item(group, MediaType.TRACK)
    assert rig.audio.queue_item_channel_count(item) == 6
    assert rig.audio.queue_channel_count(item.queue_id) == 6
    assert leader.asked == [None, None]


def test_a_protocol_without_an_answer_gets_the_stream_of_every_other_one(rig: _Rig) -> None:
    """A protocol that answers None plays 5.1 alone and stereo while it leads others."""
    protocol = _pulling(rig, WIDE, lambda _source: None, "5.1")
    assert protocol.player is not None
    item = rig.queue_item(protocol, MediaType.TRACK)
    assert rig.audio.queue_item_channel_count(item) == 6

    protocol.player._state = replace(
        protocol.player._state, group_members=UniqueList(["player", "member"])
    )

    assert rig.audio.queue_item_channel_count(item) == 2
    assert protocol.asked == [None, None]


@pytest.mark.parametrize("formats", [STEREO_48K, WIDE])
async def test_what_a_protocol_pulls_leaves_the_formats_of_its_player_alone(
    rig: _Rig, formats: list[PlayableFormat]
) -> None:
    """The width, sample rate and bit depth selected for a player do not follow its pull."""
    pulling = _pulling(rig, formats, _keeps_wide_sources, "5.1", leads_others=True)
    plain = rig.protocol("plain", formats, "5.1", domain="other")
    assert plain.player is not None
    plain.player._state = replace(
        plain.player._state, group_members=UniqueList(["plain", "member"])
    )
    details = _hi_res_details(6)

    async def _selected(protocol: _Protocol) -> list[object]:
        return [
            rig.audio.stream_channel_count(protocol, ContentType.FLAC),
            await rig.audio.select_pcm_format(protocol, details, crossfade_enabled=False),
            await rig.audio.select_flow_pcm_format(protocol, details),
            rig.audio.item_output_format(ContentType.FLAC, protocol, details),
            await rig.audio.get_output_format("flac", protocol, 96000, 24),
        ]

    selected = await _selected(pulling)

    assert selected == await _selected(plain)
    assert pulling.asked == []
    channels, pcm_format, *_ = selected
    assert channels == 2
    assert isinstance(pcm_format, AudioFormat)
    assert (pcm_format.sample_rate, pcm_format.channels) == (max(formats[0].sample_rates), 2)


# -- through a booted server --


@pytest.fixture
async def pulling_player(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> PlayerProtocol:
    """
    Return a stereo player that leads another one, whose protocol pulls its audio itself.

    It pulls a source of more than two channels in the nearest of 5.1 and 7.1, and every
    other one in stereo.

    :param mass: The booted server the players are of.
    :param monkeypatch: Gives the protocol of the player its answer.
    """
    await add_demo_players(mass, 2)
    # the level of a file is the level of its stream
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.DISABLED
    )
    player = await wait_for_queue(mass, PLAYER_ID)
    await wait_for_queue(mass, MEMBER_ID)
    monkeypatch.setattr(
        type(player),
        "pull_channel_count",
        lambda self, source_channels: (
            _keeps_wide_sources(source_channels) if self is player else None
        ),
    )
    # it takes its next item ahead of time and plays gapless, so its item streams crossfade
    player.supported_features.update({PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK})
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, PlaybackMethod.PLAYER_QUEUE)
    player._attr_group_members = [PLAYER_ID, MEMBER_ID]
    player.update_state()
    return player


async def _pull(
    mass: MusicAssistant, player: PlayerProtocol, item: QueueItem, channels: int
) -> tuple[bytes, AudioFormat]:
    """
    Pull the stream of a queue item as raw PCM, as its protocol does.

    :param mass: The booted server.
    :param player: The protocol that pulls the stream.
    :param item: The queue item the stream is of.
    :param channels: The channel count the protocol pulls the item in.
    """
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=channels
    )
    media = PlayerMedia(
        uri=item.uri,
        media_type=MediaType.TRACK,
        source_id=item.queue_id,
        queue_item_id=item.queue_item_id,
        queue_session_id=SESSION_ID,
    )
    pcm = b"".join(
        [
            chunk
            async for chunk in mass.streams.get_stream(
                media, pcm_format, player_id=player.protocol_id
            )
        ]
    )
    return pcm, pcm_format


@pytest.mark.parametrize("channels", [2, 6, 8])
async def test_a_source_reaches_a_protocol_that_pulls_it_with_every_channel_in_place(
    mass: MusicAssistant, pulling_player: PlayerProtocol, tmp_path: Path, channels: int
) -> None:
    """A 5.1 or 7.1 file is kept and pulled in its own layout, also by a player that leads others."""
    audio_format = write_tones(tmp_path / "file.flac", channels, 2)
    (item,) = await load_files(mass, pulling_player, [(tmp_path / "file.flac", audio_format, 2)])

    pcm, pcm_format = await _pull(mass, pulling_player, item, channels)

    assert item.streamdetails is not None
    assert item.streamdetails.buffer is not None
    assert item.streamdetails.buffer.pcm_format.channels == channels
    assert_tones(pcm, pcm_format, in_place(channels))


async def test_audio_prepared_in_another_width_than_its_protocol_pulls_is_prepared_again(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio of the next item that waits in stereo is read again once its protocol pulls 5.1."""
    monkeypatch.setattr(
        type(pulling_player), "pull_channel_count", lambda _self, _source_channels: 2
    )
    first = write_tones(tmp_path / "first.flac", 6, 2)
    second = write_tones(tmp_path / "second.flac", 6, 2, OTHER_TONES)
    items = await load_files(
        mass,
        pulling_player,
        [(tmp_path / "first.flac", first, 2), (tmp_path / "second.flac", second, 2)],
    )
    queues = mass.player_queues
    preparation = queues.prepare_next_audio_buffer(items[0].queue_id, items[0].queue_item_id)
    assert preparation is not None
    await preparation
    assert items[1].streamdetails is not None
    in_stereo = items[1].streamdetails.buffer
    assert in_stereo is not None
    assert in_stereo.pcm_format.channels == 2
    # the audio that waits is good for the stream it was prepared for
    assert queues.prepare_next_audio_buffer(items[0].queue_id, items[0].queue_item_id) is None

    monkeypatch.setattr(
        type(pulling_player), "pull_channel_count", lambda _self, _source_channels: 8
    )
    preparation = queues.prepare_next_audio_buffer(items[0].queue_id, items[0].queue_item_id)

    assert preparation is not None
    await preparation
    in_5_1 = items[1].streamdetails.buffer
    assert in_5_1 is not None
    assert in_5_1 is not in_stereo
    assert in_5_1.pcm_format.channels == 6


@pytest.mark.parametrize(
    ("first_channels", "second_channels", "mixed"),
    [(2, 2, True), (6, 6, True), (8, 8, True), (2, 6, False), (6, 2, False), (6, 8, False)],
)
async def test_two_items_mix_only_when_they_are_pulled_in_the_same_width(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    first_channels: int,
    second_channels: int,
    mixed: bool,
) -> None:
    """Two sources a protocol pulls in one width crossfade, a stereo and a 5.1 one play gapless."""
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    first = write_tones(tmp_path / "first.flac", first_channels, 10)
    second = write_tones(tmp_path / "second.flac", second_channels, 10, OTHER_TONES)
    items = await load_files(
        mass,
        pulling_player,
        [(tmp_path / "first.flac", first, 10), (tmp_path / "second.flac", second, 10)],
    )
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    # the audio of the second file is ready ahead of the boundary, as it is for a queue that
    # plays in real time
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await _pull(mass, pulling_player, items[0], first_channels)

    if not mixed:
        # the first file plays to its end
        assert len(pcm) == 10 * pcm_format.pcm_sample_size
    end = channel_tones(pcm, pcm_format, start=8.25)
    assert [sorted(tones) for tones in end] == [
        sorted({TONES[channel], OTHER_TONES[channel]} if mixed else {TONES[channel]})
        for channel in range(first_channels)
    ]
