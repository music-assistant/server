"""
Live sources that play on a player: the streams players fetch of them, and their raw PCM.

Every stream of a source selects it on its plugin, and releases it when the stream ends.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing, suppress
from typing import TYPE_CHECKING
from uuid import uuid4

from aiohttp import web
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.errors import AudioError, MediaNotFoundError

from music_assistant.constants import DEFAULT_STREAM_HEADERS, DLNA_CONTENT_FEATURES_REALTIME
from music_assistant.controllers.streams.constants import (
    DECLARED_STREAM_LENGTH_SECONDS,
    STREAM_HEAD_START,
    PacingProfile,
    output_pacing_args,
)
from music_assistant.controllers.streams.errors import AudioSourceSupersededError, root_cause
from music_assistant.controllers.streams.file_stream import is_connected
from music_assistant.controllers.streams.hls_stream import PLAYLIST_NAME
from music_assistant.controllers.streams.kept_streams import KeptStreamKey, KeptStreams
from music_assistant.controllers.streams.live_hls_stream import (
    LIVE_SOURCE_IDLE_TIMEOUT,
    LiveHlsStream,
)
from music_assistant.helpers.audio import (
    audio_source_head_start,
    calculate_content_length,
    create_streaming_wave_header,
    get_mime_type,
)
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    request_priority,
    set_request_priority,
)
from music_assistant.helpers.util import sanitize_http_header_value
from music_assistant.models.media_capabilities import AudioSourceMixin, AudioSourceRefusedError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.player import PlayerMedia
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.players import PlayerController
    from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession
    from music_assistant.controllers.streams.controller import StreamsController, _IcyFraming
    from music_assistant.models.player_protocol import PlayerProtocol


def _audio_source_headers(source_name: str, output_format_str: str) -> dict[str, str]:
    """
    Return the response headers for a live audio source stream.

    Live sources are sender-paced, so they always advertise the realtime DLNA
    flags. ``icy-name`` is sanitized of every control character, not just
    newlines, because aiohttp rejects the rest as a header injection attempt.

    :param source_name: Name of the source as shown on the player it plays on.
    :param output_format_str: Output format to derive the content type from.
    """
    return {
        **DEFAULT_STREAM_HEADERS,
        "icy-name": sanitize_http_header_value(source_name),
        "contentFeatures.dlna.org": DLNA_CONTENT_FEATURES_REALTIME,
        "Content-Type": get_mime_type(output_format_str),
    }


async def _wav_passthrough_stream(
    audio_input: AsyncGenerator[bytes], output_format: AudioFormat
) -> AsyncGenerator[bytes]:
    """
    Yield a WAV header followed by raw PCM bytes from ``audio_input``.

    Closes ``audio_input`` when this generator is closed, so a provider waiting in
    its own finally to release a claim is not left until garbage collection - a
    reconnect would otherwise block on a claim nobody is holding on purpose.

    :param audio_input: The PCM stream to pass through.
    :param output_format: Format the WAV header should describe.
    """
    async with aclosing(audio_input):
        yield create_streaming_wave_header(output_format)
        async for chunk in audio_input:
            yield chunk


class AudioSourceStream:
    """A live source selected for one raw PCM consumer, with its stream details resolved."""

    def __init__(
        self,
        streams: StreamsController,
        session: AudioSourceSession,
        provider: AudioSourceMixin,
        streamdetails: StreamDetails,
        playback_session_id: str,
        stream_session_id: str,
    ) -> None:
        """Initialize instance."""
        self.streamdetails = streamdetails
        self._streams = streams
        self._session = session
        self._provider = provider
        self._playback_session_id = playback_session_id
        self._stream_session_id = stream_session_id
        self._serving = False
        self._closed = False

    def stream(self, pcm_format: AudioFormat) -> AsyncGenerator[bytes]:
        """
        Stream the source as raw PCM, releasing it when the stream ends.

        :param pcm_format: The PCM format the consumer wants.
        """
        return self._streams._count_as_output_stream(self._iter_pcm(pcm_format))

    async def aclose(self) -> None:
        """Release the source, and take it off its player when it never streamed."""
        if self._closed:
            return
        self._closed = True
        await self._streams._live_sources._close_audio_source(
            self._session,
            self._provider,
            self._playback_session_id,
            self._stream_session_id,
            served=self._serving,
        )

    async def _iter_pcm(self, pcm_format: AudioFormat) -> AsyncGenerator[bytes]:
        session = self._session
        players = self._streams.mass.players
        self._serving = True
        try:
            async with aclosing(
                self._streams.audio.get_audio_source_stream(
                    streamdetails=self.streamdetails,
                    pcm_format=pcm_format,
                    raise_on_error=False,
                    display_name=players.get_audio_source_name(session.source, session.player_id),
                    source_session=session,
                    stream_session_id=self._stream_session_id,
                )
            ) as source_pcm:
                async for chunk in source_pcm:
                    if not _stream_owns_session(
                        players, session, self._playback_session_id, self._stream_session_id
                    ):
                        break
                    yield chunk
        finally:
            await self.aclose()


class LiveSources:
    """The live sources that play on a player, and the streams players fetch of them."""

    def __init__(self, streams: StreamsController) -> None:
        """
        Initialize the live sources.

        :param streams: The streams controller that serves the live sources.
        """
        self.streams = streams
        self.mass = streams.mass
        # The live HLS streams players fetch of live sources
        self._live_source_streams: KeptStreams[LiveHlsStream] = KeptStreams()

    async def serve_audio_source_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream a live AudioSource playing on a player."""
        self.streams._log_request(request)
        # what a stream request asks of a provider is playback
        set_request_priority(RequestPriority.HIGH)
        session, player, prov = self._resolve_audio_source_request(request)
        if "hls_part" in request.match_info:
            return await self._serve_live_source(request, session, player)
        playback_session_id = session.playback_session_id
        # the session's own player, never the url's: the consuming player differs for
        # protocol and group members, and the claim belongs to the owner
        source_player_id = session.player_id

        # A renderer probing with HEAD must not trigger the selection side effects
        # on_source_selected fires (stopping the previous player, redirecting a
        # disallowed switch), so answer it without touching the plugin.
        if request.method != "GET":
            return await self._serve_audio_source_head(request, session, player)

        stream_session_id = uuid4().hex
        # select inside the try: a plugin that claims the source and then raises must
        # still get its release
        serving = False
        try:
            try:
                await self._select_audio_source(
                    session,
                    prov,
                    stream_session_id,
                    # deliberately the owner, as on_source_selected documents for a live source
                    # on its own route: the url's player can be an ephemeral protocol bridge
                    # whose id is invalid by then
                    player_id=source_player_id,
                    consumer_id=player.protocol_id,
                )
                if not self.mass.players.audio_sources.claim(
                    session, playback_session_id, stream_session_id
                ):
                    raise web.HTTPNotFound(reason="AudioSource session was superseded")
            except AudioSourceRefusedError as err:
                # the plugin refuses this player (e.g. it just redirected playback
                # elsewhere); a 404 makes the renderer drop the connection instead of
                # retrying a 500 as transient
                raise web.HTTPNotFound(reason=str(err)) from err

            if (streamdetails := session.streamdetails) is None:
                try:
                    streamdetails = await prov.get_stream_details(
                        session.source_id, MediaType.AUDIO_SOURCE
                    )
                except Exception as err:
                    self.streams.logger.error(
                        "Failed to get streamdetails for AudioSource %s: %s",
                        session.source_id,
                        err,
                    )
                    raise web.HTTPNotFound(reason="Failed to get stream details") from err
                session.attach_streamdetails(streamdetails)

            resp, audio_bytes = await self._prepare_audio_source_stream(
                request=request,
                player=player,
                session=session,
                streamdetails=streamdetails,
                provider=prov,
                stream_session_id=stream_session_id,
            )
            serving = True
            self.streams._active_output_streams += 1
            try:
                async with (
                    aclosing(audio_bytes),
                    # a silent source yields no chunk: the ticks let a stop end it meanwhile
                    aclosing(_chunks_with_idle_ticks(audio_bytes, interval=1)) as chunks,
                ):
                    async for chunk in chunks:
                        if not _stream_owns_session(
                            self.mass.players, session, playback_session_id, stream_session_id
                        ):
                            self.streams.logger.debug(
                                "Ending stream for %s: a newer request took the source over",
                                session.source.name,
                            )
                            break
                        if chunk is None:
                            if not is_connected(request):
                                break
                            continue
                        try:
                            await resp.write(chunk)
                        except ConnectionError:
                            break
            except AudioError as err:
                # the response is already being written: raising answers one that is
                # long gone, which aiohttp logs as an unhandled traceback
                self.streams.logger.error(
                    "Error streaming %s to %s: %s",
                    session.source.name,
                    player.display_name,
                    root_cause(err),
                )
                # aiohttp relays the 'Connection: close' we advertise without applying it -
                # so the player waits out a stream that already ended
                resp.force_close()
            finally:
                self.streams._active_output_streams -= 1
            return resp
        finally:
            await self._close_audio_source(
                session, prov, playback_session_id, stream_session_id, served=serving
            )

    async def open_audio_source_stream(
        self, media: PlayerMedia, consumer_player_id: str
    ) -> AudioSourceStream | None:
        """
        Select the live source ``media`` plays, so a raw PCM consumer can pick its format.

        The caller streams the result, or releases it with ``aclose`` when it does not.

        :param media: The media about to be played.
        :param consumer_player_id: The id of the output protocol that will consume the stream.
        :return: None when ``media`` is not a live source playing on a player.
        :raises AudioSourceRefusedError: When the plugin of the source refuses this consumer.
        :raises AudioError: When the session is unknown or was superseded, or its provider is
            not available.
        """
        if not (session := self.get_live_audio_source_session(media)):
            return None
        return await self._open_audio_source_stream(session, consumer_player_id)

    def release_live_source_streams(self, player_id: str) -> None:
        """
        Release the live HLS streams of the live source of a player, which unselects it.

        :param player_id: The player whose live source streams to release.
        """
        self._live_source_streams.release(player_id, None)

    def get_live_audio_source_session(self, media: PlayerMedia) -> AudioSourceSession | None:
        """Return the session of the live source ``media`` plays on a player, if it is one."""
        if (
            media.media_type != MediaType.AUDIO_SOURCE
            or media.queue_item_id
            or not media.source_id
            or not (session := self.mass.players.audio_sources.get(media.source_id))
        ):
            return None
        if media.queue_session_id != session.playback_session_id:
            # a stale request from a superseded session must not attach to the one
            # playing now; the http route rejects the same mismatch with a 404
            raise AudioError(f"Unknown (or invalid) audio source session: {media.queue_session_id}")
        return session

    async def get_audio_source_session_stream(
        self,
        session: AudioSourceSession,
        pcm_format: AudioFormat,
        consumer_player_id: str,
    ) -> AsyncGenerator[bytes]:
        """
        Stream a live source to a consumer that takes raw PCM rather than the http url.

        AirPlay, Snapcast, universal groups and the MSX bridge all consume PCM directly,
        so they never reach the http route and need the plugin lifecycle fired here
        instead — those hooks are what claim and release the source and kick acquisition
        side effects into life.

        :param session: The live source session playing on its owner.
        :param pcm_format: The PCM format the consumer wants.
        :param consumer_player_id: The player consuming this stream, which is not
            necessarily the one that owns the source.
        """
        source_stream = await self._open_audio_source_stream(session, consumer_player_id)
        async with aclosing(source_stream.stream(pcm_format)) as chunks:
            async for chunk in chunks:
                yield chunk

    def _resolve_audio_source_request(
        self, request: web.Request
    ) -> tuple[AudioSourceSession, PlayerProtocol, AudioSourceMixin]:
        """
        Resolve a source stream request to its session, consuming player and provider.

        :param request: The stream request to resolve.
        :raises web.HTTPNotFound: When any of the three is gone, or the url names a
            session that is no longer the one playing.
        """
        source_player_id = request.match_info["source_player_id"]
        player_id = request.match_info["player_id"]
        session_id = request.match_info["session_id"]
        session = self.mass.players.audio_sources.get(source_player_id)
        if session is None:
            raise web.HTTPNotFound(reason=f"No audio source playing on {source_player_id}")
        if session_id != session.playback_session_id:
            raise web.HTTPNotFound(reason=f"Unknown (or invalid) session: {session_id}")
        if not (player := self.mass.players.get_output_protocol(player_id)):
            raise web.HTTPNotFound(reason=f"Unknown Player: {player_id}")
        prov = self.mass.get_provider(session.provider_instance_id)
        if not isinstance(prov, AudioSourceMixin):
            raise web.HTTPNotFound(
                reason=f"AudioSource provider {session.provider_instance_id} unavailable"
            )
        return session, player, prov

    async def _release_unstarted_audio_source(
        self, session: AudioSourceSession, playback_session_id: str
    ) -> None:
        """
        Take a source that never started off the player holding it.

        Without this the player goes on publishing a source that never played, with
        its own queue held inactive behind it. Run it as a task of its own: it waits
        for the player's lock, which the command that started the source can still
        hold while its consumer waits for the stream.

        :param session: The session whose stream failed before any audio flowed.
        :param playback_session_id: Playback session active when stream setup started.
        """
        current_session = self.mass.players.audio_sources.get(session.player_id)
        if (
            current_session is not session
            or current_session.playback_session_id != playback_session_id
        ):
            # already superseded, so it is not ours to release
            return
        self.streams.logger.debug(
            "AudioSource %s never started on player %s, releasing it",
            session.source_id,
            session.player_id,
        )
        try:
            await self.mass.players.deselect_source(
                session.player_id,
                provider_instance_id=session.provider_instance_id,
                source_id=session.source_id,
                playback_session_id=playback_session_id,
            )
        except Exception:
            # deselect_source already absorbs the expected stop failures, so anything
            # arriving here is a defect worth a trail rather than a silent half-cleanup
            self.streams.logger.warning(
                "Failed to release AudioSource %s on player %s",
                session.source_id,
                session.player_id,
                exc_info=True,
            )

    async def _serve_audio_source_head(
        self, request: web.Request, session: AudioSourceSession, player: PlayerProtocol
    ) -> web.StreamResponse:
        """
        Answer a HEAD probe for a live audio source without touching its provider.

        :param request: The probe to answer.
        :param session: The session whose source is being probed.
        :param player: The player probing the stream.
        """
        head_fmt = request.match_info["fmt"]
        if ContentType.try_parse(head_fmt).is_pcm():
            # most DLNA renderers pick a decoder from the HEAD content type and
            # cannot handle raw PCM
            head_fmt = ContentType.WAV.value
        source_name = self._audio_source_name(session, player)
        resp = web.StreamResponse(
            status=200, reason="OK", headers=_audio_source_headers(source_name, head_fmt)
        )
        await resp.prepare(request)
        return resp

    async def _prepare_audio_source_stream(
        self,
        request: web.Request,
        player: PlayerProtocol,
        session: AudioSourceSession,
        streamdetails: StreamDetails,
        provider: AudioSourceMixin,
        stream_session_id: str,
    ) -> tuple[web.StreamResponse, AsyncGenerator[bytes]]:
        """
        Open the response for a live audio source and build the audio behind it.

        :param request: The stream request being answered.
        :param player: The player consuming this stream.
        :param session: The session whose source is being streamed.
        :param streamdetails: The stream details resolved for that source.
        :param provider: Provider delivering the live source.
        :param stream_session_id: Token of the stream request that claimed the session.
        :return: The prepared response and the encoded audio to write to it.
        """
        pcm_format, output_format = await self._audio_source_formats(request, player, streamdetails)
        source_name = self._audio_source_name(session, player)
        # a player that shows the titles inside a stream follows what the source plays
        icy = (
            self.streams._icy_title_framing(
                request, lambda: _audio_source_title(session, source_name)
            )
            if player.shows_stream_titles
            else None
        )
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                **(icy.headers if icy else {}),
                **_audio_source_headers(source_name, output_format.output_format_str),
            },
        )
        resp.content_type = get_mime_type(output_format.output_format_str)
        if player.requires_content_length:
            resp.content_length = calculate_content_length(
                output_format, DECLARED_STREAM_LENGTH_SECONDS
            )
        await resp.prepare(request)

        audio_input = self.streams.audio.get_audio_source_stream(
            streamdetails=streamdetails,
            pcm_format=pcm_format,
            raise_on_error=False,
            display_name=source_name,
            source_session=session,
            stream_session_id=stream_session_id,
        )
        if head_start := player.live_stream_head_start(output_format.content_type):
            audio_input = audio_source_head_start(audio_input, pcm_format, head_start)
        filter_params = self.streams.audio.get_player_output_plan(
            protocol_id=player.protocol_id,
            input_format=pcm_format,
            output_format=output_format,
            shared_player_ids=player.group_members,
            queue_id=session.player_id,
            session_id=session.playback_session_id,
        ).filter_params
        self._update_audio_source_processing_context(session, provider)
        if (
            output_format.content_type == ContentType.WAV
            and not filter_params
            and output_format.sample_rate == pcm_format.sample_rate
            and output_format.bit_depth == pcm_format.bit_depth
            and output_format.channels == pcm_format.channels
        ):
            # the player takes the source's exact PCM, so skip the encode ffmpeg and
            # its buffer latency and send a WAV header with the raw bytes
            audio_bytes = _wav_passthrough_stream(audio_input, output_format)
        else:
            audio_bytes = get_ffmpeg_stream(
                audio_input=audio_input,
                input_format=pcm_format,
                output_format=output_format,
                filter_params=filter_params,
                # keep the encode stage from reading further ahead than it needs to: a live
                # source's latency is whatever is buffered between it and the player
                extra_input_args=output_pacing_args(PacingProfile.LOW_LATENCY),
            )
        return resp, _with_stream_titles(audio_bytes, icy) if icy else audio_bytes

    async def _audio_source_formats(
        self, request: web.Request, player: PlayerProtocol, streamdetails: StreamDetails
    ) -> tuple[AudioFormat, AudioFormat]:
        """
        Return the PCM format a live source is read in for a request, and the format it is sent in.

        :param request: The stream request being answered.
        :param player: The player consuming the stream.
        :param streamdetails: The stream details resolved for the source.
        """
        pcm_format = await self.streams.audio.select_pcm_format(
            player=player,
            streamdetails=streamdetails,
            crossfade_enabled=False,
            overlay_active=False,
        )
        output_format = await self.streams.audio.get_output_format(
            output_format_str=request.match_info["fmt"],
            player=player,
            content_sample_rate=pcm_format.sample_rate,
            content_bit_depth=pcm_format.bit_depth,
            media_type=MediaType.AUDIO_SOURCE,
        )
        return pcm_format, output_format

    def _audio_source_name(self, session: AudioSourceSession, player: PlayerProtocol) -> str:
        """
        Return the name of the source of a session as shown on the player fetching its stream.

        :param session: The session whose source is streamed.
        :param player: The protocol fetching the stream.
        """
        shown_on = player.player.player_id if player.player else session.player_id
        return self.mass.players.get_audio_source_name(session.source, shown_on)

    async def _open_audio_source_stream(
        self, session: AudioSourceSession, consumer_player_id: str
    ) -> AudioSourceStream:
        """
        Select a live source for a consumer and return its stream.

        :param session: The session of the live source playing on a player.
        :param consumer_player_id: The id of the output protocol that will consume the stream.
        :raises AudioSourceRefusedError: When the plugin of the source refuses this consumer.
        :raises AudioSourceSupersededError: When the session was superseded.
        :raises AudioError: When the provider is not available.
        """
        prov = self.mass.get_provider(session.provider_instance_id)
        if not isinstance(prov, AudioSourceMixin):
            raise AudioError(
                f"AudioSource provider {session.provider_instance_id} is not available"
            )
        playback_session_id = session.playback_session_id
        stream_session_id = uuid4().hex
        opened = False
        try:
            await self._select_audio_source(
                session,
                prov,
                stream_session_id,
                player_id=consumer_player_id,
                consumer_id=consumer_player_id,
            )
            if not self.mass.players.audio_sources.claim(
                session, playback_session_id, stream_session_id
            ):
                raise AudioSourceSupersededError("AudioSource session was superseded")
            if (streamdetails := session.streamdetails) is None:
                with request_priority(RequestPriority.HIGH):
                    streamdetails = await prov.get_stream_details(
                        session.source_id, MediaType.AUDIO_SOURCE
                    )
                session.attach_streamdetails(streamdetails)
            self._update_audio_source_processing_context(session, prov)
            opened = True
        finally:
            if not opened:
                await self._close_audio_source(
                    session, prov, playback_session_id, stream_session_id, served=False
                )
        return AudioSourceStream(
            self.streams, session, prov, streamdetails, playback_session_id, stream_session_id
        )

    async def _select_audio_source(
        self,
        session: AudioSourceSession,
        provider: AudioSourceMixin,
        stream_session_id: str,
        *,
        player_id: str,
        consumer_id: str,
    ) -> None:
        """
        Select a live source on its plugin for one stream request.

        Release it with ``_close_audio_source`` and the same token, also when this raises:
        the plugin may claim the source before it refuses.

        :param session: The session of the live source.
        :param provider: The provider of the source.
        :param stream_session_id: A fresh token for this stream request.
        :param player_id: The player the plugin is told the source is selected for.
        :param consumer_id: The output protocol that requested the stream, logged on a refusal.
        :raises AudioSourceRefusedError: When the plugin refuses the request, or reports the
            source gone.
        """
        try:
            await provider.on_source_selected(
                session.source_id, player_id, session.player_id, stream_session_id
            )
        except RuntimeError as err:
            # the plugin refuses this consumer, e.g. it just redirected playback
            self.streams.logger.info(
                "AudioSource %s aborted stream for player %s: %s",
                session.source_id,
                consumer_id,
                err,
            )
            raise AudioSourceRefusedError(str(err)) from err
        except MediaNotFoundError as err:
            self.streams.logger.info(
                "AudioSource %s is not available for player %s: %s",
                session.source_id,
                consumer_id,
                err,
            )
            raise AudioSourceRefusedError(str(err)) from err

    async def _close_audio_source(
        self,
        session: AudioSourceSession,
        provider: AudioSourceMixin,
        playback_session_id: str,
        stream_session_id: str,
        *,
        served: bool,
    ) -> None:
        """
        Unselect a live source for a consumer; take it off its player when it never streamed.

        :param session: The session of the live source.
        :param provider: The provider of the source.
        :param playback_session_id: Playback session active when the stream was opened.
        :param stream_session_id: The stream session the source was selected for.
        :param served: Whether the consumer started to stream the source.
        """
        try:
            await provider.on_source_unselected(
                session.source_id, session.player_id, stream_session_id
            )
        except Exception:
            self.streams.logger.warning(
                "on_source_unselected raised for provider %s source %s player %s",
                provider.instance_id,
                session.source_id,
                session.player_id,
                exc_info=True,
            )
        if not served:
            self.mass.create_task(
                self._release_unstarted_audio_source(session, playback_session_id),
                task_name=f"release_unstarted_audio_source_{session.player_id}",
            )

    async def _serve_live_source(
        self, request: web.Request, session: AudioSourceSession, player: PlayerProtocol
    ) -> web.StreamResponse:
        """
        Answer a request for a part of a live source as a live HLS stream.

        The stream starts with a request for its playlist, which selects the source for as
        long as the stream runs. A request for the playlist after a player got its end, as when
        the player loads the source again, or after the stream ended for want of requests, as
        when the player resumes a pause from its own app, gets a new stream.

        :param request: The request of the player.
        :param session: The session whose source is streamed.
        :param player: The player that fetches the stream.
        """
        url_player_id = request.match_info["player_id"]
        key = KeptStreamKey(session.playback_session_id, session.player_id, session.source_id, 0)
        live = self._live_source_streams.get(url_player_id, key)
        if (
            (live is None or live.played_out or not live.wanted())
            and request.method == "GET"
            and request.match_info["hls_part"] == PLAYLIST_NAME
        ):
            if live is not None:
                live.close()
            try:
                # the plugin is told the owner as the player, as on the stream route, and a
                # refusal is logged with it (the stream route logs the consuming protocol)
                source_stream = await self._open_audio_source_stream(session, session.player_id)
            except (AudioSourceRefusedError, AudioSourceSupersededError) as err:
                # logged where the source refused; a superseded session is no error, as on
                # the stream route
                raise web.HTTPNotFound(reason=str(err)) from err
            except Exception as err:
                self.streams.logger.error(
                    "Failed to open AudioSource %s for %s: %s",
                    session.source_id,
                    player.display_name,
                    err,
                )
                raise web.HTTPNotFound(reason=str(err)) from err
            try:
                pcm_format, output_format = await self._audio_source_formats(
                    request, player, source_stream.streamdetails
                )
            except BaseException:
                await source_stream.aclose()
                raise
            playback_session_id = session.playback_session_id
            live = LiveHlsStream(
                output_format.sample_rate,
                STREAM_HEAD_START[PacingProfile.LOW_LATENCY],
                lambda: (
                    self.mass.players.audio_sources.get(session.player_id) is session
                    and session.playback_session_id == playback_session_id
                ),
                self.streams.logger,
                window=True,
                idle_timeout=LIVE_SOURCE_IDLE_TIMEOUT,
            )
            self._live_source_streams.add(url_player_id, key, live)
            live.start(
                self._encode_live_source(
                    live, source_stream, session, player, pcm_format, output_format
                )
            )
        return await self.streams._serve_live_part(request, live)

    async def _encode_live_source(
        self,
        live: LiveHlsStream,
        source_stream: AudioSourceStream,
        session: AudioSourceSession,
        player: PlayerProtocol,
        pcm_format: AudioFormat,
        output_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """
        Encode a live source as a live HLS stream, for as long as the stream runs.

        :param live: The live HLS stream.
        :param source_stream: The selected source, released when the stream ends.
        :param session: The session whose source is streamed.
        :param player: The player that fetches the stream.
        :param pcm_format: PCM format the source is read in.
        :param output_format: Format of the stream.
        """
        audio_input = source_stream.stream(pcm_format)
        if head_start := player.live_stream_head_start(output_format.content_type):
            audio_input = audio_source_head_start(audio_input, pcm_format, head_start)
        encode = self.streams._encode_live(
            live,
            audio_input,
            player,
            pcm_format,
            output_format,
            queue_id=session.player_id,
            session_id=session.playback_session_id,
        )
        try:
            async with aclosing(encode) as encoded:
                async for chunk in encoded:
                    yield chunk
        except AudioError as err:
            self.streams.logger.error(
                "Error streaming %s to %s: %s",
                session.source.name,
                player.display_name,
                root_cause(err),
            )
        finally:
            # a source whose stream never started is released here
            await source_stream.aclose()

    def _update_audio_source_processing_context(
        self,
        session: AudioSourceSession,
        provider: AudioSourceMixin,
    ) -> None:
        """
        Publish source-owned processing for a live AudioSource.

        :param session: Active source session to publish.
        :param provider: Provider delivering the live source.
        """
        if session.streamdetails is None:
            return
        self.streams.audio_processing.update_source_context(
            session.player_id,
            session.playback_session_id,
            crossfade_enabled=provider.delivers_crossfaded_audio(session.streamdetails),
            volume_normalization_enabled=provider.delivers_normalized_audio(session.streamdetails),
        )


def _audio_source_title(session: AudioSourceSession, source_name: str) -> str:
    """
    Return the title a stream shows for what a live source plays now.

    :param session: The session whose source is streamed.
    :param source_name: The name of the source, shown while it reports no title.
    """
    metadata = session.stream_metadata
    if metadata is None or not metadata.title:
        return source_name
    return f"{metadata.artist} - {metadata.title}" if metadata.artist else metadata.title


async def _with_stream_titles(
    audio_bytes: AsyncGenerator[bytes], icy: _IcyFraming
) -> AsyncGenerator[bytes]:
    """
    Yield the audio of a stream with its titles framed in.

    :param audio_bytes: The encoded audio of the stream.
    :param icy: The framing that puts the titles in.
    """
    async with aclosing(audio_bytes):
        async for chunk in audio_bytes:
            for part in icy.frame(chunk):
                yield part


async def _chunks_with_idle_ticks(
    chunks: AsyncGenerator[bytes], interval: float
) -> AsyncGenerator[bytes | None]:
    """
    Yield the chunks of a stream, and None for every interval in which no chunk arrived.

    Close this generator before the stream: closing it cancels a read still pending. Every
    chunk is read in a task of its own, so the stream must not hold a timeout or a context
    variable from one chunk to the next.

    :param chunks: The stream to read.
    :param interval: Seconds without a chunk after which None is yielded.
    """
    next_chunk: asyncio.Future[bytes] | None = None
    try:
        while True:
            if next_chunk is None:
                next_chunk = asyncio.ensure_future(anext(chunks))
            await asyncio.wait({next_chunk}, timeout=interval)
            if not next_chunk.done():
                yield None
                continue
            read, next_chunk = next_chunk, None
            try:
                chunk = read.result()
            except StopAsyncIteration:
                return
            yield chunk
    finally:
        if next_chunk is not None:
            # a stream can not be closed while a read of it runs
            next_chunk.cancel()
            with suppress(asyncio.CancelledError):
                await next_chunk


def _stream_owns_session(
    players: PlayerController,
    session: AudioSourceSession,
    playback_session_id: str,
    stream_session_id: str,
) -> bool:
    """
    Return whether a stream request still owns the session of the live source it claimed.

    :param players: The player controller that holds the live source sessions.
    :param session: The session the stream request claimed.
    :param playback_session_id: Playback session active when the stream was opened.
    :param stream_session_id: The token the stream request claimed the session with.
    """
    return (
        players.audio_sources.get(session.player_id) is session
        and session.playback_session_id == playback_session_id
        and session.stream_session_id == stream_session_id
    )
