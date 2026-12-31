"""
MP3 encoder for the stream of a slimproto player that follows a server timeline.

The stream is one endless MP3 file at a constant bit rate, without a bit reservoir: every
frame stands on its own and takes the same time on the network, whatever it holds.

An encoder and a decoder of MP3 each add samples before the first one of the audio. The
stream opens with an info frame that names what the encoder added. A player leaves that out
together with what its own decoder adds, so its audio is where the PCM had it.

This module does no I/O and knows nothing about the rest of the server.
"""

from __future__ import annotations

from typing import Final

import av
import numpy as np

# The sample rates the encoder takes: those with 1152 frames of audio in an MP3 frame.
MP3_SAMPLE_RATES: Final = (32000, 44100, 48000)
# the highest bit rate of the format, in bits per second
BIT_RATE = 320_000
# Frames of audio in an MP3 frame.
BLOCK_FRAMES = 1152
# Frames the encoder puts before the audio, and a decoder on top of them.
ENCODER_DELAY = 576
DECODER_DELAY = 529
# Bytes at the end of the stream a player may leave undecoded: the 2048 a player waits for
# in its stream buffer before it runs its decoder, and the 2048 the decoder reads at a time.
HELD_BACK_BYTES = 2 * 2048

# the bits of a sample rate in the header of a frame
_SAMPLE_RATE_BITS = {44100: 0b00, 48000: 0b01, 32000: 0b10}
# Audio frames the info frame says the stream has: as many as it can name, as a player may
# stop leaving out the delay of a stream without a length. One that counts to the end of
# them, a day on, plays on.
_ENDLESS = 0xFFFFFFFF


class Mp3Encoder:
    """Turns the 16-bit PCM of one stream into an MP3 stream, block by block."""

    def __init__(self, sample_rate: int, channels: int) -> None:
        """
        Initialize the encoder of a new stream.

        :param sample_rate: Sample rate of the PCM in Hz, one of `MP3_SAMPLE_RATES`.
        :param channels: Number of channels of the PCM: 1 or 2.
        """
        self._sample_rate = sample_rate
        self._channels = channels
        self._layout = "stereo" if channels == 2 else "mono"
        self._block_size = BLOCK_FRAMES * channels * 2
        # bytes of an MP3 frame, or one more where the bit rate does not divide into them
        self._frame_size = BLOCK_FRAMES // 8 * BIT_RATE // sample_rate
        self._context = av.CodecContext.create("libmp3lame", "w")
        self._context.sample_rate = sample_rate
        self._context.format = "s16p"
        self._context.layout = self._layout
        self._context.bit_rate = BIT_RATE
        self._context.options = {"reservoir": "0"}
        self._context.open()
        self.header = self._info_frame()
        self._pending = bytearray()
        self._blocks = 0
        # frames of PCM that went in
        self._frames = 0
        # The most whole blocks a player can not decode yet: the one the encoder waits with,
        # and the ones in the bytes a player holds back. What it decodes of the others is
        # behind them by the delay of the codec.
        self._held = (
            BLOCK_FRAMES * (1 + -(-HELD_BACK_BYTES // self._frame_size))
            + ENCODER_DELAY
            + DECODER_DELAY
        )

    @property
    def silence_held(self) -> int:
        """Return the most frames of silence a player leaves undecoded at the end of the stream."""
        return self._held + BLOCK_FRAMES

    @property
    def frames_held(self) -> int:
        """
        Return the number of frames of the PCM it took that a player can not decode yet.

        It can be read while another thread runs `encode`: the PCM that is in there counts.
        """
        return self._frames % BLOCK_FRAMES + self._held

    def encode(self, pcm: bytes) -> bytes:
        """
        Add PCM to the stream and return the MP3 frames that are complete with it.

        It takes tens of milliseconds for a second of audio, too long for the event loop: it
        can run in a thread, one call at a time.

        :param pcm: The next PCM of the stream, a whole number of frames.
        :return: The frames, nothing while the PCM does not complete one.
        """
        self._frames += len(pcm) // (self._channels * 2)
        pending = self._pending
        pending += pcm
        block_size = self._block_size
        parts = [
            self._encode_block(bytes(pending[start : start + block_size]))
            for start in range(0, len(pending) - block_size + 1, block_size)
        ]
        del pending[: len(parts) * block_size]
        return b"".join(parts)

    def flush(self) -> bytes:
        """Return the last frames of the stream, which ends with them: all that is in there."""
        last = self._encode_block(bytes(self._pending)) if self._pending else b""
        self._pending.clear()
        return last + b"".join(bytes(packet) for packet in self._context.encode(None))

    def _encode_block(self, block: bytes) -> bytes:
        """
        Return the MP3 frames that are complete with a block of PCM.

        :param block: The PCM of the block, or of less for the last one of a stream.
        """
        samples = np.frombuffer(block, "<i2").reshape(-1, self._channels)
        frame = av.AudioFrame(format="s16p", layout=self._layout, samples=len(samples))
        for channel in range(self._channels):
            frame.planes[channel].update(samples[:, channel].tobytes())
        frame.sample_rate = self._sample_rate
        frame.pts = self._blocks * BLOCK_FRAMES
        self._blocks += 1
        return b"".join(bytes(packet) for packet in self._context.encode(frame))

    def _info_frame(self) -> bytes:
        """Return the frame that tells a player what to leave out, which holds no audio."""
        stereo = self._channels == 2
        # MPEG 1 layer III without a checksum, at 320 kbit/s
        header = bytes(
            (0xFF, 0xFB, 0xE0 | _SAMPLE_RATE_BITS[self._sample_rate] << 2, 0x44 if stereo else 0xC4)
        )
        # the side info of a frame without audio, then the tag with the number of frames
        info = header + bytes(32 if stereo else 17) + b"Info" + (1).to_bytes(4, "big")
        info += _ENDLESS.to_bytes(4, "big")
        # players read the delay after the name of this encoder, at a fixed place: between
        # them it says that the bit rate is constant, and that it is 255 kbit/s or more
        info += b"LAME3.100" + b"\x01" + bytes(9) + b"\x00\xff"
        info += (ENCODER_DELAY << 12).to_bytes(3, "big")
        return info.ljust(self._frame_size, b"\0")
