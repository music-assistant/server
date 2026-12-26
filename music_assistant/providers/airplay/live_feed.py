"""Feed the members of an AirPlay session a live source at the times the source gives."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final
from uuid import UUID

from music_assistant.helpers.live_timeline import DriftResampler, LiveTimeline

from .constants import AIRPLAY_LIVE_LEAD_BUFFERED_MS, AIRPLAY_LIVE_LEAD_MS
from .helpers import cli_clock_time

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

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


class LiveFeed:
    """Plays a live source on an AirPlay session at the times the source wants it heard."""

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
        self._session = session
        self._source_session = source_session
        self._provider = provider
        self._clock = session.mass.timeline_clock
        self._rate = session.pcm_format.sample_rate
        self._channels = session.pcm_format.channels
        self._frame_size = self._channels * _SAMPLE_SIZE
        self._timing: LiveTiming | None = None
        self._timeline = LiveTimeline(self._rate)
        self._resampler = DriftResampler(self._rate)
        # frames of the source read so far
        self._position = 0
        # when the audio of the source that was fed last ends
        self._end_us = 0.0
        self._logged_at = 0.0

    async def stream(self, source: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        """
        Yield the source as one stream without gaps, from the start of the session's timeline.

        While the source has nothing to play the stream goes on in silence.

        :param source: The audio of the source.
        """
        audio = asyncio.create_task(self._read(source))
        started = asyncio.create_task(self._session.timeline_started.wait())
        flushed: asyncio.Task[int] | None = None
        try:
            await asyncio.wait({audio, started}, return_when=asyncio.FIRST_COMPLETED)
            if audio.done():
                # a source that refuses to play ends the start
                audio.result()
            await started
            while True:
                spare = self._session.fed_until - cli_clock_time(self._clock) - self._lead
                await asyncio.wait(
                    {audio, flushed} if flushed else {audio},
                    timeout=max(0, spare),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if flushed and flushed.done():
                    flushed = self._watch_flush(flushed.result())
                    await self._drop_unheard()
                elif audio.done():
                    if (chunk := audio.result()) is None:
                        return
                    audio = asyncio.create_task(self._read(source))
                    placed = self._place(chunk)
                    if flushed is None and self._timing:
                        flushed = self._watch_flush(self._timing.epoch)
                    if placed:
                        yield placed
                else:
                    yield self._silence(self._rate * _SILENCE_MS // 1000)
        finally:
            tasks = [task for task in (audio, started, flushed) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await source.aclose()

    @property
    def _lead(self) -> float:
        """Return how many seconds ahead of what is heard the members have to be fed."""
        leads_ms = [AIRPLAY_LIVE_LEAD_MS]
        for player in self._session.sync_clients:
            buffered = player.stream and player.stream.buffered_route
            lead_ms = AIRPLAY_LIVE_LEAD_BUFFERED_MS if buffered else AIRPLAY_LIVE_LEAD_MS
            # a player that is commanded to play earlier than the group needs its audio earlier
            leads_ms.append(lead_ms - player.sync_offset_ms)
        return max(leads_ms) / 1000

    @property
    def _delay(self) -> float:
        """Return how many seconds late the source plays, so the members get it in time."""
        if self._timing is None or self._timing.max_lead is None:
            return 0.0
        return max(0.0, self._lead + _SOURCE_MARGIN_S - self._timing.max_lead)

    async def _read(self, source: AsyncGenerator[bytes]) -> bytes | None:
        return await anext(source, None)

    def _watch_flush(self, epoch: int) -> asyncio.Task[int]:
        assert self._timing
        return asyncio.create_task(self._timing.wait_for_new_epoch(epoch))

    async def _drop_unheard(self) -> None:
        """Take back what the source flushed, if any of its audio is still to be heard."""
        session = self._session
        if self._end_us <= cli_clock_time(self._clock) * 1e6 or not session.sync_clients:
            return
        self._end_us = 0.0
        players = [member.owner or member for member in session.sync_clients]
        leader = next((player for player in players if not player.synced_to), players[0])
        resync = session.mass.create_task(
            leader.resync_live_source(lambda: session.media.elapsed_time or 0)
        )
        # not awaited itself: a re-sync that fails stops the player, which cancels this feed
        await asyncio.wait({resync})

    def _place(self, chunk: bytes) -> bytes:
        """Return what of a chunk still plays, behind the silence up to its play time."""
        if self._timing is None and (details := self._source_session.streamdetails):
            self._timing = self._provider.get_audio_source_timing(details)
        frames = len(chunk) // self._frame_size
        position = self._position
        self._position += frames
        if self._timing is None:
            return b""
        found = self._timing.play_time(position, frames, self._rate)
        self._timing.prune(self._position, self._rate)
        if found is None:
            # silence the server inserted, or audio the source flushed
            return b""
        skip, play_ns = found
        play_us = (self._clock.from_raw_ns(play_ns) + self._clock.unix_offset_ns) / 1000
        play_us += self._delay * 1e6
        head_us = self._session.fed_until * 1e6
        now = cli_clock_time(self._clock)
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
        audio = chunk[skip * self._frame_size : frames * self._frame_size]
        (audio,) = self._resampler.process(placement.adjust, [(_CHANNEL, audio, self._channels)])
        start_us = head_us + gap * 1e6 / self._rate
        frames_out = len(audio) // self._frame_size
        self._timeline.committed(placement, round(start_us), frames - skip, frames_out)
        self._end_us = start_us + frames_out * 1e6 / self._rate
        if now - self._logged_at >= _LOG_INTERVAL_S:
            self._session.prov.logger.debug("Live source timeline: %s", self._timeline.summary())
            self._logged_at = now
        return self._silence(gap) + audio

    def _silence(self, frames: int) -> bytes:
        return bytes(frames * self._frame_size)
