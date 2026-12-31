"""Constants for the WLED Audio Sync provider."""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class ScalingMode(StrEnum):
    """Perceptual curves matching WLED's own FFT scaling modes."""

    SQUARE_ROOT = "square_root"
    LINEAR = "linear"
    LOGARITHMIC = "logarithmic"


CONF_LATENCY_MS: Final[str] = "latency_ms"
CONF_GAIN_DB: Final[str] = "gain_db"
CONF_SCALING_MODE: Final[str] = "scaling_mode"
CONF_PEAK_THRESHOLD: Final[str] = "peak_threshold"

DEFAULT_PORT: Final[int] = 11988
DEFAULT_LATENCY_MS: Final[int] = 100
# The extractor is calibrated against full-scale test signals, which real program material never reaches.
DEFAULT_GAIN_DB: Final[float] = 6.0
DEFAULT_SCALING_MODE: Final = ScalingMode.SQUARE_ROOT

# WLED always listens on this multicast group; only the port varies per zone.
WLED_MULTICAST_GROUP: Final[str] = "239.0.0.1"

# Best-effort match of WLED's 16-band log spectrum (43Hz-9259Hz).
SPECTRUM_BINS: Final[int] = 16
SPECTRUM_SCALE: Final = "log"
SPECTRUM_F_MIN: Final[int] = 43
SPECTRUM_F_MAX: Final[int] = 9259

# Weight of the newest frame in the loudness and spectrum EMAs, as visualizer frames arrive unsmoothed.
LOUDNESS_SMOOTHING: Final[float] = 0.7
SPECTRUM_SMOOTHING: Final[float] = 0.4

# Onset strength (0-255) below this is not reported as a WLED samplePeak hit.
DEFAULT_PEAK_THRESHOLD: Final[int] = 100

SEND_RATE_HZ: Final[int] = 40

# Cached features are dropped once no frame has been due for this long, so a stream that stops
# delivering frames without ending does not leave the lights repeating its last values.
STALE_FEATURES_US: Final[int] = 2_000_000
