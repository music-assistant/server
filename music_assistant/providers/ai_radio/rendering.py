"""Just-in-time clip rendering for AI Radio."""
# mypy: disable-error-code="attr-defined"

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, timedelta
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.enums import (
    ContentType,
    PlaybackState,
    StreamType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ResourceBusyError,
)
from music_assistant_models.media_items import AudioFormat, Track
from music_assistant_models.streamdetails import StreamDetails, TailOverlap

from music_assistant.constants import (
    CONF_VALUE_DISABLED,
    CONF_VALUE_ENABLED,
    CONF_VOLUME_NORMALIZATION,
    CONF_VOLUME_NORMALIZATION_TARGET,
    CONF_VOLUME_NORMALIZATION_TRACKS,
)
from music_assistant.controllers.streams.constants import VOICE_OVER_RAMP
from music_assistant.helpers.audio import parse_ebur128_metrics
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream, tls_verify_args, user_agent_args
from music_assistant.helpers.plugin_engines import resolve_ai_engine_setting
from music_assistant.helpers.process import check_output
from music_assistant.helpers.tags import async_parse_tags
from music_assistant.helpers.tts import (
    query_tts_engine_with_language_fallback,
    resolve_tts_language,
    resolve_tts_stream_path,
)

from .constants import (
    ATTR_ALLOW_POST,
    ATTR_HOST_ID,
    ATTR_MAX_CHARS,
    ATTR_PROMPT,
    ATTR_QUEUE_DJ,
    ATTR_RENDERED_TEXT,
    ATTR_WEATHER_REQUIRED,
    ATTR_WEB_SEARCH_MODE,
    CLIP_STREAMDETAILS_EXPIRATION,
    CONF_AI_ENGINE,
    CONF_TTS_ENGINE,
    CONF_TTS_LOUDNESS_BOOST,
    DEFAULT_TTS_LOUDNESS_BOOST,
    DEFERRED_PLACEHOLDERS,
    FALLBACK_TRACK_SECONDS,
    LOUDNESS_GATE_LUFS,
    LOUDNESS_MEASURE_TIMEOUT,
    MIN_CLIP_MEDIA_LIFETIME,
    MIN_LOUDNESS_REFERENCE_SECONDS,
    NO_WEATHER_DATA_INSTRUCTION,
    POST_ANALYSIS_ONSET_LEAD,
    POST_LOAD_TIMEOUT,
    POST_LYRICS_TIMEOUT,
    POST_MIN_HEAD_SECONDS,
    POST_MIN_SECONDS,
    RENDER_AHEAD_ITEMS,
    RENDER_COOLDOWN_SECONDS,
    TTS_CLIP_PCM_FORMAT,
    TTS_PEAK_CEILING_DB,
    TTS_SERVER_ERROR_MARKERS,
    TTS_SPEECHNORM_FILTER,
    WEATHER_PLACEHOLDER_TOKENS,
)
from .helpers import coerce_int, format_ai_radio_timestamp, soft_limit_text
from .post_window import lyric_onset

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant_models.enums import MediaType
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.plugin import TTSEngine

    from .models import DJQueueState, RenderHealth


@dataclass(slots=True)
class _CachedClipMedia:
    """Media previously minted for a clip, kept until it expires."""

    path: str
    stream_type: StreamType
    audio_format: AudioFormat
    duration: int | None
    minted_at: float
    loudness: float | None
    verify_ssl: bool


@dataclass(slots=True)
class _ClipAudio:
    """What get_audio_stream needs to serve a levelled clip, carried on StreamDetails.data."""

    path: str
    input_format: AudioFormat
    gain_db: float
    verify_ssl: bool


class AIRadioRenderMixin:
    """Renders an AI Radio clip at the moment MA needs its audio."""

    if TYPE_CHECKING:
        mass: MusicAssistant
        config: ProviderConfig
        logger: logging.Logger
        _hosts: dict[str, dict[str, Any]]
        _dj_queues: dict[str, DJQueueState]

        def get_setup_value(self, key: str, default: ConfigValueType = None) -> ConfigValueType:
            """Return a value collected by this provider's setup flow."""

        def _pause_queue_dj(self, queue_id: str, failed_item_id: str) -> None:
            """Pause the queue DJ's breaks until the render cool-down is over."""

    _render_locks: dict[str, asyncio.Lock]
    _media_cache: dict[str, _CachedClipMedia]
    _engine_loudness: dict[tuple[str, str, str], float]
    # clip id -> (next queue item id or None, the post planned against it)
    _post_plans: dict[str, tuple[str | None, TailOverlap | None]]

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Render the AI Radio clip with the given id and return its StreamDetails.

        :param item_id: The clip id of the queue item MA wants to play.
        :param media_type: The media type of the requested item.
        """
        queue_item = self._find_clip_item(item_id)
        if queue_item is None:
            raise MediaNotFoundError(f"AI Radio clip {item_id} is not in any queue")
        prompt = str(queue_item.extra_attributes.get(ATTR_PROMPT) or "")
        if not prompt:
            self.logger.warning(
                "AI Radio clip %s (%s) skipped: clip has no prompt to render",
                item_id,
                queue_item.name,
            )
            raise MediaNotFoundError(f"AI Radio clip {item_id} has no prompt to render")

        async with self._lock_for(item_id):
            media = await self._render_clip(queue_item, prompt, item_id)
            # planned here and never ahead: the plan loads the next track's stream details,
            # which must not happen a whole song early
            tail_overlap = (
                await self._plan_post(queue_item, item_id, media.duration)
                if queue_item.extra_attributes.get(ATTR_ALLOW_POST)
                else None
            )

        streamdetails = StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=media.audio_format,
            media_type=media_type,
            stream_type=media.stream_type,
            path=media.path,
            duration=media.duration,
            # a talk clip has nothing worth seeking to, and a seek is the one path that
            # would re-fetch a possibly-expired HA url mid-playback
            can_seek=False,
            allow_seek=False,
            # a cache hit serves a url that was minted earlier, so it may only claim the life
            # that url has left or the stream outlives the token behind it
            expiration=self._remaining_media_lifetime(media),
            tail_overlap=tail_overlap,
            verify_ssl=media.verify_ssl,
        )
        gain_db = self._loudness_gain(queue_item.queue_id, media.loudness)
        if gain_db is not None:
            # core never normalizes a sound effect, so the clip is levelled here or it
            # airs noticeably quieter than the music around it
            streamdetails.stream_type = StreamType.CUSTOM
            # core mirrors what ffmpeg reports onto this object, so it gets a copy of the
            # constant rather than a handle on the one every clip shares
            streamdetails.decoded_audio_format = replace(TTS_CLIP_PCM_FORMAT)
            streamdetails.data = _ClipAudio(
                media.path, media.audio_format, gain_db, media.verify_ssl
            )
        return streamdetails

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Return the levelled audio of a spoken clip as PCM.

        :param streamdetails: The StreamDetails previously returned by get_stream_details.
        :param seek_position: Ignored, a spoken clip cannot be seeked.
        """
        clip = cast("_ClipAudio", streamdetails.data)
        async for chunk in get_ffmpeg_stream(
            audio_input=clip.path,
            input_format=clip.input_format,
            output_format=TTS_CLIP_PCM_FORMAT,
            filter_params=[
                TTS_SPEECHNORM_FILTER,
                f"volume={round(clip.gain_db, 2)}dB",
                f"alimiter=limit={TTS_PEAK_CEILING_DB}dB:level=false:latency=true",
            ],
            verify_ssl=clip.verify_ssl,
        ):
            yield chunk

    def _render_ahead(self, queue_id: str) -> None:
        """
        Start rendering the DJ clips that air within the next few items of a playing queue.

        :param queue_id: The queue to look ahead in.
        """
        queue = self.mass.player_queues.get(queue_id)
        if queue is None or queue.state != PlaybackState.PLAYING or queue.current_index is None:
            return
        render_locks = getattr(self, "_render_locks", {})
        for queue_item in self.mass.player_queues.items(
            queue_id, limit=RENDER_AHEAD_ITEMS, offset=queue.current_index + 1
        ):
            attributes = queue_item.extra_attributes
            if (
                not attributes.get(ATTR_QUEUE_DJ)
                or not queue_item.available
                or queue_item.media_item is None
                or not (prompt := str(attributes.get(ATTR_PROMPT) or ""))
                # a script means a render already ran, and its media is minted again on demand
                or attributes.get(ATTR_RENDERED_TEXT)
            ):
                continue
            clip_id = queue_item.media_item.item_id
            if (lock := render_locks.get(clip_id)) is not None and lock.locked():
                continue
            self.logger.debug(
                "AI Radio clip %s (%s) renders ahead of its airtime", clip_id, queue_item.name
            )
            self.mass.create_task(
                self._render_clip_ahead(queue_item, prompt, clip_id),
                task_id=f"ai_radio_render_ahead_{clip_id}",
            )

    def _cancel_renders_ahead(self) -> None:
        """Cancel the clip renders that were started ahead of their airtime."""
        # an ahead render takes its clip's lock as soon as it starts, so every clip that has
        # one in flight holds a lock
        for clip_id in getattr(self, "_render_locks", {}):
            self.mass.cancel_task(f"ai_radio_render_ahead_{clip_id}")

    async def _render_clip_ahead(self, queue_item: QueueItem, prompt: str, clip_id: str) -> None:
        """Render the clip's script and media before the queue asks for them."""
        async with self._lock_for(clip_id):
            # a failed render is logged and leaves the clip unplayable, so the queue skips it
            # once it is due instead of rendering it again
            with suppress(MediaNotFoundError):
                await self._render_clip(queue_item, prompt, clip_id)

    async def _render_clip(
        self, queue_item: QueueItem, prompt: str, clip_id: str
    ) -> _CachedClipMedia:
        """Return the clip's media, generating its script first when it has none yet."""
        # the caller holds the per-clip lock, so a request that waited behind a failed render
        # of the same clip does not render it again
        self._refuse_unrenderable(queue_item, clip_id)
        text = str(queue_item.extra_attributes.get(ATTR_RENDERED_TEXT) or "")
        if not text:
            text = await self._generate_script(queue_item, prompt, clip_id)
            queue_item.extra_attributes[ATTR_RENDERED_TEXT] = text
            # the signal is what marks the items cache dirty and schedules the persist
            self.mass.player_queues.signal_update(queue_item.queue_id, items_changed=True)
        return await self._cached_clip_media(queue_item, text, clip_id)

    def _lock_for(self, clip_id: str) -> asyncio.Lock:
        """Return the per-clip render lock, creating it on first use."""
        if not hasattr(self, "_render_locks"):
            self._render_locks = {}
        if clip_id not in self._render_locks:
            self._render_locks[clip_id] = asyncio.Lock()
        return self._render_locks[clip_id]

    def _refuse_unrenderable(self, queue_item: QueueItem, clip_id: str) -> None:
        """Raise MediaNotFoundError when the clip must not be rendered (again)."""
        if not queue_item.available:
            # a failed render marked the clip, so the player's own request after the queue's
            # failed preload does not render it, and bill the engines, a second time
            raise MediaNotFoundError(f"AI Radio clip {clip_id} already failed to render")
        health = self._render_health(queue_item)
        if health is None or not health.cooling_down(asyncio.get_running_loop().time()):
            return
        self.logger.debug(
            "AI Radio clip %s (%s) skipped: breaks are paused after repeated render failures",
            clip_id,
            queue_item.name,
        )
        self._mark_unplayable(queue_item)
        raise MediaNotFoundError(f"AI Radio clip {clip_id} skipped while the breaks are paused")

    async def _cached_clip_media(
        self, queue_item: QueueItem, text: str, clip_id: str
    ) -> _CachedClipMedia:
        """Return the clip's minted media, re-minting only once the cache entry has expired."""
        if not hasattr(self, "_media_cache"):
            self._media_cache = {}
            self._post_plans = {}
        now = asyncio.get_running_loop().time()
        cached = self._media_cache.get(clip_id)
        if cached is not None and self._remaining_media_lifetime(cached) > MIN_CLIP_MEDIA_LIFETIME:
            return cached
        # the caller holds the per-clip render lock, so of the several uncoordinated paths
        # that resolve the same clip only the first one mints; the rest hit the cache above
        (
            path,
            stream_type,
            audio_format,
            duration,
            loudness,
            verify_ssl,
        ) = await self._mint_clip_media(queue_item, text, clip_id)
        media = _CachedClipMedia(
            path, stream_type, audio_format, duration, now, loudness, verify_ssl
        )
        # clips are minted per queue item, so without pruning the cache grows for as long as
        # the server runs. an entry past its window can never be served again anyway
        for expired_id in [
            key
            for key, entry in self._media_cache.items()
            if now - entry.minted_at >= CLIP_STREAMDETAILS_EXPIRATION
        ]:
            del self._media_cache[expired_id]
            self._post_plans.pop(expired_id, None)
        self._media_cache[clip_id] = media
        return media

    def _remaining_media_lifetime(self, media: _CachedClipMedia) -> int:
        """Return the seconds the given minted media is still usable for."""
        elapsed = asyncio.get_running_loop().time() - media.minted_at
        return max(MIN_CLIP_MEDIA_LIFETIME, round(CLIP_STREAMDETAILS_EXPIRATION - elapsed))

    def _wanted_loudness(self, queue_id: str) -> float | None:
        """Return the level in LUFS a clip should air at, or None when it should air as is."""
        normalization = self.mass.config.get_effective_player_queue_config_value(
            queue_id, CONF_VOLUME_NORMALIZATION, CONF_VALUE_ENABLED
        )
        if normalization == CONF_VALUE_DISABLED:
            return None
        # the queue switch only says normalization may run; the tracks around the clip are
        # the ones it has to match, and their own preference can still turn it off
        tracks_mode = self.mass.streams.get_config_value(CONF_VOLUME_NORMALIZATION_TRACKS)
        if tracks_mode == VolumeNormalizationMode.DISABLED.value:
            return None
        target = self.mass.streams.get_config_value(
            CONF_VOLUME_NORMALIZATION_TARGET, return_type=int
        )
        boost = coerce_int(
            self.config.get_value(CONF_TTS_LOUDNESS_BOOST), DEFAULT_TTS_LOUDNESS_BOOST
        )
        return target + boost

    def _loudness_gain(self, queue_id: str, loudness: float | None) -> float | None:
        """Return the dB to lift the clip by, or None when it should air untouched."""
        if loudness is None or (wanted := self._wanted_loudness(queue_id)) is None:
            return None
        # the reference is taken behind speechnorm, which lands close to the target on its
        # own, so this trim is small and runs in either direction
        return wanted - loudness

    def _tts_language(self, host_language: str | None = None) -> str | None:
        """
        Return the host's language, or the server locale, as a hyphenated language code.

        :param host_language: The host's configured language override, if any.
        """
        if override := (host_language or "").strip():
            return override.replace("_", "-")
        return resolve_tts_language(self.mass)

    def _find_clip_item(self, clip_id: str) -> QueueItem | None:
        """Return the queue item holding the given clip, or None when no queue holds it."""
        for queue_id in self._candidate_queue_ids(clip_id):
            if (item := self._find_clip_in_queue(clip_id, queue_id)) is not None:
                return item
        return None

    def _candidate_queue_ids(self, clip_id: str) -> list[str]:
        """
        Return the queue ids to search for a clip.

        Nothing tracks which queue a clip belongs to, so every queue is a candidate.
        Clip ids carry a uuid4-based session id, so a hit is unambiguous.
        """
        return [queue.queue_id for queue in self.mass.player_queues.all()]

    def _find_clip_in_queue(self, clip_id: str, queue_id: str) -> QueueItem | None:
        """Return the queue item holding the given clip, paging through the queue."""
        page_size = 500
        offset = 0
        while True:
            page = self.mass.player_queues.items(queue_id, limit=page_size, offset=offset)
            if not page:
                return None
            for item in page:
                if item.media_item is not None and item.media_item.item_id == clip_id:
                    return item
            if len(page) < page_size:
                return None
            offset += page_size

    async def _generate_script(self, queue_item: QueueItem, prompt: str, clip_id: str) -> str:
        """Resolve the deferred placeholders and generate the spoken script."""
        attributes = queue_item.extra_attributes
        deferred = await self._resolve_deferred_placeholders(prompt, queue_item)
        empty_weather_tokens = [
            token
            for token in WEATHER_PLACEHOLDER_TOKENS
            if token in prompt and not deferred.get(token)
        ]
        if empty_weather_tokens:
            if attributes.get(ATTR_WEATHER_REQUIRED):
                error = "weather data unavailable for a weather-required clip"
                self.logger.warning(
                    "AI Radio clip %s (%s) skipped: %s", clip_id, queue_item.name, error
                )
                self._mark_unplayable(queue_item)
                raise MediaNotFoundError(f"AI Radio clip {clip_id} has no weather data")
            # weather is optional in this clip, so the LLM must skip it rather than invent it
            for token in empty_weather_tokens:
                deferred[token] = NO_WEATHER_DATA_INSTRUCTION
        resolved = prompt
        for key, value in deferred.items():
            resolved = resolved.replace(key, value)
        host = self._hosts.get(str(attributes.get(ATTR_HOST_ID) or "")) or {}
        instructions = str(host.get("instructions") or "")
        language = str(host.get("language") or "")
        max_chars = int(attributes.get(ATTR_MAX_CHARS) or 0)
        web_mode = str(attributes.get(ATTR_WEB_SEARCH_MODE) or "disabled")
        try:
            text = cast(
                "str",
                await self._generate_text(
                    instructions=instructions,
                    prompt=resolved,
                    web_mode=web_mode,
                    language=language,
                ),
            )
        except Exception as err:
            self.logger.warning(
                "AI Radio clip %s (%s) failed to generate: %s", clip_id, queue_item.name, err
            )
            if isinstance(err, ResourceBusyError):
                # the engine was not asked, so this clip says nothing about how it does
                self._mark_unplayable(queue_item)
            else:
                # name the engine the setting resolves to (also when it follows the default),
                # or the configured value when none does
                selected = self.get_setup_value(CONF_AI_ENGINE)
                engine = await resolve_ai_engine_setting(self.mass, selected)
                self._record_render_failure(
                    queue_item, f"AI engine '{engine.uid if engine else selected}'"
                )
            raise MediaNotFoundError(f"AI Radio clip {clip_id} failed to generate") from err
        if max_chars > 0:
            text = soft_limit_text(text, max_chars=max_chars)
        self.logger.debug(
            "AI Radio clip %s (%s) rendered: %d chars", clip_id, queue_item.name, len(text)
        )
        return text

    async def _resolve_deferred_placeholders(
        self, prompt: str, queue_item: QueueItem
    ) -> dict[str, str]:
        """Return freshly resolved values for the placeholders deferred until airtime."""
        values = dict.fromkeys(DEFERRED_PLACEHOLDERS, "")
        # a clip renders a song or more before it airs, so it names the time it is due to air
        now = self._configured_now()
        # added in UTC, so a wait across a clock change counts real seconds, not wall clock ones
        airtime = (
            now.astimezone(UTC) + timedelta(seconds=self._seconds_until_airtime(queue_item))
        ).astimezone(now.tzinfo)
        values["<timestamp>"] = format_ai_radio_timestamp(airtime)
        # weather is the only deferred placeholder that costs a network round-trip, so it is
        # only fetched when the prompt actually references it
        if any(token in prompt for token in WEATHER_PLACEHOLDER_TOKENS):
            values.update(await self._prepare_weather_tokens())
        return values

    def _seconds_until_airtime(self, queue_item: QueueItem) -> float:
        """Return the estimated seconds until the clip airs, 0 when it is due now."""
        queue_id = queue_item.queue_id
        queue = self.mass.player_queues.get(queue_id)
        # a queue that is not playing only renders a clip to start playback with it
        if queue is None or queue.state != PlaybackState.PLAYING or queue.current_index is None:
            return 0
        clip_index = self.mass.player_queues.index_by_id(queue_id, queue_item.queue_item_id)
        # beyond the render-ahead window only a jump to the clip renders it, so it airs now
        if clip_index is None or not 0 < clip_index - queue.current_index <= RENDER_AHEAD_ITEMS:
            return 0
        current, *between = self.mass.player_queues.items(
            queue_id, limit=clip_index - queue.current_index, offset=queue.current_index
        )
        # a clip's queue item only learns its length once it streamed, its stream details
        # know it as soon as it is loaded
        duration = (current.streamdetails and current.streamdetails.duration) or current.duration
        remaining = (
            (duration or FALLBACK_TRACK_SECONDS) - queue.corrected_elapsed_time
            if current.available
            else 0
        )
        # the queue skips an unplayable item, so it takes no airtime
        return max(0, remaining) + sum(
            item.duration or FALLBACK_TRACK_SECONDS for item in between if item.available
        )

    async def _mint_clip_media(
        self, queue_item: QueueItem, text: str, clip_id: str
    ) -> tuple[str, StreamType, AudioFormat, int | None, float | None, bool]:
        """Convert the script to playable audio via the configured TTS engine."""
        host = self._hosts.get(str(queue_item.extra_attributes.get(ATTR_HOST_ID) or "")) or {}
        engine_uid = str(host.get("tts_engine") or "") or None
        language = self._tts_language(str(host.get("language") or ""))
        options = host.get("options") or {}
        engine: TTSEngine | None = None
        try:
            engine = await self._get_tts_engine(engine_uid)
            path, stream_type, audio_format, verify_ssl = await self._render_tts_media(
                text, engine, language, options
            )
            # the probe is the first fetch, so a failed render surfaces here and not in playback
            duration = await self._probe_duration(path, verify_ssl)
        except Exception as err:
            self.logger.warning("AI Radio clip %s failed TTS: %s", clip_id, err)
            # the default stands in for an unavailable host engine, so the pause names the engine
            # that resolved, or the configured one when none did
            named = engine.uid if engine else (engine_uid or self.get_setup_value(CONF_TTS_ENGINE))
            self._record_render_failure(queue_item, f"TTS engine '{named}'")
            raise MediaNotFoundError(f"AI Radio clip {clip_id} failed TTS") from err
        if (health := self._render_health(queue_item)) is not None:
            health.record_success(asyncio.get_running_loop().time())
        # measuring costs a fetch and a decode on the just-in-time render path, so it only
        # runs where the reading has somewhere to go
        loudness = (
            await self._reference_loudness(
                engine.uid, language, options, path, duration, verify_ssl
            )
            if self._wanted_loudness(queue_item.queue_id) is not None
            else None
        )
        return path, stream_type, audio_format, duration, loudness, verify_ssl

    async def _reference_loudness(
        self,
        engine_uid: str | None,
        language: str | None,
        options: dict[str, Any],
        path: str,
        duration: int | None,
        verify_ssl: bool,
    ) -> float | None:
        """Return the loudness in LUFS to level this clip against, or None when unknown."""
        if not hasattr(self, "_engine_loudness"):
            self._engine_loudness = {}
        # engine, language and options together decide which voice speaks, and clips from one
        # voice land within a dB of each other, so measuring one of them is enough
        key = (engine_uid or "", language or "", json.dumps(options, sort_keys=True, default=str))
        if (cached := self._engine_loudness.get(key)) is not None:
            return cached
        if (loudness := await self._measure_loudness(path, verify_ssl)) is None:
            return None
        if (duration or 0) >= MIN_LOUDNESS_REFERENCE_SECONDS:
            self._engine_loudness[key] = loudness
        return loudness

    async def _measure_loudness(self, path: str, verify_ssl: bool = True) -> float | None:
        """Return the integrated loudness of the given audio in LUFS, or None when it fails."""
        try:
            returncode, output = await check_output(
                "ffmpeg",
                "-hide_banner",
                "-nostats",
                *tls_verify_args(path, verify_ssl),
                *user_agent_args(path),
                "-i",
                path,
                # measure behind speechnorm: it is what the gain is applied on top of, and it
                # levels the clip itself, so the reading has to come from its output or the
                # gain corrects for a level that no longer reaches it. the frame log goes to
                # the verbose level so only the summary lands in the output
                "-af",
                f"{TTS_SPEECHNORM_FILTER},ebur128=framelog=verbose",
                "-f",
                "null",
                "-",
                timeout=LOUDNESS_MEASURE_TIMEOUT,
            )
        except (OSError, TimeoutError) as err:
            self.logger.debug("Could not measure AI Radio clip loudness: %s", err)
            return None
        if returncode != 0:
            self.logger.debug("Could not measure AI Radio clip loudness: ffmpeg failed")
            return None
        loudness, _, _ = parse_ebur128_metrics(output.decode(errors="replace").splitlines())
        # silence reads as the gate, which is a clip without a level rather than a level to
        # correct against
        return loudness if loudness is not None and loudness > LOUDNESS_GATE_LUFS else None

    async def _render_tts_media(
        self,
        text: str,
        engine: TTSEngine,
        language: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> tuple[str, StreamType, AudioFormat, bool]:
        """Ask the TTS engine for audio; return the path, stream type, format and verify_ssl."""
        stream_details = await query_tts_engine_with_language_fallback(
            engine, text, language, logger=self.logger, options=options
        )
        path, stream_type = await resolve_tts_stream_path(engine, stream_details)
        audio_format = stream_details.audio_format
        if audio_format.content_type == ContentType.UNKNOWN:
            audio_format = AudioFormat(content_type=ContentType.MP3)
        return path, stream_type, audio_format, stream_details.verify_ssl

    async def _probe_duration(self, path: str, verify_ssl: bool = True) -> int | None:
        """Return the clip duration in seconds, or None when it cannot be determined."""
        try:
            tags = await async_parse_tags(path, require_duration=True, verify_ssl=verify_ssl)
        except (InvalidDataError, OSError) as err:
            if any(marker in str(err) for marker in TTS_SERVER_ERROR_MARKERS):
                # the engine reports no reason of its own (Home Assistant answers a failed
                # render with an empty 500), so the probe's message is the only clue there is
                raise MusicAssistantError(
                    f"{err}. The TTS engine failed to generate the audio it handed out. "
                    "Check the logs of the TTS engine for the reason (for a Home Assistant "
                    "engine that is the Home Assistant core log). A cloud engine may be "
                    "out of credit or having an outage."
                ) from err
            self.logger.warning("Could not determine AI Radio clip duration: %s", err)
            return None
        return int(tags.duration) if tags.duration else None

    def _mark_unplayable(self, queue_item: QueueItem) -> None:
        """Mark the clip unplayable, so neither the queue nor a later request renders it again."""
        queue_item.available = False
        self.mass.player_queues.signal_update(queue_item.queue_id, items_changed=True)

    def _render_health(self, queue_item: QueueItem) -> RenderHealth | None:
        """Return the failure bookkeeping of the DJ the clip speaks for, or None without one."""
        # the host decides which engines speak, so a clip counts against the DJ as long as it
        # is that host's: also one left behind by an earlier session of the same host (a
        # restart re-arms with a fresh session id and keeps the queue), but not a clip of a
        # host that was switched away while the clip was still rendering
        state = self._dj_queues.get(queue_item.queue_id)
        if state is None or state.host_id != queue_item.extra_attributes.get(ATTR_HOST_ID):
            return None
        return state.render_health

    def _record_render_failure(self, queue_item: QueueItem, engine: str) -> None:
        """Record a failed engine call, pausing the DJ's breaks after too many in a row."""
        health = self._render_health(queue_item)
        # counted ahead of the mark: the mark updates the queue, which runs the DJ's replan
        # straight away, and that pass has to find the cool-down already in place
        starts_cooldown = health is not None and health.record_failure(
            asyncio.get_running_loop().time()
        )
        self._mark_unplayable(queue_item)
        if not starts_cooldown:
            return
        self.logger.warning(
            "AI Radio pauses the breaks on queue %s for %d minutes: %d renders in a row failed, "
            "the last one on %s. Check that engine's own log for the reason (for a Home Assistant "
            "engine that is the Home Assistant core log); a cloud engine may be out of quota.",
            queue_item.queue_id,
            RENDER_COOLDOWN_SECONDS // 60,
            cast("RenderHealth", health).failures,
            engine,
        )
        self._pause_queue_dj(queue_item.queue_id, queue_item.queue_item_id)

    async def _plan_post(
        self, queue_item: QueueItem, clip_id: str, clip_duration: int | None
    ) -> TailOverlap | None:
        """Return how far the clip may carry over the next track's intro, or None."""
        next_item = self.mass.player_queues.get_next_item(
            queue_item.queue_id, queue_item.queue_item_id
        )
        next_item_id = next_item.queue_item_id if next_item is not None else None
        # every path that resolves the clip asks again, the lyrics lookup is not cheap and
        # a skip should log once until the next item changes
        planned = self._post_plans.get(clip_id)
        if planned is not None and planned[0] == next_item_id:
            return planned[1]
        tail_overlap = await self._plan_post_over(queue_item, next_item, clip_duration)
        self._post_plans[clip_id] = (next_item_id, tail_overlap)
        return tail_overlap

    async def _plan_post_over(
        self, queue_item: QueueItem, next_item: QueueItem | None, clip_duration: int | None
    ) -> TailOverlap | None:
        """Return how far the clip may carry over the next track's intro, or None."""
        if next_item is None or not isinstance(next_item.media_item, Track):
            self._post_skipped(queue_item.name, "no next track in the queue")
            return None
        # the overlap is only mixed at a flow stream's boundary or by a player whose playback
        # method mixes one track into the next. a group that picks its leader at the play
        # start is not known yet: a leader that does not mix plays the break whole
        queue = self.mass.player_queues.get(queue_item.queue_id)
        protocol = self.mass.player_queues.get_playback_protocol(queue_item.queue_id)
        if queue is None or not (
            queue.flow_mode or protocol is None or protocol.mixes_item_boundaries
        ):
            self._post_skipped(
                next_item.name, "the playback method of the player does not mix tracks"
            )
            return None
        # which copy of the track streams is only known once its stream details are
        # resolved: the queue resolves them now rather than when the clip nears its end,
        # as it will again then, and moves on to the item after a track it cannot play
        loaded, reason = await self._load_next_item(queue_item)
        if loaded is None:
            self._post_skipped(next_item.name, reason)
            return None
        if not isinstance(loaded.media_item, Track):
            self._post_skipped(loaded.name, "the item that plays next is not a track")
            return None
        next_item = loaded
        onset, reason = await self._resolve_vocal_onset(next_item)
        if onset is None:
            self._post_skipped(next_item.name, reason)
            return None
        window = onset - VOICE_OVER_RAMP
        if window < POST_MIN_SECONDS:
            self._post_skipped(
                next_item.name, f"vocal enters at {onset:.1f}s, too little instrumental intro"
            )
            return None
        overlap = min(window, (clip_duration or 0) - POST_MIN_HEAD_SECONDS)
        if overlap < POST_MIN_SECONDS:
            self._post_skipped(
                next_item.name,
                f"break is only {clip_duration or 0:.1f}s, too short to carry over",
            )
            return None
        self.logger.info(
            "AI Radio post armed on %s: last %.1fs of the break over the intro, vocal at %.1fs",
            next_item.name,
            overlap,
            onset,
        )
        return TailOverlap(duration=round(overlap, 3), next_queue_item_id=next_item.queue_item_id)

    async def _load_next_item(self, queue_item: QueueItem) -> tuple[QueueItem | None, str]:
        """Return the item the queue plays after the clip, loaded, or the reason it has none."""
        try:
            # a show starts on its opening clip, whose playback start waits for this
            async with asyncio.timeout(POST_LOAD_TIMEOUT):
                next_item = await self.mass.player_queues.load_next_queue_item(
                    queue_item.queue_id, queue_item.queue_item_id
                )
        except TimeoutError:
            return None, f"loading the next track took longer than {POST_LOAD_TIMEOUT:.0f}s"
        except MusicAssistantError as err:
            return None, f"the next track could not be loaded ({err})"
        return next_item, ""

    async def _resolve_vocal_onset(self, queue_item: QueueItem) -> tuple[float | None, str]:
        """Return the second the track's vocal enters, and the reason when there is none."""
        # asked side by side, so the slower source alone bounds the wait
        analysis, (lyrics, reason) = await asyncio.gather(
            self._analysis_vocal_onset(queue_item),
            self._lyric_vocal_onset(cast("Track", queue_item.media_item)),
        )
        self.logger.debug(
            "AI Radio vocal onset for %s: analysis %s, lyrics %s",
            queue_item.name,
            "none" if analysis is None else f"{analysis:.1f}s",
            "none" if lyrics is None else f"{lyrics:.1f}s",
        )
        if lyrics is None:
            return analysis, "" if analysis is not None else reason
        # both sources mostly err early: the analysis on a count-in or a burst in the intro,
        # the lyrics on a credit or ad-lib line. The lyric onset leads, and the analysis
        # replaces it only when it hears the voice clearly later.
        if analysis is not None and analysis - lyrics > POST_ANALYSIS_ONSET_LEAD:
            return analysis, ""
        return lyrics, ""

    async def _lyric_vocal_onset(self, media_item: Track) -> tuple[float | None, str]:
        """Return the second the vocal enters per synced lyrics, and the reason when unknown."""
        if (onset := lyric_onset(media_item.metadata.lrc_lyrics)) is not None:
            return onset, ""
        try:
            # the lookup walks every metadata provider, longer than a clip about to air can wait
            async with asyncio.timeout(POST_LYRICS_TIMEOUT):
                plain, lrc_lyrics, _word_lyrics = await self.mass.metadata.get_track_lyrics(
                    media_item
                )
        except TimeoutError:
            return None, f"lyrics lookup took longer than {POST_LYRICS_TIMEOUT:.0f}s"
        except MusicAssistantError as err:
            return None, f"lyrics lookup failed ({err})"
        if (onset := lyric_onset(lrc_lyrics)) is not None:
            return onset, ""
        if lrc_lyrics:
            return None, "synced lyrics have no sung line"
        if plain:
            return None, "only unsynced lyrics available, so no vocal timing"
        return None, "no lyrics found"

    async def _analysis_vocal_onset(self, queue_item: QueueItem) -> float | None:
        """Return the track's vocal onset from its stored audio analysis, or None."""
        # the analysis is keyed by the provider-native id of the copy that streams
        if (streamdetails := queue_item.streamdetails) is None:
            return None
        return await self.mass.streams.audio_analysis.get_vocal_onset(
            streamdetails.item_id, streamdetails.provider
        )

    def _post_skipped(self, item_name: str, reason: str) -> None:
        """Log why an opted-in break does not carry over the next track."""
        # INFO: only sections that opted in reach here, and a post that quietly does not
        # happen looks the same as one that was never enabled
        self.logger.info("AI Radio post skipped on %s: %s", item_name, reason)
