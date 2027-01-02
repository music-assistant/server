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
    TRACK = "track"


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


@dataclass(frozen=True, slots=True)
class VisualizerTrack:
    """
    What is known of the whole item a player plays, to look ahead with.

    It takes the place of the one before. Anything that is not known is None. A curve runs
    over the whole item in steps of equal length, with a value from 0 to 255 for each.

    :param start_us: The moment the start of the item is heard, or would have been, in
        microseconds of ``time.monotonic()``. A live stream has no start.
    :param duration: How long the item takes at the speed it is played, in seconds.
    :param bpm: The tempo in beats per minute.
    :param beats_per_bar: The number of beats in a bar.
    :param key: The key, such as "F#".
    :param mode: Whether that key is "major" or "minor".
    :param energy: How loud the music is. The loudest step is 255.
    :param bass: How loud the part below 120 Hz is, on the scale of energy.
    :param vocals: How likely it is that there are vocals.
    """

    start_us: int | None = None
    duration: float | None = None
    bpm: float | None = None
    beats_per_bar: int | None = None
    key: str | None = None
    mode: str | None = None
    energy: bytes | None = None
    bass: bytes | None = None
    vocals: bytes | None = None


type VisualizerMessage = VisualizerFrame | VisualizerReset | VisualizerColors | VisualizerTrack
