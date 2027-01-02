"""Smart Fades Mixer - Mixes audio tracks using smart fades."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import CrossfadeMode

from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_PROVIDER_PRIORITY,
    SMART_FADES_ANALYSIS_DOMAIN,
)
from music_assistant.controllers.streams.smart_fades.ending import (
    EndingFade,
    find_ending,
    leading_silence,
)
from music_assistant.controllers.streams.smart_fades.fades import (
    FittedCrossFade,
    SmartCrossFade,
    SmartFade,
    SmartFadeNotApplicable,
    StandardCrossFade,
    VoiceOverFade,
)
from music_assistant.controllers.streams.smart_fades.fitting import (
    ARRIVAL_SECONDS,
    FITTED_SECONDS,
    MAX_EXTRA_SECONDS,
    TrackPart,
    fit_crossfade,
)
from music_assistant.controllers.streams.smart_fades.helpers import detect_effective_audio_end
from music_assistant.controllers.streams.smart_fades.vocal import (
    PROTECTIVE_VOCAL_CONFIG,
    VOCAL_RIGHT_PADDING,
    VocalMask,
    build_vocal_windows,
    parse_vocal_probabilities,
)
from music_assistant.helpers.audio import (
    align_audio_to_frame_boundary,
    arriving_audio_format,
    strip_silence,
)
from music_assistant.models.audio_analysis import AudioAnalysisData

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
    from music_assistant.controllers.streams.controller import StreamsController

# marks the end of the mix stream on the pump queue (a chunk is always bytes)
_MIX_DONE = object()


class SmartFadesMixer:
    """Smart fades mixer class that mixes tracks based on analysis data."""

    def __init__(self, streams: StreamsController) -> None:
        """Initialize smart fades mixer."""
        self.streams = streams
        self.logger = streams.logger.getChild("smart_fades_mixer")

    async def build(
        self,
        fade_in_streamdetails: StreamDetails,
        fade_out_streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        standard_crossfade_duration: int,
        mode: CrossfadeMode,
        with_analysis: bool,
        fade_out_data: bytes,
        fade_in_bytes_len: int,
    ) -> SmartFade:
        """
        Pick the SmartFade implementation, prime its filters, and return it.

        A smart crossfade that is not or can not be planned becomes a crossfade that is fitted to
        both tracks, and in radio style an ending fade where that can be built.

        For the standard crossfade path (explicit mode or smart-crossfade fallback)
        the trailing silence in ``fade_out_data`` is measured so that ``timing_info``
        reflects the audio that will actually be rendered.  The trim itself is deferred
        to ``apply()``, which executes it as a plain slice — no bytes are modified here.

        :param fade_in_streamdetails: Stream details for the incoming track.
        :param fade_out_streamdetails: Stream details for the outgoing track.
        :param pcm_format: Audio format of both input buffers (and mix output).
        :param standard_crossfade_duration: Duration in seconds for standard crossfade.
        :param mode: Smart fades mode (SMART_CROSSFADE, STANDARD_CROSSFADE or VOICE_OVER).
        :param with_analysis: Whether a smart crossfade is planned from the analysis of the tracks.
        :param fade_out_data: PCM buffer of the outgoing track's tail.
        :param fade_in_bytes_len: Expected length in bytes of the fade-in input.
        """
        if mode == CrossfadeMode.VOICE_OVER:
            # a declared transition: played as declared, never planned or degraded
            voice_over = VoiceOverFade(logger=self.logger)
            voice_over.build(len(fade_out_data), fade_in_bytes_len, pcm_format)
            self.logger.debug(
                "Built voice over: tail=%.2fs fade_in=%.2fs overlap=%.2fs",
                len(fade_out_data) / pcm_format.pcm_sample_size,
                fade_in_bytes_len / pcm_format.pcm_sample_size,
                voice_over.timing_info.crossfade_duration,
            )
            return voice_over
        # degradation chain: smart-crossfade (ending in radio style) → fitted → standard
        smart_fade: SmartFade | None = None
        fade_out_analysis: AudioAnalysisData | None = None
        if mode == CrossfadeMode.SMART_CROSSFADE:
            if with_analysis:
                smart_fade, fade_out_analysis = await self._build_smart_crossfade(
                    fade_in_streamdetails=fade_in_streamdetails,
                    fade_out_streamdetails=fade_out_streamdetails,
                    fade_out_bytes_len=len(fade_out_data),
                    fade_in_bytes_len=fade_in_bytes_len,
                    pcm_format=pcm_format,
                )
            elif self.streams.plays_radio_style(fade_out_streamdetails.queue_id):
                if self.streams.smart_fades_use_analysis:
                    # nothing is planned, but the next track still waits for the last sung word
                    fade_out_analysis = await self._load_analysis(fade_out_streamdetails)
                smart_fade = await self._build_ending_fade(
                    fade_in_streamdetails=fade_in_streamdetails,
                    fade_out_streamdetails=fade_out_streamdetails,
                    fade_out_data=fade_out_data,
                    fade_in_bytes_len=fade_in_bytes_len,
                    pcm_format=pcm_format,
                    fade_out_analysis=fade_out_analysis,
                )
            if smart_fade is None:
                smart_fade = await self._build_fitted_crossfade(
                    fade_in_streamdetails=fade_in_streamdetails,
                    fade_out_streamdetails=fade_out_streamdetails,
                    fade_out_data=fade_out_data,
                    fade_in_bytes_len=fade_in_bytes_len,
                    pcm_format=pcm_format,
                    fade_out_analysis=fade_out_analysis,
                )
        if smart_fade is None:
            smart_fade = await self._build_standard_crossfade(
                fade_out_data=fade_out_data,
                fade_in_bytes_len=fade_in_bytes_len,
                pcm_format=pcm_format,
                standard_crossfade_duration=standard_crossfade_duration,
                fade_out_analysis=fade_out_analysis,
            )
        return smart_fade

    async def mix(
        self,
        smart_fade: SmartFade,
        fade_in_part: bytes | AsyncGenerator[bytes],
        fade_out_part: bytes,
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """
        Run the already-built SmartFade and yield mixed PCM audio chunks.

        Closing the returned generator promptly tears down the underlying fade,
        including its ffmpeg process, wherever consumption stopped.
        """
        # The fade runs in a pump task feeding a one-slot queue so this generator only
        # ever awaits the queue: closing it reliably cancels the pump, and the
        # cancellation unwinds the fade's ffmpeg from its deepest await. Closing the
        # nested fade generators directly would instead abandon the process mid-read
        # whenever the chain is parked in anext, leaking ffmpeg.
        queue: asyncio.Queue[bytes | object] = asyncio.Queue(maxsize=1)
        pump_error: list[Exception] = []

        async def _hand_over(item: bytes | object) -> None:
            task = asyncio.current_task()
            assert task is not None
            if task.cancelling():
                # the fade's cleanup can swallow the cancellation of the pump, which
                # would then wait forever for room in a queue nobody reads anymore
                raise asyncio.CancelledError
            await queue.put(item)

        async def _pump() -> None:
            try:
                async with aclosing(
                    smart_fade.apply(fade_out_part, fade_in_part, pcm_format)
                ) as mixed:
                    async for chunk in mixed:
                        await _hand_over(chunk)
            except asyncio.CancelledError:
                # teardown: the consumer is gone, so don't hand it a completion marker
                raise
            except Exception as err:  # noqa: BLE001 - the error is handed to the consumer and raised there
                pump_error.append(err)
            await _hand_over(_MIX_DONE)

        pump_task = asyncio.create_task(_pump())
        try:
            while True:
                item = await queue.get()
                if item is _MIX_DONE:
                    break
                yield cast("bytes", item)
            if pump_error:
                raise pump_error[0]
        finally:
            if not pump_task.done():
                pump_task.cancel()
            with suppress(asyncio.CancelledError):
                await pump_task

    async def _build_standard_crossfade(
        self,
        fade_out_data: bytes,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
        standard_crossfade_duration: int,
        fade_out_analysis: AudioAnalysisData | None = None,
    ) -> StandardCrossFade:
        """
        Build a StandardCrossFade — the tail of the degradation chain, never fails.

        Measures the trailing silence here so timing_info reflects the audio that
        will actually be rendered; apply() executes the cut as a plain slice.

        :param fade_out_data: PCM buffer of the outgoing track's tail.
        :param fade_in_bytes_len: Expected length in bytes of the fade-in input.
        :param pcm_format: Audio format of both input buffers.
        :param standard_crossfade_duration: Duration in seconds for standard crossfade.
        :param fade_out_analysis: Outgoing analysis retained from a failed smart
            build, or ``None`` for the regular standard path.
        """
        tail_trim_bytes = 0
        try:
            stripped = align_audio_to_frame_boundary(
                await strip_silence(fade_out_data, pcm_format=pcm_format, reverse=True),
                pcm_format,
            )
            retained_bytes = max(
                len(stripped),
                self._get_vocal_retention_bytes(
                    fade_out_analysis,
                    len(fade_out_data),
                    pcm_format,
                ),
            )
            tail_trim_bytes = max(0, len(fade_out_data) - retained_bytes)
        except Exception as err:  # noqa: BLE001 - see the comment below
            # a failed measurement counts no trailing silence instead of killing
            # the stream
            self.logger.warning("Measuring trailing silence failed: %s", err)
        smart_fade = StandardCrossFade(
            logger=self.logger,
            crossfade_duration=standard_crossfade_duration,
            tail_trim_bytes=tail_trim_bytes,
        )
        smart_fade.build(len(fade_out_data) - tail_trim_bytes, fade_in_bytes_len, pcm_format)
        self.logger.debug(
            "Built standard fade: tail=%.2fs silence=%.2fs usable=%.2fs fade_in=%.2fs "
            "requested=%.2fs applied=%.2fs",
            len(fade_out_data) / pcm_format.pcm_sample_size,
            tail_trim_bytes / pcm_format.pcm_sample_size,
            (len(fade_out_data) - tail_trim_bytes) / pcm_format.pcm_sample_size,
            fade_in_bytes_len / pcm_format.pcm_sample_size,
            float(standard_crossfade_duration),
            smart_fade.timing_info.crossfade_duration,
        )
        return smart_fade

    async def _build_smart_crossfade(
        self,
        fade_in_streamdetails: StreamDetails,
        fade_out_streamdetails: StreamDetails,
        fade_out_bytes_len: int,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
    ) -> tuple[SmartFade | None, AudioAnalysisData | None]:
        """
        Attempt to build a SmartCrossFade and retain outgoing analysis for fallback.

        Returns the built fade (or ``None`` when fallback is needed) together
        with the outgoing analysis row, when available.
        """
        analyses = await self._load_analyses(fade_out_streamdetails, fade_in_streamdetails)
        fade_out_analysis, fade_in_analysis = analyses
        if not (
            fade_out_analysis
            and fade_in_analysis
            and fade_out_analysis.bpm
            and fade_in_analysis.bpm
            and fade_out_analysis.beats is not None
            and fade_in_analysis.beats is not None
        ):
            self.logger.debug(
                "Smart fade lacks analysis: out_row=%s out_bpm=%s out_beats=%s | "
                "in_row=%s in_bpm=%s in_beats=%s",
                fade_out_analysis is not None,
                fade_out_analysis.bpm if fade_out_analysis else None,
                fade_out_analysis.beats is not None if fade_out_analysis else None,
                fade_in_analysis is not None,
                fade_in_analysis.bpm if fade_in_analysis else None,
                fade_in_analysis.beats is not None if fade_in_analysis else None,
            )
            return None, fade_out_analysis
        try:
            smart_fade = SmartCrossFade(
                logger=self.logger,
                fade_out_analysis=fade_out_analysis,
                fade_in_analysis=fade_in_analysis,
            )
            smart_fade.build(fade_out_bytes_len, fade_in_bytes_len, pcm_format)
        except SmartFadeNotApplicable as e:
            self.logger.debug("Smart crossfade not applicable: %s", e)
            return None, fade_out_analysis
        except Exception as e:  # noqa: BLE001 - falls back to a fitted crossfade
            self.logger.warning("Smart crossfade build failed: %s", e)
            return None, fade_out_analysis
        return smart_fade, fade_out_analysis

    async def _build_ending_fade(
        self,
        fade_in_streamdetails: StreamDetails,
        fade_out_streamdetails: StreamDetails,
        fade_out_data: bytes,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
        fade_out_analysis: AudioAnalysisData | None,
    ) -> EndingFade | None:
        """Attempt to build an EndingFade, return ``None`` when the tail has no usable ending."""
        try:
            # without padding: the decay of the last word can play under the next track
            retained_vocal = self._get_vocal_retention_bytes(
                fade_out_analysis, len(fade_out_data), pcm_format, right_padding=0.0
            )
            vocal_end = retained_vocal / pcm_format.pcm_sample_size
            start, end = await asyncio.to_thread(
                find_ending,
                fade_out_data,
                pcm_format,
                await self._get_played_loudness(fade_out_streamdetails, pcm_format),
                vocal_end,
            )
            lead_in = await self._get_lead_in(fade_in_streamdetails)
            ending_fade = EndingFade(
                logger=self.logger,
                start=start,
                end=end,
                # what is skipped has to be made up for by the outgoing track: a source that
                # only just keeps up with playback has nothing else to hand out meanwhile
                lead_in=min(lead_in, start),
            )
            ending_fade.build(len(fade_out_data), fade_in_bytes_len, pcm_format)
        except SmartFadeNotApplicable as e:
            self.logger.debug("Ending fade not applicable: %s", e)
            return None
        except Exception as e:  # noqa: BLE001 - falls back to a fitted crossfade
            self.logger.warning("Ending fade build failed: %s", e)
            return None
        self.logger.debug(
            "Built ending fade: tail=%.2fs start=%.2fs end=%.2fs vocal_end=%.2fs lead_in=%.2fs",
            len(fade_out_data) / pcm_format.pcm_sample_size,
            start,
            end,
            vocal_end,
            ending_fade.lead_in,
        )
        return ending_fade

    async def _build_fitted_crossfade(
        self,
        fade_in_streamdetails: StreamDetails,
        fade_out_streamdetails: StreamDetails,
        fade_out_data: bytes,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
        fade_out_analysis: AudioAnalysisData | None,
    ) -> FittedCrossFade | None:
        """Attempt to build a FittedCrossFade, return ``None`` when that fails."""
        try:
            tail = TrackPart(
                fade_out_data,
                pcm_format,
                await self._get_played_loudness(fade_out_streamdetails, pcm_format),
            )
            retained_vocal = self._get_vocal_retention_bytes(
                fade_out_analysis, len(fade_out_data), pcm_format
            )
            start, end = await asyncio.to_thread(
                fit_crossfade,
                tail,
                await self._get_head(
                    fade_in_streamdetails, FITTED_SECONDS + MAX_EXTRA_SECONDS + ARRIVAL_SECONDS
                ),
                fade_in_bytes_len / pcm_format.pcm_sample_size,
                retained_vocal / pcm_format.pcm_sample_size,
            )
            fitted = FittedCrossFade(logger=self.logger, start=start, end=end)
            fitted.build(len(fade_out_data), fade_in_bytes_len, pcm_format)
        except Exception as err:  # noqa: BLE001 - falls back to a standard crossfade
            self.logger.warning("Fitted crossfade build failed: %s", err)
            return None
        self.logger.debug(
            "Built fitted crossfade: tail=%.2fs start=%.2fs end=%.2fs fade_in=%.2fs",
            len(fade_out_data) / pcm_format.pcm_sample_size,
            start,
            end,
            fade_in_bytes_len / pcm_format.pcm_sample_size,
        )
        return fitted

    async def _get_head(self, streamdetails: StreamDetails, seconds: float) -> TrackPart | None:
        """
        Return the start of the incoming track, as far as it is in its buffer already.

        :param streamdetails: Stream details for the incoming track.
        :param seconds: The most seconds to return.
        """
        audio_buffer = cast("AudioBuffer | None", streamdetails.buffer)
        if audio_buffer is None or streamdetails.seek_position:
            return None
        # what is not there yet is not waited for: a source can take as long as the audio plays
        chunks = [
            await audio_buffer.read_chunk_for_analysis(chunk_number)
            for chunk_number in range(min(math.ceil(seconds), audio_buffer.seconds_available))
        ]
        return TrackPart(
            b"".join(chunks),
            audio_buffer.pcm_format,
            # the buffer holds the audio without the gain it plays at
            await self._get_source_loudness(streamdetails, audio_buffer.pcm_format),
        )

    async def _get_source_loudness(
        self, streamdetails: StreamDetails, pcm_format: AudioFormat
    ) -> float | None:
        """Return the loudness in LUFS of a track before any gain, if it is known."""
        # the loudness can be that of another mix than the one that plays
        if max(arriving_audio_format(streamdetails).channels, pcm_format.channels) > 2:
            return None
        if streamdetails.loudness is not None:
            return streamdetails.loudness
        # the stream of the track sets the loudness, and can start after the fade is built
        stored = await self.streams.audio_analysis.get_audio_analysis(
            streamdetails.item_id,
            streamdetails.provider,
            media_type=streamdetails.media_type,
            priority=LOUDNESS_PROVIDER_PRIORITY,
        )
        if stored and stored.loudness_integrated is not None:
            return stored.loudness_integrated
        running = self.streams.audio_analysis.get_running_loudness(streamdetails)
        return running[0] if running else None

    async def _get_played_loudness(
        self, streamdetails: StreamDetails, pcm_format: AudioFormat
    ) -> float | None:
        """Return the loudness in LUFS a track plays at near its end, if it is known."""
        loudness = await self._get_source_loudness(streamdetails, pcm_format)
        if loudness is None:
            return None
        if item_gain := self.streams.audio.item_gains.get(streamdetails):
            return loudness + item_gain.gain_at(streamdetails.duration or math.inf)
        return loudness + (streamdetails.volume_normalization_gain_correct or 0.0)

    async def _get_lead_in(self, streamdetails: StreamDetails) -> float:
        """Return the seconds of silence a track starts with, in the audio that is there already."""
        audio_buffer = cast("AudioBuffer | None", streamdetails.buffer)
        if audio_buffer is None or streamdetails.seek_position:
            return 0.0
        lead_in = 0.0
        for chunk_number in range(audio_buffer.seconds_available):
            chunk = await audio_buffer.read_chunk_for_analysis(chunk_number)
            silence = await asyncio.to_thread(leading_silence, chunk, audio_buffer.pcm_format)
            lead_in += silence
            if silence < len(chunk) / audio_buffer.pcm_format.pcm_sample_size:
                break
        return lead_in

    async def _load_analyses(
        self,
        fade_out_streamdetails: StreamDetails,
        fade_in_streamdetails: StreamDetails,
    ) -> tuple[AudioAnalysisData | None, AudioAnalysisData | None]:
        """
        Load both tracks' analysis rows for a planned fade.

        Rows are returned independently so a failed smart build can still use a
        valid outgoing row to protect vocals in the fallback.
        """
        return (
            await self._load_analysis(fade_out_streamdetails),
            await self._load_analysis(fade_in_streamdetails),
        )

    async def _load_analysis(self, streamdetails: StreamDetails) -> AudioAnalysisData | None:
        """Load the analysis row of a track, if it has one."""
        return await self.streams.audio_analysis.get_audio_analysis(
            streamdetails.item_id,
            streamdetails.provider,
            priority=(SMART_FADES_ANALYSIS_DOMAIN,),
        )

    @staticmethod
    def _get_vocal_retention_bytes(
        analysis: AudioAnalysisData | None,
        fade_out_bytes_len: int,
        pcm_format: AudioFormat,
        right_padding: float = VOCAL_RIGHT_PADDING,
    ) -> int:
        """
        Return the frame-aligned outgoing length needed to retain an audible vocal.

        Invalid or stale vocal data, missing/invalid RMS data, and vocals beyond
        the RMS-audible boundary return zero so standard silence removal keeps its
        existing behavior.

        :param analysis: Outgoing track analysis retained from the smart path.
        :param fade_out_bytes_len: Full outgoing PCM buffer length in bytes.
        :param pcm_format: Audio format of the outgoing buffer.
        :param right_padding: Seconds to retain after the vocal, as far as they are audible.
        """
        if analysis is None or analysis.rms_energy is None:
            return 0
        rms_energy = analysis.rms_energy
        if len(rms_energy) < 2 or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0.0
            for value in rms_energy
        ):
            return 0
        timeline = parse_vocal_probabilities(analysis)
        if timeline is None:
            return 0

        buffer_duration = fade_out_bytes_len / pcm_format.pcm_sample_size
        track_duration = analysis.duration
        assert track_duration is not None  # guaranteed by the validated timeline
        buffer_offset = max(0.0, track_duration - buffer_duration)
        vocal_mask = build_vocal_windows(
            timeline.probabilities,
            timeline.frame_duration,
            buffer_offset,
            track_duration,
            beat_duration=60.0 / analysis.bpm if analysis.bpm and analysis.bpm > 0.0 else None,
            config=replace(PROTECTIVE_VOCAL_CONFIG, right_padding=right_padding),
        )
        if not vocal_mask.windows:
            return 0

        audio_end = detect_effective_audio_end(
            rms_energy,
            track_duration,
            buffer_duration,
        )
        buffer_local_mask = VocalMask(
            windows=[
                (left - buffer_offset, right - buffer_offset) for left, right in vocal_mask.windows
            ]
        ).clamped_to(audio_end)
        retained_seconds = buffer_local_mask.last_end()
        frame_size = pcm_format.channels * pcm_format.bit_depth // 8
        retained_frames = math.ceil(retained_seconds * pcm_format.pcm_sample_size / frame_size)
        return min(fade_out_bytes_len, retained_frames * frame_size)
