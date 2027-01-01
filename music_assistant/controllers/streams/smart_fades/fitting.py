"""Smart Fades - Fitted crossfade: where a crossfade starts for the music to go on."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from music_assistant.controllers.streams.smart_fades.levels import (
    DROP_DB,
    SILENCE_DB,
    UNHEARD_DB,
    last_above,
    measure_levels,
    usual_level,
)

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt
    from music_assistant_models.media_items import AudioFormat

# A track has ended once it stays this far below its usual level
ENDED_DB = 17.0
# The mix is a lull while it is this far below the usual level of the tracks
LULL_DB = 12.0
# A longer lull than this is heard as the music falling away
MAX_LULL_SECONDS = 3.0
# A crossfade that starts earlier does so until this little is left of the lull
KEPT_LULL_SECONDS = 1.5
# An earlier start is looked for in these steps, and has to save this much of the lull
STEP_SECONDS = 0.5
# How much longer a crossfade that starts earlier gets, before it ends earlier as well
MAX_EXTRA_SECONDS = 4.0
# The most of an outro that is left out, as far as it is heard
MAX_SKIPPED_SECONDS = 12.0
# How long after the crossfade a quiet start of the incoming track still adds to the lull
ARRIVAL_SECONDS = 4.0

# levels are weighed over half a second and compared 20 times per second
_WEIGHED_HOPS = 50
_HOPS_PER_STEP = 5


class TrackPart(NamedTuple):
    """The audio of a part of a track."""

    pcm: bytes
    pcm_format: AudioFormat
    # loudness in LUFS of the whole track, as loud as it is in this audio, if known
    loudness: float | None


def fit_crossfade(
    tail: TrackPart,
    head: TrackPart | None,
    duration: float,
    longest: float,
    vocal_end: float = 0.0,
) -> tuple[float, float]:
    """
    Return where a crossfade starts and ends, in seconds of the tail of the outgoing track.

    That is where the outgoing track ends, unless the music would fall away there. Then the
    crossfade starts as much earlier as it takes, but it does not fade the outgoing track out
    while that still plays at its usual level. A silent tail has no crossfade: both are zero.

    This is blocking work for a thread.

    :param tail: The tail of the outgoing track.
    :param head: The start of the incoming track, as much as is there. Beyond it, the
        incoming track counts as playing at its usual level.
    :param duration: Seconds a crossfade takes that does not start earlier.
    :param longest: The most seconds of the incoming track a crossfade can take.
    :param vocal_end: Second of the tail before which the crossfade does not end, if known.
    """
    import numpy as np  # noqa: PLC0415

    levels, hop_seconds = measure_levels(tail.pcm, tail.pcm_format)
    usual = usual_level(levels, None)
    if usual is None:
        return 0.0, 0.0
    if tail.loudness is not None:
        # the whole tail can be a quiet outro
        usual = max(usual, tail.loudness)
    drop, ended, unheard = (
        last_above(levels, max(SILENCE_DB, usual - below)) * hop_seconds
        for below in (DROP_DB, ENDED_DB, UNHEARD_DB)
    )
    earliest_end = max(vocal_end, unheard - MAX_SKIPPED_SECONDS)
    end = max(ended, earliest_end)
    outgoing = _weigh(levels, usual)
    incoming = np.empty(0)
    if head is not None:
        levels, _ = measure_levels(head.pcm, head.pcm_format)
        usual = head.loudness if head.loudness is not None else usual_level(levels, None)
        # a track of an unknown level that starts in silence can not be told to be quiet
        if usual is not None:
            incoming = _weigh(levels, usual)
    step_seconds = hop_seconds * _HOPS_PER_STEP
    return _find_start(outgoing, incoming, step_seconds, drop, earliest_end, end, duration, longest)


def _weigh(levels: npt.NDArray[np.float64], usual: float) -> npt.NDArray[np.float64]:
    """Return the power of a part of a track for every step, relative to that of its usual level."""
    import numpy as np  # noqa: PLC0415

    power = 10.0 ** ((levels - usual) / 10.0)
    weighed = np.convolve(power, np.full(_WEIGHED_HOPS, 1 / _WEIGHED_HOPS))
    # the half a second around every step
    return weighed[_WEIGHED_HOPS // 2 :][: len(power)][::_HOPS_PER_STEP]


def _find_start(
    outgoing: npt.NDArray[np.float64],
    incoming: npt.NDArray[np.float64],
    step_seconds: float,
    drop: float,
    earliest_end: float,
    end: float,
    duration: float,
    longest: float,
) -> tuple[float, float]:
    """
    Return the crossfade closest to the end of the outgoing track that leaves no lull.

    :param outgoing: Relative power of the outgoing tail, for every step.
    :param incoming: Relative power of the incoming start, for every step.
    :param step_seconds: Seconds of a step.
    :param drop: Second of the tail after which the outgoing track stays below its usual level.
    :param earliest_end: Second of the tail before which the crossfade does not end.
    :param end: Second of the tail at which the outgoing track ends.
    :param duration: Seconds a crossfade takes that does not start earlier.
    :param longest: The most seconds of the incoming track a crossfade can take.
    """
    start = max(0.0, end - min(duration, longest))
    longest = min(duration + MAX_EXTRA_SECONDS, longest)
    found = start, end
    lull = _measure_lull(outgoing, incoming, step_seconds, drop, *found)
    if lull <= MAX_LULL_SECONDS:
        return found
    while lull > KEPT_LULL_SECONDS and start > 0:
        start = max(0.0, start - STEP_SECONDS)
        fade_end = min(end, start + longest)
        # a fade that ends earlier has at least half of it after the drop
        if fade_end < end and (fade_end < earliest_end or drop > (start + fade_end) / 2):
            break
        left = _measure_lull(outgoing, incoming, step_seconds, drop, start, fade_end)
        if left <= lull - STEP_SECONDS:
            found, lull = (start, fade_end), left
    return found


def _measure_lull(
    outgoing: npt.NDArray[np.float64],
    incoming: npt.NDArray[np.float64],
    step_seconds: float,
    drop: float,
    start: float,
    end: float,
) -> float:
    """Return how many seconds of a crossfade, and of what surrounds it, are a lull."""
    import numpy as np  # noqa: PLC0415

    times = np.arange(min(drop, start), end + ARRIVAL_SECONDS, step_seconds)
    progress = np.clip((times - start) / max(end - start, step_seconds), 0.0, 1.0) * np.pi / 2
    # past its end the outgoing track is silent, and what is not there yet of the incoming is heard
    at_tail = np.minimum((times / step_seconds).astype(int), len(outgoing))
    at_head = np.clip(((times - start) / step_seconds).astype(int), 0, len(incoming))
    mix = np.append(outgoing, 0.0)[at_tail] * np.cos(progress) ** 2
    mix += np.append(incoming, 1.0)[at_head] * np.sin(progress) ** 2
    return float(np.count_nonzero(mix < 10 ** (-LULL_DB / 10))) * step_seconds
