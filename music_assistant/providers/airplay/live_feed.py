"""Feed the members of an AirPlay session a live source as one stream without gaps."""

from __future__ import annotations

import asyncio
import math
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar, Final
from uuid import UUID

from music_assistant.helpers.live_timeline import MAX_ADJUST, DriftResampler, LiveTimeline

from .constants import (
    AIRPLAY_LIVE_LEAD_BUFFERED_MS,
    AIRPLAY_LIVE_LEAD_MS,
    AIRPLAY_LIVE_MIN_RESERVE_BUFFERED_MS,
    AIRPLAY_LIVE_MIN_RESERVE_MS,
    AIRPLAY_LIVE_SOLO_LEAD_MS,
)
from .helpers import cli_clock_time

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession
    from music_assistant.helpers.live_timing import LiveTiming
    from music_assistant.models.media_capabilities import AudioSourceMixin

    from .stream_session import AirPlayStreamSession

# the resampler takes float32 samples, the format a session plays live sources in
_SAMPLE_SIZE: Final[int] = 4
_SILENCE_MS: Final[int] = 50
# the members carry one channel, so its id has no meaning
_CHANNEL: Final[UUID] = UUID(int=0)
# further than this from where the source's own audio ended, something else moved the timeline:
# silence, a restart, or a member that ran dry
_MOVED_US: Final[int] = 1_000
# audio of the source is under way to the feed for up to 0.2 s, and silence goes out 0.05 s at a
# time, so a source has to be this much earlier than the lead of the members
_SOURCE_MARGIN_S: Final[float] = 0.25
_LOG_INTERVAL_S: Final[float] = 60.0
# ffmpeg hands audio on in blocks of up to 93 ms, so the reserve is that much over the lead at times
_BLOCK_S: Final[float] = 0.1
# a lead that grows by this much is taken at once, as the resampler would need minutes for it
_LEAD_STEP_S: Final[float] = 0.15
# how often the reserve is steered, and the time it takes to get most of the way back to the lead
_STEER_INTERVAL_S: Final[float] = 10.0
_STEER_TIME_S: Final[float] = 60.0


class LiveFeed(ABC):
    """Plays a live source on an AirPlay session as one stream without gaps."""

    # whether the source tells when its audio is due
    timed: ClassVar[bool]

    def __init__(self, session: AirPlayStreamSession) -> None:
        """
        Initialize the feed.

        :param session: The session whose members play the source, in float32 PCM.
        """
        self._session = session
        self._clock = session.mass.timeline_clock
        self._rate = session.pcm_format.sample_rate
        self._channels = session.pcm_format.channels
        self._frame_size = self._channels * _SAMPLE_SIZE
        self._resampler = DriftResampler(self._rate)
        # is set once the source handed over its first audio
        self.opened = asyncio.Event()
        # when the audio of the source that was fed last ends
        self._end_us = 0.0
        # is done once the source took back what it sent, None for a source that never does
        self._flushed: asyncio.Task[int] | None = None
        self._logged_at = 0.0

    async def stream(self, source: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        """
        Yield the source as one stream without gaps, from the start of the session's timeline.

        While the source has nothing to play the stream goes on in silence.

        :param source: The audio of the source.
        """
        started = asyncio.create_task(self._session.timeline_started.wait())
        audio: asyncio.Task[bytes | None] | None = None
        try:
            await self._wait_to_open()
            audio = asyncio.create_task(self._read(source))
            await asyncio.wait({audio, started}, return_when=asyncio.FIRST_COMPLETED)
            if audio.done():
                # a source that refuses to play ends the start
                audio.result()
            await started
            while True:
                spare = self._session.fed_until - self._now - self._min_reserve
                await asyncio.wait(
                    {audio, self._flushed} if self._flushed else {audio},
                    timeout=max(0, spare),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if self._flushed and self._flushed.done():
                    await self._drop_unheard()
                elif audio.done():
                    if (chunk := audio.result()) is None:
                        return
                    self.opened.set()
                    audio = asyncio.create_task(self._read(source))
                    if placed := self._place(chunk):
                        yield placed
                else:
                    yield self._silence(self._rate * _SILENCE_MS // 1000)
        finally:
            tasks = [task for task in (audio, started, self._flushed) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await source.aclose()

    @property
    def _now(self) -> float:
        return cli_clock_time(self._clock)

    @property
    @abstractmethod
    def _min_reserve(self) -> float:
        """Return how many seconds ahead of what is heard the members are fed at least."""

    @abstractmethod
    def _place(self, chunk: bytes) -> bytes:
        """Return what of a chunk of the source plays next, behind the silence before it."""

    async def _wait_to_open(self) -> None:  # noqa: B027
        """Wait for the moment to open the source, which is at once if its audio can wait."""

    async def _drop_unheard(self) -> None:  # noqa: B027
        """Take back what the source flushed, if any of its audio is still to be heard."""

    async def _read(self, source: AsyncGenerator[bytes]) -> bytes | None:
        return await anext(source, None)

    def _reserve(self, lead_ms: int, buffered_lead_ms: int) -> float:
        """
        Return how many seconds ahead of what is heard gives each member the lead it needs.

        :param lead_ms: The lead of a member, and the least for all of them.
        :param buffered_lead_ms: The lead of a member that streams buffered.
        """
        leads_ms = [lead_ms]
        for player in self._session.sync_clients:
            buffered = player.stream and player.stream.buffered_route
            # a player that is commanded to play earlier than the group needs its audio earlier
            leads_ms.append((buffered_lead_ms if buffered else lead_ms) - player.sync_offset_ms)
        return max(leads_ms) / 1000

    def _resample(self, audio: bytes, adjust: float) -> bytes:
        (audio,) = self._resampler.process(adjust, [(_CHANNEL, audio, self._channels)])
        return audio

    def _silence(self, frames: int) -> bytes:
        return bytes(frames * self._frame_size)

    def _log(self, now: float, get_state: Callable[[], str]) -> None:
        if now - self._logged_at >= _LOG_INTERVAL_S:
            self._session.prov.logger.debug("Live source timeline: %s", get_state())
            self._logged_at = now


class TimedLiveFeed(LiveFeed):
    """Plays a live source at the times the source wants it heard."""

    timed = True

    def __init__(
        self,
        session: AirPlayStreamSession,
        source_session: AudioSourceSession,
        provider: AudioSourceMixin,
    ) -> None:
        """
        Initialize the feed.

        :param session: The session whose members play the source, in float32 PCM.
        :param source_session: The live source.
        :param provider: The provider of the source, which gives its play times.
        """
        super().__init__(session)
        self._source_session = source_session
        self._provider = provider
        self._timing: LiveTiming | None = None
        self._timeline = LiveTimeline(self._rate)
        # frames of the source read so far
        self._position = 0

    @property
    def _min_reserve(self) -> float:
        return self._reserve(AIRPLAY_LIVE_LEAD_MS, AIRPLAY_LIVE_LEAD_BUFFERED_MS)

    @property
    def _delay(self) -> float:
        """Return how many seconds late the source plays, so the members get it in time."""
        if self._timing is None or self._timing.max_lead is None:
            return 0.0
        return max(0.0, self._min_reserve + _SOURCE_MARGIN_S - self._timing.max_lead)

    def _place(self, chunk: bytes) -> bytes:
        if self._timing is None and (details := self._source_session.streamdetails):
            self._timing = self._provider.get_audio_source_timing(details)
        frames = len(chunk) // self._frame_size
        position = self._position
        self._position += frames
        if self._timing is None:
            return b""
        if self._flushed is None:
            self._watch_flush(self._timing.epoch)
        found = self._timing.play_time(position, frames, self._rate)
        self._timing.prune(self._position, self._rate)
        if found is None:
            # silence the server inserted, or audio the source flushed
            return b""
        skip, play_ns = found
        play_us = (self._clock.from_raw_ns(play_ns) + self._clock.unix_offset_ns) / 1000
        play_us += self._delay * 1e6
        head_us = self._session.fed_until * 1e6
        now = self._now
        if abs(head_us - self._end_us) > _MOVED_US:
            self._timeline.reset()
        if (placement := self._timeline.place(play_us, frames - skip, int(now * 1e6))) is None:
            return b""
        skip += placement.skip_frames
        gap = 0
        if placement.play_start_us is not None:
            self._resampler.reset()
            gap = round((placement.play_start_us - head_us) * self._rate / 1e6)
            skip -= min(0, gap)
            gap = max(0, gap)
        if skip >= frames:
            return b""
        audio = self._resample(
            chunk[skip * self._frame_size : frames * self._frame_size], placement.adjust
        )
        start_us = head_us + gap * 1e6 / self._rate
        frames_out = len(audio) // self._frame_size
        self._timeline.committed(placement, round(start_us), frames - skip, frames_out)
        self._end_us = start_us + frames_out * 1e6 / self._rate
        self._log(now, self._timeline.summary)
        return self._silence(gap) + audio

    async def _drop_unheard(self) -> None:
        assert self._flushed
        self._watch_flush(self._flushed.result())
        session = self._session
        if self._end_us <= self._now * 1e6 or not session.sync_clients:
            return
        self._end_us = 0.0
        players = [member.owner or member for member in session.sync_clients]
        leader = next((player for player in players if not player.synced_to), players[0])
        resync = session.mass.create_task(
            leader.resync_live_source(lambda: session.media.elapsed_time or 0)
        )
        # not awaited itself: a re-sync that fails stops the player, which cancels this feed
        await asyncio.wait({resync})

    def _watch_flush(self, epoch: int) -> None:
        assert self._timing
        self._flushed = asyncio.create_task(self._timing.wait_for_new_epoch(epoch))


class UntimedLiveFeed(LiveFeed):
    """Plays a live source as it comes in, each part of it the same short time after it came."""

    timed = False

    def __init__(self, session: AirPlayStreamSession) -> None:
        """
        Initialize the feed.

        :param session: The session whose members play the source, in float32 PCM.
        """
        super().__init__(session)
        self._last_lead = 0.0
        # the least the reserve was over the lead since it was steered last
        self._least_over = math.inf
        self._steer_at = 0.0
        self._adjust = 0.0

    @property
    def _min_reserve(self) -> float:
        return self._reserve(AIRPLAY_LIVE_MIN_RESERVE_MS, AIRPLAY_LIVE_MIN_RESERVE_BUFFERED_MS)

    @property
    def _lead(self) -> float:
        """Return how many seconds after it came in the audio is to be heard."""
        members = self._session.sync_clients
        lead_ms = AIRPLAY_LIVE_SOLO_LEAD_MS if len(members) == 1 else AIRPLAY_LIVE_LEAD_MS
        depths_ms = [
            player.stream.queue_depth_ms - player.sync_offset_ms
            for player in members
            # a member left to the default of its route has no depth of its own
            if player.stream and player.stream.queue_depth_ms
        ]
        return max(
            self._reserve(lead_ms, AIRPLAY_LIVE_LEAD_BUFFERED_MS),
            max(depths_ms, default=0) / 1000,
        )

    def _place(self, chunk: bytes) -> bytes:
        now = self._now
        head = self._session.fed_until
        lead = self._lead
        reserve = head + self._resampler.held_frames(_CHANNEL) / self._rate - now
        over = reserve - lead
        gap = 0
        if (
            head * 1e6 - self._end_us > _MOVED_US
            or reserve < self._min_reserve
            or lead - self._last_lead > _LEAD_STEP_S
        ):
            # the start, or the source fell short: silence brings the reserve back to the lead
            gap = max(0, round(-over * self._rate))
            over = max(0.0, over)
        self._last_lead = lead
        if chunk.strip(b"\0"):
            self._steer(now, over)
        else:
            # silence, as the server inserts it for a source that is quiet, is no loss
            excess = over + len(chunk) / self._frame_size / self._rate - _BLOCK_S
            chunk = chunk[max(0, round(excess * self._rate)) * self._frame_size :]
        audio = self._resample(chunk, self._adjust) if chunk else b""
        self._end_us = (head + (gap + len(audio) // self._frame_size) / self._rate) * 1e6
        self._log(
            now,
            lambda: (
                f"resample {self._adjust * 1e6:+.0f} ppm,"
                f" reserve {reserve * 1000:.0f} of {lead * 1000:.0f} ms"
            ),
        )
        return self._silence(gap) + audio

    async def _wait_to_open(self) -> None:
        await self._session.timeline_started.wait()
        # what the source gives sooner would be heard later than the lead
        await asyncio.sleep(self._session.fed_until - self._now - self._lead)

    def _steer(self, now: float, over: float) -> None:
        """
        Set the speed that brings the reserve back to the lead.

        :param now: The current time on the clock of the session.
        :param over: How many seconds the reserve is over the lead now.
        """
        # the least of it, as the audio comes in blocks and with the jitter of its sender
        self._least_over = min(self._least_over, over)
        if now >= self._steer_at:
            self._adjust = max(-MAX_ADJUST, min(MAX_ADJUST, -self._least_over / _STEER_TIME_S))
            self._least_over = math.inf
            self._steer_at = now + _STEER_INTERVAL_S
