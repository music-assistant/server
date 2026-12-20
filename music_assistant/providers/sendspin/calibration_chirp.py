"""
Calibration chirp signal of the Sendspin provider.

Builds one period of the calibration track: a short logarithmic sine sweep followed
by a near-silent noise bed. See CALIBRATION.md for why the signal looks like this.
"""

from __future__ import annotations

import math
import random
import struct

SAMPLE_RATE = 48000
# enough for the -60 dBFS bed, which is still ~33 LSB
BIT_DEPTH = 16
CHANNELS = 2

# one 60 ms chirp every second, both in whole frames so the period can not drift
PERIOD_FRAMES = SAMPLE_RATE
CHIRP_FRAMES = SAMPLE_RATE * 60 // 1000

CHIRP_START_HZ = 500.0
CHIRP_END_HZ = 8000.0

# leaves headroom for the resampling and DSP of the playback pipeline
CHIRP_PEAK = 10 ** (-6 / 20)
# not digital silence: some hardware goes into standby on that and then cuts off
# the start of the next chirp
BED_PEAK = 10 ** (-60 / 20)
# fixed seed so the generated period is byte-identical on every run
BED_SEED = 0

_INT16_PEAK = 32767
# natural log of the frequency ratio of the sweep
_SWEEP_RATIO_LOG = math.log(CHIRP_END_HZ / CHIRP_START_HZ)
_CHIRP_DURATION = CHIRP_FRAMES / SAMPLE_RATE


def build_chirp_period() -> bytes:
    """Return one calibration period as interleaved stereo PCM_S16LE, both channels the same."""
    bed_noise = random.Random(BED_SEED)  # noqa: S311 - a repeatable noise bed, no secret
    samples: list[int] = []
    for frame in range(PERIOD_FRAMES):
        if frame < CHIRP_FRAMES:
            # Hann window, so the sweep fades in and out of the bed without a click
            window = 0.5 * (1.0 - math.cos(2.0 * math.pi * frame / CHIRP_FRAMES))
            value = CHIRP_PEAK * window * math.sin(chirp_phase(frame))
        else:
            value = BED_PEAK * (bed_noise.random() * 2.0 - 1.0)
        sample = int(value * _INT16_PEAK)
        samples.append(sample)
        samples.append(sample)
    return struct.pack(f"<{len(samples)}h", *samples)


def chirp_phase(frame: int) -> float:
    """
    Return the phase of the sweep in radians at the given frame.

    :param frame: Index of the frame within the chirp.
    """
    progress = frame / CHIRP_FRAMES
    scale = 2.0 * math.pi * CHIRP_START_HZ * _CHIRP_DURATION / _SWEEP_RATIO_LOG
    return scale * (math.exp(progress * _SWEEP_RATIO_LOG) - 1.0)
