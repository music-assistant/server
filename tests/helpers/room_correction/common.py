"""What the room correction engine tests share: the test rate and a simple room."""

from __future__ import annotations

import numpy as np
import scipy.signal as sig

FS = 48000
# the silence the test recordings start with
LEAD_S = 4.3
IR_N = 4096


def room_ir(delay_n: int, gain_db: float) -> np.ndarray:
    """Return the impulse response of a room that delays and scales the sound above 40 Hz."""
    h = np.zeros(IR_N)
    h[delay_n] = 10 ** (gain_db / 20)
    ir: np.ndarray = sig.lfilter(*sig.butter(2, 40, "highpass", fs=FS), h)
    return ir
