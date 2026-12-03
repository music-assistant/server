"""Loudness Analysis provider - measures EBU R128 integrated loudness via FFmpeg ebur128."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, MediaType, VolumeNormalizationMode

from music_assistant.constants import LOUDNESS_MEASUREMENT_MIN_LUFS
from music_assistant.controllers.streams.audio_analysis import PROVIDER_LOUDNESS_DOMAIN
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.ffmpeg import FFMpeg
from music_assistant.helpers.tags import write_replaygain_track_gain
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant

MAX_DURATION_SECONDS = 600
MIN_DURATION_SECONDS = 10

# The ebur128 process consumes PCM the server decoded itself, so its death is an
# infrastructure fault, not a track property: record it with a retry horizon.
DECODE_FAILURE_RETRY_DELAY = timedelta(hours=24)

CONF_WRITE_REPLAYGAIN_TAGS = "write_replaygain_tags"

_INTEGRATED_RE = re.compile(r"Integrated loudness:.*?I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", re.DOTALL)
_LRA_RE = re.compile(r"Loudness range:.*?LRA:\s*(-?\d+(?:\.\d+)?)\s*LU", re.DOTALL)
_TRUE_PEAK_RE = re.compile(r"True peak:.*?Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", re.DOTALL)
# a line ebur128 logs per 100 ms of audio: the seconds measured and the loudness so far
_FRAME_MARKER = "TARGET:"
_FRAME_RE = re.compile(r"\bt:\s*(\d+(?:\.\d+)?)\s.*?\bI:\s*(-?\d+(?:\.\d+)?)\s*LUFS")


class RunningLoudness:
    """The loudness of the audio a session has measured so far, read from ebur128's frame log."""

    def __init__(self) -> None:
        """Initialize with nothing measured."""
        # integrated loudness in LUFS and the seconds it covers, once gated audio is measured
        self.value: tuple[float, float] | None = None

    def take_line(self, line: str) -> bool:
        """
        Take a frame line of the ebur128 log, keeping only its latest value.

        :param line: A line of the ffmpeg log.
        :returns: Whether the line was a frame line, which must not be kept or logged.
        """
        if _FRAME_MARKER not in line:
            return False
        if (match := _FRAME_RE.search(line)) is not None:
            loudness = float(match.group(2))
            # ebur128 reports -70 LUFS until it has measured audio above its gate
            if loudness > LOUDNESS_MEASUREMENT_MIN_LUFS:
                self.value = (loudness, float(match.group(1)))
        return True


@dataclass
class LoudnessSessionData:
    """Per-session state for a loudness analysis job."""

    ffmpeg: FFMpeg
    running: RunningLoudness = field(default_factory=RunningLoudness)
    chunks_received: int = 0
    eof_sent: bool = False


class LoudnessAnalysisProvider(AudioAnalysisProvider):
    """Audio analysis provider that measures EBU R128 integrated loudness."""

    analysis_version: int = 2
    # every media type the playback buffer hands to analysis
    media_types = frozenset(
        {MediaType.TRACK, MediaType.RADIO, MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE}
    )

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature],
    ) -> None:
        """Initialize the provider."""
        super().__init__(mass, manifest, config, supported_features)
        self._data: dict[str, LoudnessSessionData] = {}
        # sessions stored at the cap whose stream is still read, with the result once stored
        self._held_tags: dict[str, tuple[StreamDetails, AudioAnalysisData | None]] = {}

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return config entries for this provider."""
        return (
            ConfigEntry(
                key=CONF_WRITE_REPLAYGAIN_TAGS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                required=False,
            ),
        )

    async def process_pcm_chunk(
        self,
        session_id: str,
        pcm_chunk: bytes,
    ) -> None:
        """Feed a PCM chunk to the session's ebur128 ffmpeg process."""
        data = self._data.get(session_id)
        if not data or data.eof_sent:
            return
        if data.ffmpeg.closed:
            # writes to a closed process are dropped silently, so without this the rest of
            # the track streams into nothing and the session ends with no measurement
            raise AudioAnalysisError(
                "audio decoding failed during loudness measurement",
                retry_at=utc() + DECODE_FAILURE_RETRY_DELAY,
            )
        try:
            await data.ffmpeg.write(pcm_chunk)
        except OSError as err:
            # the closed check races with ffmpeg dying mid-write: a broken pipe is the
            # same infrastructure fault and must carry the same retry window
            raise AudioAnalysisError(
                "audio decoding failed during loudness measurement",
                retry_at=utc() + DECODE_FAILURE_RETRY_DELAY,
            ) from err
        data.chunks_received += 1
        if data.chunks_received >= MAX_DURATION_SECONDS:
            # the measurement is complete at the cap: store it now instead of when the
            # stream ends, which for a long item or a station may never come cleanly.
            # The tag waits for the end of the session, as the file is still being read
            if (session := self._sessions.get(session_id)) is not None:
                self._held_tags[session_id] = (session.streamdetails, None)
            await super().finalize(session_id)

    async def finalize(self, session_id: str) -> None:
        """
        Finalize the session and write the ReplayGain tag held back for it.

        :param session_id: The analysis session ID.
        """
        await super().finalize(session_id)
        await self._write_held_tag(session_id)

    def running_loudness(self, session_id: str) -> tuple[float, float] | None:
        """
        Return the loudness of the audio measured so far in a session.

        :param session_id: The analysis session ID.
        :returns: The integrated loudness in LUFS and the seconds of audio it covers, or None.
        """
        data = self._data.get(session_id)
        return data.running.value if data is not None else None

    async def cancel(self, session_id: str) -> None:
        """Cancel an in-progress loudness analysis session and release its decoder."""
        data = self._data.pop(session_id, None)
        if data:
            with contextlib.suppress(OSError):
                await data.ffmpeg.close()
        await super().cancel(session_id)
        # the file may still be read (a seek starts another stream of it): no tag then
        self._held_tags.pop(session_id, None)

    async def post_analysis(
        self,
        streamdetails: StreamDetails,
        analysis: AudioAnalysisData,
    ) -> None:
        """
        Write the ReplayGain track-gain tag back to the source file when configured.

        For a session stored at the cap, the tag is written only once its file was read to the
        end.
        """
        for session_id, (held_streamdetails, _) in self._held_tags.items():
            if held_streamdetails is streamdetails:
                self._held_tags[session_id] = (streamdetails, analysis)
                return
        await self._write_replaygain_tag(streamdetails, analysis)

    async def _write_held_tag(self, session_id: str) -> None:
        """Write the ReplayGain tag held back for a session stored at the cap."""
        streamdetails, analysis = self._held_tags.pop(session_id, (None, None))
        if streamdetails is not None and analysis is not None:
            await self._write_replaygain_tag(streamdetails, analysis)

    async def _write_replaygain_tag(
        self, streamdetails: StreamDetails, analysis: AudioAnalysisData
    ) -> None:
        """Write the ReplayGain track-gain tag of an analysis to the source file when configured."""
        if not isinstance(streamdetails.path, str) or not streamdetails.path:
            return
        if not self.config.get_value(CONF_WRITE_REPLAYGAIN_TAGS):
            return
        if analysis.loudness_integrated is None:
            return
        # ReplayGain 2.0: track_gain_db = -18 - loudness_lufs
        track_gain_db = -18.0 - analysis.loudness_integrated
        ok = await write_replaygain_track_gain(streamdetails.path, track_gain_db)
        if ok:
            self.logger.debug(
                "Wrote ReplayGain tag to %s (gain=%.2f dB)",
                streamdetails.path,
                track_gain_db,
            )

    async def _start_analysis(
        self,
        session_id: str,
        streamdetails: StreamDetails,
        audio_format: AudioFormat,
    ) -> bool:
        """Prepare provider state for a new analysis session."""
        # skip when nothing here normalizes on our side: the player opted out, or the
        # source levelled the audio itself and measuring its output would store that
        # level as the track's own. The nightly background job picks the measurement
        # up if it is ever needed
        if streamdetails.volume_normalization_mode in (
            VolumeNormalizationMode.DISABLED,
            VolumeNormalizationMode.SOURCE,
        ):
            return False
        # a music provider already supplied this track's loudness; measuring it again
        # would be wasted work (the provider value wins during playback anyway)
        provider_loudness = await self.mass.streams.audio_analysis.get_audio_analysis(
            streamdetails.item_id,
            streamdetails.provider,
            media_type=streamdetails.media_type,
            priority=(PROVIDER_LOUDNESS_DOMAIN,),
        )
        if provider_loudness is not None:
            return False
        running = RunningLoudness()
        ffmpeg = FFMpeg(
            audio_input="-",
            input_format=audio_format,
            output_format=audio_format,
            audio_output="NULL",
            filter_params=["ebur128=framelog=info:peak=true"],
            collect_log_history=True,
            loglevel="info",
            log_line_handler=running.take_line,
        )
        await ffmpeg.start()
        self._data[session_id] = LoudnessSessionData(ffmpeg=ffmpeg, running=running)
        return True

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        """Persist the final loudness measurement for the session."""
        data = self._data.pop(session_id, None)
        if not data:
            return None

        await self._send_eof(data)
        try:
            await data.ffmpeg.wait()
        except Exception as err:
            # ffmpeg.wait() can surface process/pipe errors plus anything the ebur128
            # subprocess raises; broad so a failed measurement becomes a recorded,
            # retryable failure rather than crashing finalize.
            self.logger.debug("Loudness analysis ffmpeg failed: %s", err)
            await data.ffmpeg.close()
            raise AudioAnalysisError(
                "audio decoding failed during loudness measurement",
                retry_at=utc() + DECODE_FAILURE_RETRY_DELAY,
            ) from err

        metrics = _parse_ebur128_metrics(data.ffmpeg.log_history)
        await data.ffmpeg.close()

        session = self._sessions.get(session_id)
        if session is None:
            return None

        if data.chunks_received < MIN_DURATION_SECONDS:
            raise AudioAnalysisError("track too short for loudness measurement")

        loudness, loudness_range, true_peak = metrics
        if loudness is None:
            self.logger.debug(
                "Could not determine loudness of %s from buffer analysis",
                session.streamdetails.uri,
            )
            raise AudioAnalysisError(
                "could not measure loudness of this track",
                retry_at=utc() + DECODE_FAILURE_RETRY_DELAY,
            )

        if loudness <= LOUDNESS_MEASUREMENT_MIN_LUFS:
            # ebur128 reports ~-70 LUFS on a near-silent track; below the reliability floor
            # it would cause huge gain corrections, and the reading is deterministic per file.
            raise AudioAnalysisError("track too quiet to measure loudness")

        analysis = AudioAnalysisData(
            loudness_integrated=round(loudness, 2),
            loudness_range=round(loudness_range, 2) if loudness_range is not None else None,
            true_peak=round(true_peak, 2) if true_peak is not None else None,
        )
        # update in-memory streamdetails so a gain chosen for the item from now on uses
        # the measurement
        session.streamdetails.loudness = round(loudness, 2)
        self.logger.debug(
            "Loudness measurement for %s: %s LUFS (LRA=%s LU, peak=%s dBTP)",
            session.streamdetails.uri,
            loudness,
            loudness_range,
            true_peak,
        )
        return analysis

    async def _send_eof(self, data: LoudnessSessionData) -> None:
        """Signal end-of-input to the session's ffmpeg process (idempotent)."""
        if data.eof_sent:
            return
        data.eof_sent = True
        with contextlib.suppress(OSError):
            await data.ffmpeg.write_eof()


def _parse_ebur128_metrics(
    log_lines: Iterable[str],
) -> tuple[float | None, float | None, float | None]:
    """Extract (integrated_loudness, loudness_range, true_peak) from an ebur128 log."""
    log = "\n".join(log_lines)
    integrated = _match_float(_INTEGRATED_RE, log)
    lra = _match_float(_LRA_RE, log)
    true_peak = _match_float(_TRUE_PEAK_RE, log)
    return integrated, lra, true_peak


def _match_float(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.search(text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None
