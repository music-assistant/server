"""Surround tones through the item route, the flow route and the PCM route."""

from __future__ import annotations

import asyncio
from pathlib import Path

from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import CONF_SURROUND_OUTPUT
from music_assistant.mass import MusicAssistant
from music_assistant.models.media_capabilities import AudioStreamMixin
from music_assistant.models.player import Player
from tests.controllers.streams.test_surround_playback import (
    _SURROUND_TONES,
    _details,
    _near,
    _source_format,
    _tones,
    _write_tones,
)

_WAIT = 20.0


def _file_provider(mass: MusicAssistant) -> str:
    """Return a loaded provider that leaves a local path for ffmpeg to open."""
    for provider in mass.get_providers():
        if not isinstance(provider, AudioStreamMixin):
            return provider.instance_id
    msg = "the booted server has no provider that leaves a file path alone"
    raise AssertionError(msg)


def _player_for(mass: MusicAssistant, protocol_id: str) -> Player:
    """Return the player of a demo protocol."""
    protocol = mass.players.get_protocol(protocol_id)
    assert protocol is not None
    assert protocol.player is not None
    return protocol.player


async def _wait_for_player(mass: MusicAssistant, protocol_id: str) -> None:
    """Wait until the demo protocol, its player and its queue exist."""
    deadline = asyncio.get_running_loop().time() + _WAIT
    while asyncio.get_running_loop().time() < deadline:
        protocol = mass.players.get_protocol(protocol_id)
        if protocol is not None and protocol.player is not None:
            player_id = protocol.player.player_id
            if mass.player_queues.get(mass.player_queues.queue_id_for(player_id)):
                return
        await asyncio.sleep(0.1)
    msg = f"player {protocol_id} did not register"
    raise AssertionError(msg)


async def _load_demo_players(mass: MusicAssistant) -> None:
    """Load two demo players: demo_0 offers surround, demo_1 stays stereo."""
    await mass.config._create_provider_instance("_demo_player_provider", {"number_of_players": 2})
    await _wait_for_player(mass, "demo_0")
    await _wait_for_player(mass, "demo_1")


async def _queue_item(
    mass: MusicAssistant, protocol_id: str, path: Path, channels: int
) -> QueueItem:
    """Put a local surround file on the player's queue and return the loaded item."""
    player_id = _player_for(mass, protocol_id).player_id
    queue_id = mass.player_queues.queue_id_for(player_id)
    details = _details(path, _source_format(channels), _file_provider(mass))
    details.duration = 1
    details.allow_seek = True
    details.can_seek = True
    details.queue_id = queue_id
    item = QueueItem(
        queue_id=queue_id,
        queue_item_id=path.name,
        name=path.name,
        duration=1,
        streamdetails=details,
    )
    await mass.player_queues.load(queue_id, [item], keep_remaining=False, keep_played=False)
    loaded = mass.player_queues.get_item(queue_id, path.name)
    assert loaded is not None
    loaded.streamdetails = details
    queue_data = mass.player_queues.queue_data(queue_id)
    queue_data.session_id = "surround-session"
    return loaded


async def _collect(stream: object) -> bytes:
    """Read a PCM stream to the end."""
    chunks: list[bytes] = []
    async for chunk in stream:  # type: ignore[attr-defined]
        chunks.append(chunk)
    pcm = b"".join(chunks)
    assert pcm, "the route produced no audio"
    return pcm


async def test_surround_tones_survive_the_item_flow_and_pcm_routes(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """
    A 5.1 file keeps each tone on the item route, the flow route and the PCM route.

    Crossfade on is the next start of the same item: the stream stays six
    channels. A stereo player on the same file stays at two channels, and the
    rear tones are folded onto the front pair.
    """
    await _load_demo_players(mass)
    mass.config.set_protocol_value("demo_0", CONF_SURROUND_OUTPUT, "5.1")
    surround = tmp_path / "surround.flac"
    _write_tones(surround, "5.1", _SURROUND_TONES)

    item = await _queue_item(mass, "demo_0", surround, 6)
    player = _player_for(mass, "demo_0")
    assert player.own_protocol is not None
    pcm_format = await mass.streams.audio.select_pcm_format(
        player.own_protocol, item.streamdetails, crossfade_enabled=False
    )
    assert pcm_format.channels == 6
    item_pcm = await _collect(
        mass.streams.audio.get_queue_item_stream(item, pcm_format, session_id="surround-session")
    )
    _near(_tones(item_pcm, pcm_format), _SURROUND_TONES)

    queue = mass.player_queues.get(item.queue_id)
    assert queue is not None
    queue.crossfade_enabled = True
    faded = await mass.streams.audio.select_pcm_format(
        player.own_protocol, item.streamdetails, crossfade_enabled=True
    )
    assert faded.channels == 6
    faded_pcm = await _collect(
        mass.streams.audio.get_queue_item_stream(item, faded, session_id="surround-session")
    )
    _near(_tones(faded_pcm, faded), _SURROUND_TONES)

    queue.crossfade_enabled = False
    flow_format = await mass.streams.audio.select_flow_pcm_format(
        player.own_protocol, item.streamdetails, crossfade_enabled=False
    )
    assert flow_format.channels == 6
    flow_pcm = await _collect(
        mass.streams.audio.get_queue_flow_stream(
            queue, item, flow_format, session_id="surround-session"
        )
    )
    _near(_tones(flow_pcm[: flow_format.pcm_sample_size], flow_format), _SURROUND_TONES)

    media = PlayerMedia(
        uri=item.uri,
        media_type=MediaType.TRACK,
        source_id=item.queue_id,
        queue_item_id=item.queue_item_id,
        queue_session_id="surround-session",
    )
    pcm_route = await _collect(mass.streams.get_stream(media, pcm_format, player_id="demo_0"))
    _near(_tones(pcm_route, pcm_format), _SURROUND_TONES)

    stereo_item = await _queue_item(mass, "demo_1", surround, 6)
    stereo_player = _player_for(mass, "demo_1")
    assert stereo_player.own_protocol is not None
    stereo_format = await mass.streams.audio.select_pcm_format(
        stereo_player.own_protocol, stereo_item.streamdetails, crossfade_enabled=False
    )
    assert stereo_format.channels == 2
    stereo_pcm = await _collect(
        mass.streams.audio.get_queue_item_stream(
            stereo_item, stereo_format, session_id="surround-session"
        )
    )
    heard = _tones(stereo_pcm, stereo_format)
    assert heard[0] != 0
    assert heard[1] != 0
