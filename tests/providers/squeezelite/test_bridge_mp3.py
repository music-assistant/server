"""
Tests for the MP3 encoder of the Sendspin bridge of the squeezelite provider.

What the encoder makes is read back by an MP3 decoder that leaves out what the info frame
tells it to, as a player does.
"""

from __future__ import annotations

import io
import random

import av
import numpy as np
import pytest

from music_assistant.providers.squeezelite.bridge_mp3 import (
    BIT_RATE,
    BLOCK_FRAMES,
    DECODER_DELAY,
    ENCODER_DELAY,
    HELD_BACK_BYTES,
    MP3_SAMPLE_RATES,
    Mp3Encoder,
)

# every stream there is: its sample rate and its channels
STREAMS = [(sample_rate, channels) for sample_rate in MP3_SAMPLE_RATES for channels in (1, 2)]


def _pcm(frames: int, channels: int, seed: int = 1) -> bytes:
    """
    Return 16-bit PCM of noise.

    :param frames: The number of frames.
    :param channels: The number of channels, which hold the same.
    :param seed: The seed of the noise.
    """
    noise = np.random.default_rng(seed).normal(0, 4000, frames).astype("<i2")
    return np.repeat(noise, channels).tobytes()


def _sweep(sample_rate: int) -> np.ndarray:
    """Return 50 ms of a rising tone, which only matches itself at one place."""
    at = np.arange(sample_rate // 20) / sample_rate
    tone: np.ndarray = (np.sin(2 * np.pi * (500 + 40_000 * at) * at) * 12_000).astype("<i2")
    return tone


def split_mp3(stream: bytes) -> list[bytes]:
    """
    Return the frames of an MP3 stream, the info frame included.

    :param stream: The stream from its first byte.
    """
    frames, at = [], 0
    while at < len(stream):
        assert stream[at : at + 2] == b"\xff\xfb"
        sample_rate = {0: 44100, 1: 48000, 2: 32000}[stream[at + 2] >> 2 & 3]
        size = 144 * BIT_RATE // sample_rate + (stream[at + 2] >> 1 & 1)
        frames.append(stream[at : at + size])
        at += size
    return frames


def tag_of(frame: bytes) -> bytes:
    """
    Return what a frame has at the place where a player looks for an info frame, to its end.

    An encoder is free to fill the room a frame of audio has left, with its name for one.

    :param frame: The frame of an MP3 stream.
    """
    return frame[4 + (17 if frame[3] >> 6 == 3 else 32) :]


def decode_mp3(stream: bytes) -> np.ndarray:
    """
    Return the samples of the first channel a decoder makes of an MP3 stream.

    :param stream: The stream from its first byte.
    """
    with av.open(io.BytesIO(stream), mode="r", format="mp3") as container:
        blocks = [frame.to_ndarray()[0] for frame in container.decode(audio=0)]
    samples: np.ndarray = np.concatenate(blocks) * 32768
    return samples


def place_of(sound: np.ndarray, audio: np.ndarray) -> int:
    """
    Return the frame a sound starts at in audio.

    :param sound: The sound to look for.
    :param audio: The audio it is in.
    """
    size = len(audio) + len(sound)
    spectrum = np.fft.rfft(audio, size) * np.conj(np.fft.rfft(sound, size))
    return int(np.fft.irfft(spectrum, size)[: len(audio)].argmax())


@pytest.mark.parametrize(("sample_rate", "channels"), STREAMS)
def test_the_stream_opens_with_a_frame_that_names_the_delay(
    sample_rate: int, channels: int
) -> None:
    """A player finds the delay of the encoder and an endless stream where it looks for them."""
    header = Mp3Encoder(sample_rate, channels).header

    # a frame like the ones that follow
    assert split_mp3(header) == [header]
    assert (header[3] >> 6 == 3) == (channels == 1)
    # the tag comes after the side info
    tag = tag_of(header)
    assert tag[:4] == b"Info"
    # it has the number of frames and nothing else
    assert int.from_bytes(tag[4:8], "big") == 1
    assert int.from_bytes(tag[8:12], "big") == 0xFFFFFFFF
    assert tag[12:16] == b"LAME"
    delay = int.from_bytes(tag[33:36], "big")
    # nothing is to be left out at the end
    assert (delay >> 12, delay & 0xFFF) == (ENCODER_DELAY, 0)
    assert not any(tag[36:])


@pytest.mark.parametrize(("sample_rate", "channels"), STREAMS)
def test_every_frame_stands_on_its_own_at_a_constant_bit_rate(
    sample_rate: int, channels: int
) -> None:
    """Noise and silence take the same bytes, and no frame needs the ones before it."""
    encoder = Mp3Encoder(sample_rate, channels)
    silence = bytes(sample_rate * channels * 2)

    stream = encoder.encode(_pcm(sample_rate, channels) + silence + _pcm(sample_rate, channels))

    frames = split_mp3(stream)
    # one for every block but the one the encoder waits with
    assert len(frames) == 3 * sample_rate // BLOCK_FRAMES - 1
    # the audio of a frame starts right after its side info, not in a frame before it
    assert {frame[4] << 1 | frame[5] >> 7 for frame in frames} == {0}
    assert len(stream) * 8 / (len(frames) * BLOCK_FRAMES / sample_rate) == pytest.approx(
        BIT_RATE, rel=0.001
    )


@pytest.mark.parametrize(("sample_rate", "channels"), STREAMS)
def test_the_audio_is_decoded_where_the_pcm_had_it(sample_rate: int, channels: int) -> None:
    """A sound in the middle and one at the very end come back at their own frame."""
    sound = _sweep(sample_rate)
    frames = 2 * sample_rate + 321
    pcm = np.zeros(frames, "<i2")
    middle, end = sample_rate // 2, frames - len(sound)
    pcm[middle : middle + len(sound)] = pcm[end:] = sound
    data = np.repeat(pcm, channels).tobytes()
    encoder = Mp3Encoder(sample_rate, channels)
    rng = random.Random(1)  # noqa: S311
    stream, at = encoder.header, 0
    while at < len(data):
        size = rng.choice((1, 441, BLOCK_FRAMES, 5000)) * channels * 2
        stream += encoder.encode(data[at : at + size])
        at += size
    stream += encoder.flush()

    decoded = decode_mp3(stream)

    half = sample_rate
    assert place_of(sound, decoded[:half]) == middle
    assert half + place_of(sound, decoded[half:]) == end
    # all of the last sound, with less than two frames of silence after it
    assert frames <= len(decoded) < frames + 2 * BLOCK_FRAMES + DECODER_DELAY
    assert np.corrcoef(decoded[end:frames], sound)[0, 1] > 0.99


@pytest.mark.parametrize(("sample_rate", "channels"), STREAMS)
def test_the_encoder_tells_what_a_player_can_not_decode_yet(
    sample_rate: int, channels: int
) -> None:
    """All but the frames it names can be decoded without the bytes a player holds back."""
    encoder = Mp3Encoder(sample_rate, channels)
    rng = random.Random(3)  # noqa: S311
    stream, taken = encoder.header, 0
    for _ in range(60):
        frames = rng.randrange(1, 3000)
        stream += encoder.encode(_pcm(frames, channels))
        taken += frames
        if len(stream) < 3 * HELD_BACK_BYTES:
            continue
        # a player decodes the frames that are whole without those bytes, less the delay
        whole = [frame for frame in split_mp3(stream[len(encoder.header) :]) if frame]
        size = len(encoder.header)
        count = 0
        for frame in whole:
            size += len(frame)
            count += size <= len(stream) - HELD_BACK_BYTES
        decodable = count * BLOCK_FRAMES - ENCODER_DELAY - DECODER_DELAY
        assert decodable >= taken - encoder.frames_held
        assert decodable < taken - encoder.frames_held + 2 * BLOCK_FRAMES
        assert encoder.frames_held <= encoder.silence_held


def test_a_stream_that_ends_on_a_whole_block_has_little_left() -> None:
    """What the encoder waited with is all there is to send at the end."""
    encoder = Mp3Encoder(48000, 2)
    encoder.encode(bytes(3 * BLOCK_FRAMES * 4))

    assert 1 <= len(split_mp3(encoder.flush())) <= 2
