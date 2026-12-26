"""
A multi-channel player of real Sendspin clients, on a booted server.

The clients connect over a websocket and get the audio a speaker would play.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, cast

from aiosendspin.models.player import SupportedAudioFormat
from aiosendspin.models.types import AudioCodec
from music_assistant_models.enums import ChannelLayout, SpeakerChannel

from music_assistant.providers._demo_sendspin_clients import device
from music_assistant.providers._demo_sendspin_clients.scenarios import Scenario
from tests.controllers.streams.multi_channel_rig import (
    RATE,
    TONES,
    channel_tones,
    decode,
    load_files,
    write_tones,
)

from .conftest import wait_for

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from aiosendspin.client import AudioFormat as ClientAudioFormat

    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.sendspin.provider import SendspinProvider

    # the time a chunk plays at in microseconds, its audio and the format of that
    type _Chunk = tuple[int, bytes, ClientAudioFormat]

AMPLIFIER = "amplifier"
REAR_LEFT = "rear-left"
REAR_RIGHT = "rear-right"
AMPLIFIER_CHANNELS = [
    SpeakerChannel.FRONT_LEFT,
    SpeakerChannel.FRONT_RIGHT,
    SpeakerChannel.FRONT_CENTER,
    SpeakerChannel.LFE,
    SpeakerChannel.SIDE_LEFT,
    SpeakerChannel.SIDE_RIGHT,
]
SECONDS = 6.0


async def test_a_client_on_six_channels_gets_each_of_them_in_place(
    e2e_mass: MusicAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client on six channels and two stereo speakers play 7.1, each its own channels."""
    sendspin = cast("SendspinProvider", e2e_mass.get_provider("sendspin"))
    six_channels = [
        SupportedAudioFormat(codec=codec, channels=6, sample_rate=RATE, bit_depth=16)
        for codec in (AudioCodec.FLAC, AudioCodec.PCM)
    ]
    stereo = device.SUPPORTED_FORMATS
    heard: dict[str, list[_Chunk]] = defaultdict(list)
    clients: dict[str, device.FakeSendspinDevice] = {}
    try:
        for name in (AMPLIFIER, REAR_LEFT, REAR_RIGHT):
            monkeypatch.setattr(
                device,
                "SUPPORTED_FORMATS",
                [*six_channels, *stereo] if name == AMPLIFIER else stereo,
            )
            client = clients[name] = device.FakeSendspinDevice(
                Scenario(
                    scenario_id=name,
                    name=name,
                    product_name="Speaker",
                    description="",
                    unpaired_access=True,
                ),
                tmp_path,
                f"ws://127.0.0.1:{sendspin.server_port}/sendspin",
                e2e_mass.http_session,
            )
            await client.start()
            _record_audio(client, heard[name])
        assert await wait_for(lambda: len(sendspin.get_multi_channel_candidates()) == 3)
        player_ids = {}
        for name, client in clients.items():
            speaker = e2e_mass.players.get_player_by_protocol(client.client_id)
            assert speaker is not None
            player_ids[name] = speaker.player_id
        counts = e2e_mass.players.multi_channel_candidate_channel_counts("sendspin")
        assert counts == {
            player_ids[AMPLIFIER]: [1, 2, 6],
            player_ids[REAR_LEFT]: [1, 2],
            player_ids[REAR_RIGHT]: [1, 2],
        }

        player = await e2e_mass.players.create_multi_channel_player(
            "sendspin",
            "Home theater",
            {
                player_ids[AMPLIFIER]: AMPLIFIER_CHANNELS,
                player_ids[REAR_LEFT]: SpeakerChannel.BACK_LEFT,
                player_ids[REAR_RIGHT]: SpeakerChannel.BACK_RIGHT,
            },
        )
        assert player.channel_layout == ChannelLayout.LAYOUT_7_1
        assert player.own_protocol is not None
        path = tmp_path / "tones.flac"
        audio_format = write_tones(path, 8, SECONDS)
        [item] = await load_files(e2e_mass, player.own_protocol, [(path, audio_format, SECONDS)])
        await e2e_mass.player_queues.play_index(item.queue_id, item.queue_item_id)
        # the first two seconds of the audio of every speaker
        assert await wait_for(lambda: all(_seconds(heard[name]) > 2 for name in clients)), {
            name: _seconds(heard[name]) for name in clients
        }
    finally:
        for client in clients.values():
            await client.stop()

    # a FLAC file keeps the rear pair of 7.1 before the side pair
    left, right, center, lfe, rear_left, rear_right, side_left, side_right = TONES
    assert _tones(heard[AMPLIFIER], 6) == [
        [tone] for tone in (left, right, center, lfe, side_left, side_right)
    ]
    # a speaker on one channel gets it on both sides of its stereo format
    assert _tones(heard[REAR_LEFT], 2) == [[rear_left], [rear_left]]
    assert _tones(heard[REAR_RIGHT], 2) == [[rear_right], [rear_right]]


def _record_audio(client: device.FakeSendspinDevice, chunks: list[_Chunk]) -> None:
    """Add every chunk of audio a client gets from now on to a list."""
    assert client._client is not None
    client._client.add_audio_chunk_listener(
        lambda timestamp, audio, audio_format, _ahead: chunks.append(
            (timestamp, audio, audio_format)
        )
    )


def _seconds(chunks: list[_Chunk]) -> float:
    """Return the length of the audio a client got, in seconds."""
    return (chunks[-1][0] - chunks[0][0]) / 1_000_000 if chunks else 0


def _tones(chunks: list[_Chunk], channels: int) -> list[list[int]]:
    """
    Return the tones each channel of the FLAC audio a client got holds.

    :param chunks: The audio, all in one format.
    :param channels: The channel count it must have.
    """
    _, _, audio_format = chunks[0]
    assert all(other == audio_format for _, _, other in chunks)
    assert (audio_format.codec, audio_format.pcm_format.channels) == (AudioCodec.FLAC, channels)
    assert audio_format.codec_header is not None
    audio = audio_format.codec_header + b"".join(chunk for _, chunk, _ in chunks)
    return [list(tones) for tones in channel_tones(*decode(audio, channels), start=1)]
