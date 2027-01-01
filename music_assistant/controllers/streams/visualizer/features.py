"""Spectrum, loudness and onsets, computed the way the visualizer role of Sendspin does."""

from __future__ import annotations

from importlib.util import find_spec
from typing import Final

from .messages import VisualizerType

FEATURE_TYPES: Final = frozenset(
    {VisualizerType.SPECTRUM, VisualizerType.LOUDNESS, VisualizerType.PEAK}
)
# How many spectrum and loudness frames there are per second.
FEATURE_RATE: Final = 30
SPECTRUM_BANDS: Final = {"n_disp_bins": 64, "scale": "mel", "f_min": 40, "f_max": 16000}
# The type and the timestamp ahead of the payload of a packed frame.
PACKED_HEADER_SIZE: Final = 9


def features_available() -> bool:
    """Return whether this server can compute spectrum, loudness and onsets."""
    # aiosendspin comes in as a dependency of the Sendspin provider
    return find_spec("aiosendspin") is not None


class FeatureExtractor:
    """Computes spectrum, loudness and onsets from audio that is fed to it second by second."""

    def __init__(self, sample_rate: int) -> None:
        """
        Initialize the extractor. Slow the first time, so call it from a thread.

        :param sample_rate: The sample rate of the audio.
        """
        # imported here, not at module load: aiosendspin is a dependency of the Sendspin
        # provider, so the server has to start without it
        from aiosendspin.models.visualizer import (  # noqa: PLC0415
            StreamStartVisualizer,
            VisualizerSpectrum,
        )
        from aiosendspin.server.roles.visualizer.features import (  # noqa: PLC0415
            VisualizerFeatureExtractor,
        )
        from aiosendspin.server.roles.visualizer.packing import (  # noqa: PLC0415
            pack_extracted_frame,
        )

        self._pack = pack_extracted_frame
        self._extractor = VisualizerFeatureExtractor(
            sample_rate=sample_rate,
            channels=1,
            config=StreamStartVisualizer(
                types=("spectrum", "loudness", "peak"),
                rate_max=FEATURE_RATE,
                spectrum=VisualizerSpectrum.from_dict(SPECTRUM_BANDS),
            ),
        )

    def process(self, audio: bytes, media_us: int) -> list[tuple[VisualizerType, int, bytes]]:
        """
        Return the features of the next piece of audio: type, media time and payload of each.

        :param audio: Mono 16 bit PCM.
        :param media_us: The media time the audio starts at, in microseconds.
        """
        return [
            (kind, frame.timestamp_us, packed[PACKED_HEADER_SIZE:])
            for frame in self._extractor.process_chunk(audio, media_us)
            for kind in FEATURE_TYPES
            for _, packed in self._pack(frame, (kind,))
        ]
