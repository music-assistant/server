"""Place a live source on a player's timeline at the times the source wants it played."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
import soxr

if TYPE_CHECKING:
    from uuid import UUID

    import numpy.typing as npt

# beyond this the source's play times broke (seek, pause, dropout) instead of drifting
MAX_DEVIATION_US = 20_000
# under one cent of pitch, and far more than the skew between two real clocks
MAX_ADJUST = 500e-6
# AirPlay play times jitter by up to ~2 ms, so the loop acts on a smoothed deviation
_SMOOTHING_S = 2.0
# settling time of the critically damped drift loop; slow enough to stay inaudible
_LOOP_TIME_CONSTANT_S = 25.0
# the player's stream moved a continuing commit later, as aiosendspin does when audio comes
# too late for the players' minimum buffer
_REBASE_US = 1_000
# audio that would end sooner than this from now can't reach the players in time
MIN_LEAD_US = 50_000
# lead kept beyond the stream's floor, so the source's jitter doesn't get the audio moved again
_FLOOR_MARGIN_US = 20_000
# lead beyond the floor at which the latency is won back: a win back is an audible cut, so a
# lead that jitters by up to 20 ms must not have the audio moved and won back over and over
_WIN_BACK_MARGIN_US = 40_000
# how long the lead has to be that much beyond the floor first, as audio that comes in blocks
# has a lead that goes up and down by the length of a block
_WIN_BACK_AFTER_US = 1_000_000


@dataclass(frozen=True, slots=True)
class Placement:
    """Where a chunk goes on the timeline."""

    # leading frames that repeat audio already committed
    skip_frames: int
    # explicit start for a new anchor; None continues the committed timeline
    play_start_us: int | None
    # fraction of extra output per input frame to resample the chunk with
    adjust: float
    generation: int
    # when the chunk was placed, to learn the stream's floor from where it moves a commit to
    placed_at_us: int
    # placed at a play time, not just after the audio before it
    timed: bool = True


class LiveTimeline:
    """
    Keep one continuous timeline that follows the play times of a live source.

    Play times anchor the timeline and reveal breaks in it. Drift between the source's clock
    and the timeline is absorbed by resampling at the ratio each placement carries, never by
    cutting the audio.

    A stream can move audio that comes with less lead than its players' buffer needs, as the
    one of Sendspin does. The audio then plays that much later than the source asks (the
    latency), until the source's lead grows enough to win it back.
    """

    def __init__(self, sample_rate: int) -> None:
        """
        Initialize the timeline.

        :param sample_rate: Sample rate of the audio placed on the timeline.
        """
        self.sample_rate = sample_rate
        self.anchors = 0
        self.skipped_frames = 0
        self.late_frames = 0
        self.rebases = 0
        # how much later than the source asks the audio plays, so the players get their buffer
        self.latency_us = 0
        # lead the stream needs from now on (the players' buffer), learned when it moves a commit
        self._floor_us: int | None = None
        # lead the players ask for, which the floor follows when their group changes
        self._players_lead_us = 0
        # since when the source's lead is enough to win the latency back, None while it is not
        self._spare_since_us: int | None = None
        # the source's lead grew, so the audio that plays too late is being skipped
        self._winning_back = False
        self._generation = 0
        self._end_us: float | None = None
        # input frames fed to the resampler that it has not put out yet
        self._held_frames = 0.0
        self._adjust = 0.0
        self._deviation_us = 0.0
        # the source's clock skew, learned by the loop; it survives resets like the clocks do
        self._skew = 0.0

    def set_players_lead(self, lead_us: int) -> None:
        """
        Tell how far ahead the players of the group ask to get their audio now.

        :param lead_us: The longest lead any of them asks for.
        """
        if self._floor_us is not None:
            self._floor_us += lead_us - self._players_lead_us
        self._players_lead_us = lead_us

    def place(self, play_us: float, frames: int, now_us: int) -> Placement | None:
        """
        Decide where a chunk goes, or return None when it can no longer play in time.

        :param play_us: Time at which the source wants the chunk's first frame played.
        :param frames: Number of frames in the chunk.
        :param now_us: Current time on the timeline's clock.
        """
        rate = self.sample_rate
        earliest_end_us = now_us + MIN_LEAD_US
        if self._floor_us is not None:
            # how far the source's lead falls short of what the players' buffer needs
            short_us = now_us + self._floor_us - play_us
            if self._end_us is None:
                # nothing committed holds a new anchor back: take only the latency it needs
                self.latency_us = round(short_us) + _FLOOR_MARGIN_US if short_us > 0 else 0
                self._spare_since_us = None
            elif not self.latency_us or -short_us < _WIN_BACK_MARGIN_US:
                self._spare_since_us = None
            elif self._spare_since_us is None:
                self._spare_since_us = now_us
            elif now_us - self._spare_since_us >= _WIN_BACK_AFTER_US:
                # the audio that now plays too late is skipped below, in one cut
                self.latency_us = 0
                self._winning_back = True
        play_us += self.latency_us
        if self._end_us is not None:
            deviation_us = play_us - self._held_frames * 1e6 / rate - self._end_us
            # steering away what was won back would take up to half a minute, with the players
            # of one source each on a time of their own
            max_late_us = 0 if self._winning_back else MAX_DEVIATION_US
            if -max_late_us <= deviation_us <= MAX_DEVIATION_US:
                self._winning_back = False
                if self._end_us + frames * 1e6 / rate < earliest_end_us:
                    self._late(frames)
                    return None
                self._steer(deviation_us, frames)
                return Placement(0, None, self._adjust, self._generation, now_us)
            if deviation_us < 0:
                skip = min(frames, math.ceil(-deviation_us * rate / 1e6))
                if self._end_us + (frames - skip) * 1e6 / rate < earliest_end_us:
                    self._late(frames)
                    return None
                self.skipped_frames += skip
                # a chunk skipped whole leaves the rest to the next one
                self._winning_back &= skip == frames
                return Placement(skip, None, self._adjust, self._generation, now_us)
        if play_us + frames * 1e6 / rate < earliest_end_us:
            self._late(frames)
            return None
        self.anchors += 1
        self._winning_back = False
        self._deviation_us = 0.0
        self._adjust = self._clamp(self._skew)
        return Placement(0, round(play_us), self._adjust, self._generation, now_us)

    def append(self, now_us: int) -> Placement:
        """
        Place a chunk right after the last one, whenever the source wants it played.

        :param now_us: Current time on the timeline's clock.
        """
        return Placement(0, None, self._adjust, self._generation, now_us, timed=False)

    def committed(
        self, placement: Placement, start_us: int, frames_in: int, frames_out: int
    ) -> None:
        """
        Record a commit made for a placement.

        :param placement: Placement the commit was made for.
        :param start_us: Start time the commit returned.
        :param frames_in: Frames of the chunk fed to the resampler.
        :param frames_out: Frames the resampler put out and that were committed.
        """
        if placement.generation != self._generation:
            # reset while the commit was in flight
            return
        if placement.play_start_us is not None:
            self._held_frames = 0.0
        elif self._end_us is not None and (moved_us := start_us - self._end_us) > _REBASE_US:
            if placement.timed:
                # keep the delay until the source's lead grows: skipping audio to win it back
                # now would only get it moved again
                self.latency_us += round(moved_us)
            self.rebases += 1
            # aiosendspin moves a late commit to exactly its floor from now
            self._floor_us = start_us - placement.placed_at_us
        self._held_frames += frames_in - frames_out / (1 + placement.adjust)
        self._end_us = start_us + frames_out * 1e6 / self.sample_rate

    def reset(self) -> None:
        """Forget the timeline, so the next chunk anchors anew."""
        self._generation += 1
        self._end_us = None

    def summary(self) -> str:
        """Return a report of the timeline since the last summary, and start a new one."""
        rate = self.sample_rate
        text = (
            f"resample {self._adjust * 1e6:+.0f} ppm, deviation {self._deviation_us / 1e3:+.2f} ms,"
            f" anchors {self.anchors}, skipped {self.skipped_frames * 1000 // rate} ms,"
            f" late {self.late_frames * 1000 // rate} ms, rebases {self.rebases},"
            f" latency {self.latency_us / 1e3:.1f} ms"
        )
        self.anchors = self.skipped_frames = self.late_frames = self.rebases = 0
        return text

    def _steer(self, deviation_us: float, frames: int) -> None:
        dt = frames / self.sample_rate
        self._deviation_us += (deviation_us - self._deviation_us) * min(1.0, dt / _SMOOTHING_S)
        error = self._deviation_us / 1e6
        skew = self._skew + error * dt / _LOOP_TIME_CONSTANT_S**2
        raw = 2 * error / _LOOP_TIME_CONSTANT_S + skew
        if abs(raw) < MAX_ADJUST:
            # learning the skew while saturated would overshoot once the error is gone
            self._skew = skew
        self._adjust = self._clamp(raw)

    def _late(self, frames: int) -> None:
        self.late_frames += frames
        self._end_us = None

    @staticmethod
    def _clamp(adjust: float) -> float:
        return max(-MAX_ADJUST, min(MAX_ADJUST, adjust))


class DriftResampler:
    """Resample the channels of one stream in lock-step, at a ratio close to one."""

    def __init__(self, sample_rate: int) -> None:
        """
        Initialize the resampler.

        :param sample_rate: Sample rate of the float32 PCM in and out.
        """
        self.sample_rate = sample_rate
        self._streams: dict[UUID, soxr.ResampleStream] = {}
        # input frames each stream holds back
        self._held: dict[UUID, float] = {}

    def process(self, adjust: float, chunks: list[tuple[UUID, bytes, int]]) -> list[bytes]:
        """
        Resample one chunk of each channel, the first being the reference.

        :param adjust: Fraction of extra output per input frame.
        :param chunks: Channel id, interleaved float32 PCM and its audio channel count, of each
            channel.
        """
        rate = self.sample_rate
        reference_held = round(self._held.get(chunks[0][0], 0.0))
        out: list[bytes] = []
        for channel_id, pcm, audio_channels in chunks:
            stream = self._streams.get(channel_id)
            joining = stream is None
            if stream is None:
                stream = self._streams[channel_id] = soxr.ResampleStream(
                    rate * (1 + MAX_ADJUST), rate, audio_channels, dtype="float32", vr=True
                )
                self._held[channel_id] = 0.0
            stream.set_io_ratio(rate * (1 - adjust), rate)
            if joining and out:
                # a channel joining late starts as far behind as the reference, so its
                # frames line up with the reference's
                silence = np.zeros((reference_held, audio_channels), np.float32)
                self._feed(channel_id, stream, silence, adjust)
            # aiosendspin times each channel by its own frames, so a frame of rounding
            # between them needs no trimming
            frames = np.frombuffer(pcm, dtype=np.float32).reshape(-1, audio_channels)
            out.append(self._feed(channel_id, stream, frames, adjust))
        return out

    def held_frames(self, channel_id: UUID) -> float:
        """
        Return how many input frames of a channel are held back, to be put out with the next.

        :param channel_id: The id of the channel.
        """
        return self._held.get(channel_id, 0.0)

    def reset(self) -> None:
        """Drop the audio held back, for a new anchor."""
        self._streams.clear()
        self._held.clear()

    def _feed(
        self,
        channel_id: UUID,
        stream: soxr.ResampleStream,
        frames: npt.NDArray[np.float32],
        adjust: float,
    ) -> bytes:
        resampled = stream.resample_chunk(frames)
        self._held[channel_id] += len(frames) - len(resampled) / (1 + adjust)
        return np.ascontiguousarray(resampled).tobytes()
