"""What a visualizer can ask for, and the messages it gets."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class VisualizerType(StrEnum):
    """What a visualizer can ask for. The README of this package describes the data of each."""

    WAVEFORM = "waveform"
    BEAT = "beat"
    COLOR = "color"
    SPECTRUM = "spectrum"
    LOUDNESS = "loudness"
    PEAK = "peak"


@dataclass(frozen=True, slots=True)
class VisualizerFrame:
    """
    A piece of what a player plays.

    :param type: What the frame is about.
    :param timestamp_us: The moment its audio is heard, in microseconds of ``time.monotonic()``.
    :param data: The payload of a frame of this type.
    """

    type: VisualizerType
    timestamp_us: int
    data: bytes


@dataclass(frozen=True, slots=True)
class VisualizerReset:
    """
    The frames handed over before this message no longer apply.

    :param playing: Whether a new timeline starts, or nothing plays any more.
    :param sample_rate: The sample rate of the waveform from here on, None when nothing plays.
    """

    playing: bool
    sample_rate: int | None


@dataclass(frozen=True, slots=True)
class VisualizerColors:
    """
    The palette of the artwork a player shows.

    :param palette: The red, green and blue of each field, or None for a field without a color.
    """

    palette: dict[str, list[int] | None]


type VisualizerMessage = VisualizerFrame | VisualizerReset | VisualizerColors
