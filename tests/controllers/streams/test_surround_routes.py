"""Surround tones through the item route, the flow route and the PCM route."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from music_assistant_models.enums import ContentType, MediaType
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

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat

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


async def test_a_grouped_stereo_player_receives_the_downmix(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """
    A 5.1 player grouped with a stereo player keeps 5.1, and the stereo player folds.

    Four channels sits between the two widths. The surround stream stays six,
    which is what the stereo member's own stream is folded from.
    """
    await _load_demo_players(mass)
    mass.config.set_protocol_value("demo_0", CONF_SURROUND_OUTPUT, "5.1")
    surround = tmp_path / "grouped.flac"
    _write_tones(surround, "5.1", _SURROUND_TONES)
    leader = mass.players.get_protocol("demo_0")
    assert leader is not None
    await leader.set_members(player_ids_to_add=["demo_1"])

    item = await _queue_item(mass, "demo_0", surround, 6)
    player = _player_for(mass, "demo_0")
    assert player.own_protocol is not None
    wide = await mass.streams.audio.select_pcm_format(
        player.own_protocol, item.streamdetails, crossfade_enabled=False
    )
    assert wide.channels == 6
    wide_pcm = await _collect(
        mass.streams.audio.get_queue_item_stream(item, wide, session_id="surround-session")
    )
    _near(_tones(wide_pcm, wide), _SURROUND_TONES)

    stereo_player = _player_for(mass, "demo_1")
    assert stereo_player.own_protocol is not None
    folded = await mass.streams.audio.select_pcm_format(
        stereo_player.own_protocol, item.streamdetails, crossfade_enabled=False
    )
    assert folded.channels == 2
    folded_pcm = await _collect(
        mass.streams.audio.get_queue_item_stream(item, folded, session_id="surround-session")
    )
    heard = _tones(folded_pcm, folded)
    assert heard[0] != 0
    assert heard[1] != 0

    stereo = tmp_path / "grouped-stereo.flac"
    _write_tones(stereo, "stereo", (1000, 1200))
    stereo_item = await _queue_item(mass, "demo_0", stereo, 2)
    stereo_wide = await mass.streams.audio.select_pcm_format(
        player.own_protocol, stereo_item.streamdetails, crossfade_enabled=False
    )
    assert stereo_wide.channels == 6
    mass.config.set_protocol_value("demo_0", "stereo_upmix", "all")
    upmixed = await _collect(
        mass.streams.audio.get_queue_item_stream(
            stereo_item, stereo_wide, session_id="surround-session"
        )
    )
    _near(_tones(upmixed, stereo_wide), (1000, 1200, 0, 0, 1000, 1200))


def _rms(pcm: bytes, audio_format: AudioFormat) -> list[float]:
    """Return the RMS of each channel."""
    channels = audio_format.channels
    if audio_format.content_type == ContentType.PCM_F32LE:
        samples = np.frombuffer(pcm, dtype="<f4")
    elif audio_format.content_type == ContentType.PCM_S16LE:
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    else:
        msg = f"unexpected PCM type {audio_format.content_type}"
        raise AssertionError(msg)
    frames = samples[: len(samples) // channels * channels].reshape(-1, channels)
    frames = frames[int(0.05 * audio_format.sample_rate) :]
    return [float(value) for value in np.sqrt((frames**2).mean(axis=0))]


async def test_stereo_upmix_copies_sides_and_filters_the_subwoofer(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """
    Upmix copies front left and front right onto the matching speakers.

    Centre off leaves the centre silent. Centre on is the next start, and the
    centre then carries the average. A 100 Hz tone at a 120 Hz cutoff is the
    width between the default 80 Hz cutoff and a tone the low-pass lets through.
    A 5.1 file with upmix on keeps its own channels.
    """
    await _load_demo_players(mass)
    mass.config.set_protocol_value("demo_0", CONF_SURROUND_OUTPUT, "5.1")
    player = _player_for(mass, "demo_0")
    assert player.own_protocol is not None

    stereo = tmp_path / "stereo.flac"
    _write_tones(stereo, "stereo", (1000, 1200))
    item = await _queue_item(mass, "demo_0", stereo, 2)
    pcm_format = await mass.streams.audio.select_pcm_format(
        player.own_protocol, item.streamdetails, crossfade_enabled=False
    )
    front_only = await _collect(
        mass.streams.audio.get_queue_item_stream(item, pcm_format, session_id="surround-session")
    )
    _near(_tones(front_only, pcm_format), (1000, 1200, 0, 0, 0, 0))

    mass.config.set_protocol_value("demo_0", "stereo_upmix", "all")
    copied = await _collect(
        mass.streams.audio.get_queue_item_stream(item, pcm_format, session_id="surround-session")
    )
    _near(_tones(copied, pcm_format), (1000, 1200, 0, 0, 1000, 1200))

    mass.config.set_protocol_value("demo_0", "stereo_upmix_centre", "mix")
    centred = await _collect(
        mass.streams.audio.get_queue_item_stream(item, pcm_format, session_id="surround-session")
    )
    centre_rms = _rms(centred, pcm_format)
    assert centre_rms[2] > centre_rms[0] * 0.2

    bass = tmp_path / "bass.flac"
    _write_tones(bass, "stereo", (100, 100))
    bass_item = await _queue_item(mass, "demo_0", bass, 2)
    mass.config.set_protocol_value("demo_0", "stereo_upmix_lfe_hz", 80)
    at_80 = _rms(
        await _collect(
            mass.streams.audio.get_queue_item_stream(
                bass_item, pcm_format, session_id="surround-session"
            )
        ),
        pcm_format,
    )
    mass.config.set_protocol_value("demo_0", "stereo_upmix_lfe_hz", 120)
    at_120 = _rms(
        await _collect(
            mass.streams.audio.get_queue_item_stream(
                bass_item, pcm_format, session_id="surround-session"
            )
        ),
        pcm_format,
    )
    assert at_120[3] > at_80[3]

    surround = tmp_path / "surround.flac"
    _write_tones(surround, "5.1", _SURROUND_TONES)
    wide = await _queue_item(mass, "demo_0", surround, 6)
    wide_pcm = await _collect(
        mass.streams.audio.get_queue_item_stream(wide, pcm_format, session_id="surround-session")
    )
    _near(_tones(wide_pcm, pcm_format), _SURROUND_TONES)

    mass.config.set_protocol_value("demo_0", "stereo_upmix_sub", "off")
    silent_sub = await _collect(
        mass.streams.audio.get_queue_item_stream(
            bass_item, pcm_format, session_id="surround-session"
        )
    )
    assert _tones(silent_sub, pcm_format)[3] == 0


async def test_a_surround_player_offers_the_upmix_settings(
    mass: MusicAssistant,
) -> None:
    """
    The player form lists the upmix level, the centre and the subwoofer.

    Front speakers only is the comfortable default. All speakers is the next
    start, and that is the value the centre and subwoofer settings depend on.
    """
    await _load_demo_players(mass)
    player = _player_for(mass, "demo_0")
    entries = {
        entry.key: entry for entry in await mass.config.get_player_config_entries(player.player_id)
    }
    level = next(entry for key, entry in entries.items() if key.endswith("stereo_upmix"))
    centre = next(entry for key, entry in entries.items() if key.endswith("stereo_upmix_centre"))
    sub = next(entry for key, entry in entries.items() if key.endswith("stereo_upmix_sub"))
    cutoff = next(entry for key, entry in entries.items() if key.endswith("stereo_upmix_lfe_hz"))
    assert [option.value for option in level.options] == ["front", "all"]
    assert level.default_value == "front"
    assert centre.depends_on == level.key
    assert centre.depends_on_value == "all"
    assert [option.value for option in centre.options] == ["off", "mix"]
    assert sub.depends_on == level.key
    assert sub.depends_on_value == "all"
    assert [option.value for option in sub.options] == ["off", "lowpass"]
    assert cutoff.depends_on == level.key
    assert cutoff.depends_on_value == "all"
    assert cutoff.range == (40, 200)

    stereo = _player_for(mass, "demo_1")
    stereo_keys = {
        entry.key for entry in await mass.config.get_player_config_entries(stereo.player_id)
    }
    assert not any(key.endswith("stereo_upmix") for key in stereo_keys)

    mass.config.set_protocol_value("demo_1", CONF_SURROUND_OUTPUT, "5.1")
    stored_keys = {
        entry.key for entry in await mass.config.get_player_config_entries(stereo.player_id)
    }
    assert any(key.endswith("stereo_upmix") for key in stored_keys)
    assert any(key.endswith("stereo_upmix_sub") for key in stored_keys)
