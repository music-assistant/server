"""
Tests for the stream route a live source playing on a player is served from.

The url carries the session it was built for, so a renderer that reconnects after the
player moved on is turned away rather than being handed whatever is playing now. The
same holds for the direct-PCM consumers, which never reach the route at all.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from aiohttp import web
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.errors import AudioError, MediaNotFoundError
from music_assistant_models.media_items import AudioFormat, AudioSource

from music_assistant.constants import IcyMetadata
from music_assistant.controllers.players.audio_source_sessions import (
    AudioSourceSession,
    AudioSourceSessions,
)
from music_assistant.controllers.players.audio_sources import PlayerAudioSourcesMixin
from music_assistant.controllers.players.state_updates import PLAYER_UPDATE_DEBOUNCE
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.constants import (
    LIVE_SOURCE_INPUT_BURST,
    LIVE_SOURCE_NO_INPUT_BURST,
    PacingProfile,
    output_pacing_args,
)
from music_assistant.controllers.streams.live_sources import LiveSources
from music_assistant.helpers.audio import calculate_content_length, get_mime_type
from music_assistant.models.media_capabilities import AudioSourceRefusedError
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import PlaybackQuirk
from music_assistant.models.plugin import PluginProvider
from tests.common import pass_live_dsp_through

OWNER_ID = "player_1"
CONSUMER_ID = "spb_bridge_1"
INSTANCE_ID = "spotify_connect--abc"


def _session(player_id: str = OWNER_ID) -> AudioSourceSession:
    return AudioSourceSession(
        player_id=player_id,
        source=AudioSource(
            item_id="main", provider=INSTANCE_ID, name="Spotify Connect", provider_mappings=set()
        ),
        provider_instance_id=INSTANCE_ID,
    )


class _SessionStore(PlayerAudioSourcesMixin):
    """Real session bookkeeping for the mocked player controller."""

    def __init__(self) -> None:
        self.mass = MagicMock()
        # the sessions reach this stand-in as the players controller
        self.mass.players = self
        self.audio_sources = AudioSourceSessions(self.mass)
        self.logger = MagicMock()
        self.updated_players: list[str] = []

    def get_player(self, *_args: object) -> Any:
        """Return a player for any id."""
        return MagicMock()

    def trigger_player_update(
        self,
        player_id: str,
        force_update: bool = False,
        debounce_delay: float = PLAYER_UPDATE_DEBOUNCE,
    ) -> None:
        """Record that a player update was signalled."""
        self.updated_players.append(player_id)


def _controller(
    session: AudioSourceSession | None,
) -> tuple[Any, MagicMock, MagicMock, _SessionStore]:
    """
    Build a bare streams controller whose player controller holds ``session``.

    The consumer is the protocol that fetches the stream; the player the session plays on
    is no group that shares one stream with its members.
    """
    ctrl = StreamsController.__new__(StreamsController)
    ctrl.mass = MagicMock()
    # tasks start eagerly, as in production: a source taken off a player whose lock is free
    # is released before the call that released it returns
    ctrl.mass.create_task = MagicMock(
        side_effect=lambda coro, **_kwargs: asyncio.Task(
            coro, loop=asyncio.get_running_loop(), eager_start=True
        )
    )
    ctrl.logger = MagicMock()
    ctrl._active_output_streams = 0
    # a truthy MagicMock here would send _log_request down the verbose path
    ctrl.logger.isEnabledFor = MagicMock(return_value=False)
    provider = MagicMock(spec=PluginProvider)
    provider.instance_id = INSTANCE_ID
    provider.on_source_selected = AsyncMock()
    provider.on_source_unselected = AsyncMock()
    provider.delivers_crossfaded_audio.return_value = True
    provider.delivers_normalized_audio.return_value = False
    ctrl.mass.get_provider = MagicMock(return_value=provider)
    store = _SessionStore()
    if session is not None:
        store.audio_sources._source_sessions[session.player_id] = session
    ctrl.mass.players.audio_sources.get = store.audio_sources.get
    ctrl.mass.players.audio_sources.claim = store.audio_sources.claim
    ctrl.mass.players.get_audio_source_name = store.get_audio_source_name
    player = MagicMock()
    player.protocol_id = CONSUMER_ID
    player.playback_quirks = set()
    # a player that shows the titles in a stream gets them framed into its audio
    player.icy_metadata = IcyMetadata.DISABLED
    ctrl.mass.players.get_output_protocol = MagicMock(return_value=player)
    owner = MagicMock(player_id=OWNER_ID)
    owner.own_protocol.get_shared_stream.return_value = None
    ctrl.mass.players.get_player = MagicMock(return_value=owner)
    ctrl.mass.players.deselect_source = AsyncMock()
    ctrl.audio_processing = MagicMock()
    ctrl._live_sources = LiveSources(ctrl)
    return ctrl, provider, player, store


def _request(*, session_id: str, source_player_id: str = OWNER_ID) -> Any:
    return SimpleNamespace(
        method="GET",
        match_info={
            "session_id": session_id,
            "source_player_id": source_player_id,
            "player_id": CONSUMER_ID,
        },
        # the request logger reads these off every request it is handed
        path=f"/source/{session_id}/{source_player_id}/{CONSUMER_ID}.flac",
        remote="10.0.0.5",
        version=SimpleNamespace(major=1, minor=1),
        headers={},
    )


def _assert_selected_and_released_per_request(
    provider: MagicMock, session: AudioSourceSession, player_id: str, requests: int
) -> None:
    """
    Assert that each request selected the source with a fresh token and released it with it.

    :param provider: The plugin of the source.
    :param session: The session of the source, playing on its owner.
    :param player_id: The player id each selection tells the plugin.
    :param requests: How many requests ran, one after the other.
    """
    tokens = [selected.args[3] for selected in provider.on_source_selected.await_args_list]
    assert len(tokens) == len(set(tokens)) == requests
    assert all(re.fullmatch("[0-9a-f]{32}", token) for token in tokens)
    assert provider.on_source_selected.await_args_list == [
        call(session.source_id, player_id, OWNER_ID, token) for token in tokens
    ]
    # the release names the owner and the token of its own selection, so the plugin can
    # tell it from the release of a request that has superseded it
    assert provider.on_source_unselected.await_args_list == [
        call(session.source_id, OWNER_ID, token) for token in tokens
    ]


def test_the_url_resolves_to_the_session_it_names() -> None:
    """A url carrying the live session's own token resolves to it."""
    session = _session()
    ctrl, provider, player, _store = _controller(session)

    resolved, resolved_player, resolved_prov = ctrl._live_sources._resolve_audio_source_request(
        _request(session_id=session.playback_session_id)
    )

    assert resolved is session
    assert resolved_player is player
    assert resolved_prov is provider


def test_a_url_from_a_superseded_session_is_turned_away() -> None:
    """
    A renderer reconnecting with a stale token gets a 404, not the current source.

    The token is what separates the session the url was built for from whatever the
    player happens to be playing now.
    """
    ctrl, _provider, _player, _store = _controller(_session())

    with pytest.raises(web.HTTPNotFound):
        ctrl._live_sources._resolve_audio_source_request(_request(session_id="a-token-from-before"))


def test_a_url_for_a_player_playing_nothing_is_turned_away() -> None:
    """Without a session there is nothing to serve."""
    ctrl, _provider, _player, _store = _controller(None)

    with pytest.raises(web.HTTPNotFound):
        ctrl._live_sources._resolve_audio_source_request(_request(session_id="anything"))


async def test_a_url_whose_source_provider_is_gone_is_turned_away_without_an_error() -> None:
    """A source whose provider is gone gets a 404 that is logged at debug level only."""
    session = _session()
    ctrl, _provider, _player, _store = _controller(session)
    ctrl.mass.get_provider = MagicMock(return_value=None)
    request = _request(session_id=session.playback_session_id)
    reason = f"AudioSource provider {INSTANCE_ID} unavailable"

    with pytest.raises(web.HTTPNotFound, match=reason):
        await ctrl.serve_audio_source_stream(request)

    ctrl.logger.debug.assert_any_call("Refusing %s request to %s: %s", "GET", request.path, reason)
    ctrl.logger.error.assert_not_called()
    ctrl.mass.players.deselect_source.assert_not_awaited()


def test_an_unknown_consuming_player_is_turned_away() -> None:
    """The url also names who is consuming, which has to exist."""
    session = _session()
    ctrl, _provider, _player, _store = _controller(session)
    ctrl.mass.players.get_output_protocol = MagicMock(return_value=None)

    with pytest.raises(web.HTTPNotFound):
        ctrl._live_sources._resolve_audio_source_request(
            _request(session_id=session.playback_session_id)
        )


async def test_a_head_probe_does_not_trigger_the_plugin() -> None:
    """
    A renderer probing with HEAD must not fire the selection side effects.

    on_source_selected stops the previous player and can redirect a disallowed
    switch — none of which a probe should cause.
    """
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    ctrl._live_sources._serve_audio_source_head = AsyncMock(return_value="head-response")
    request = _request(session_id=session.playback_session_id)
    request.method = "HEAD"

    result = await ctrl.serve_audio_source_stream(request)

    assert result == "head-response"
    provider.on_source_selected.assert_not_awaited()


@pytest.mark.parametrize(
    ("fetching_player", "shown_on"),
    [("living_room", "living_room"), (None, OWNER_ID)],
    ids=["player_of_the_protocol", "protocol_of_no_player"],
)
async def test_the_stream_names_the_source_for_the_player_fetching_it(
    monkeypatch: pytest.MonkeyPatch, fetching_player: str | None, shown_on: str
) -> None:
    """A member fetching the stream of its group gets the name that holds on that member."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    player.player = MagicMock(player_id=fetching_player) if fetching_player else None
    ctrl.mass.players.get_audio_source_name = MagicMock(
        side_effect=lambda source, player_id=None: f"{source.name} on {player_id}"
    )
    response = MagicMock()
    response.prepare = AsyncMock()
    stream_response = MagicMock(return_value=response)
    monkeypatch.setattr(web, "StreamResponse", stream_response)

    await ctrl._live_sources._serve_audio_source_head(
        SimpleNamespace(match_info={"fmt": "flac"}), session, player
    )

    headers = stream_response.call_args.kwargs["headers"]
    assert headers["icy-name"] == f"Spotify Connect on {shown_on}"


async def test_http_output_is_registered_to_the_source_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The HTTP output plan is owned by the live source playback session."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    ctrl.audio = MagicMock()
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S24LE,
        sample_rate=48000,
        bit_depth=24,
        channels=2,
    )
    output_format = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=24,
        channels=2,
    )
    ctrl.audio.select_pcm_format = AsyncMock(return_value=pcm_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_audio_source_stream.return_value = "audio-input"
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    pass_live_dsp_through(ctrl.audio)
    player.group_members = ["member-1"]
    response = MagicMock()
    response.prepare = AsyncMock()
    monkeypatch.setattr(web, "StreamResponse", MagicMock(return_value=response))
    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream",
        MagicMock(return_value="encoded-audio"),
    )
    request = SimpleNamespace(match_info={"fmt": "flac"})

    result = await ctrl._live_sources._prepare_audio_source_stream(
        request,
        player,
        session,
        MagicMock(),
        "tok-1",
    )

    assert result == (response, "encoded-audio")
    assert ctrl.audio.get_audio_source_stream.call_args.kwargs["stream_session_id"] == "tok-1"
    ctrl.audio.get_player_output_plan.assert_called_once_with(
        protocol_id=player.protocol_id,
        input_format=pcm_format,
        output_format=output_format,
        shared_player_ids=player.group_members,
        queue_id=session.player_id,
        session_id=session.playback_session_id,
    )


async def test_the_route_publishes_the_processing_of_the_source_once_it_opened_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the source does to its audio is published once it is opened, before the response."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)
    steps: list[str] = []
    provider.on_source_selected = AsyncMock(side_effect=lambda *_args: steps.append("select"))
    ctrl.audio = MagicMock()
    output_format = AudioFormat(content_type=ContentType.FLAC, sample_rate=48000, bit_depth=24)
    ctrl.audio.select_pcm_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)

    def output_plan(**_kwargs: Any) -> SimpleNamespace:
        steps.append("output plan")
        return SimpleNamespace(filter_params=[])

    ctrl.audio.get_player_output_plan.side_effect = output_plan
    pass_live_dsp_through(ctrl.audio)
    ctrl.audio_processing.update_source_context.side_effect = lambda *_args, **_kwargs: (
        steps.append("source processing")
    )
    response = SimpleNamespace(
        prepare=AsyncMock(side_effect=lambda _request: steps.append("response")),
        write=AsyncMock(),
        content_type=None,
        content_length=None,
    )
    monkeypatch.setattr(web, "StreamResponse", MagicMock(return_value=response))

    async def encoded_audio() -> AsyncGenerator[bytes]:
        yield b"audio"

    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream",
        MagicMock(return_value=encoded_audio()),
    )
    request = _request(session_id=session.playback_session_id)
    request.match_info["fmt"] = "flac"

    await ctrl.serve_audio_source_stream(request)

    assert steps == ["select", "source processing", "response", "output plan"]


async def test_the_route_names_the_source_in_its_logs_as_the_fetching_player_shows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The log lines of the source's own stream name it as the player fetching it shows it."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    player.player = MagicMock(player_id="living_room")
    ctrl.mass.players.get_audio_source_name = MagicMock(
        side_effect=lambda source, player_id=None: f"{source.name} on {player_id}"
    )
    ctrl.audio = MagicMock()
    output_format = AudioFormat(content_type=ContentType.FLAC, sample_rate=48000, bit_depth=24)
    ctrl.audio.select_pcm_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    pass_live_dsp_through(ctrl.audio)
    response = SimpleNamespace(prepare=AsyncMock(), content_type=None, content_length=None)
    monkeypatch.setattr(web, "StreamResponse", MagicMock(return_value=response))
    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream",
        MagicMock(return_value="encoded-audio"),
    )

    await ctrl._live_sources._prepare_audio_source_stream(
        SimpleNamespace(match_info={"fmt": "flac"}), player, session, MagicMock(), "tok-1"
    )

    display_name = ctrl.audio.get_audio_source_stream.call_args.kwargs["display_name"]
    assert display_name == "Spotify Connect on living_room"


@pytest.mark.parametrize("head_start", [1, 0])
async def test_a_player_that_needs_a_head_start_gets_the_live_source_with_one(
    monkeypatch: pytest.MonkeyPatch, head_start: float
) -> None:
    """The head start goes on the source's PCM, before it is passed through; 0 leaves it be."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    ctrl.audio = MagicMock()
    pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
    output_format = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16)
    ctrl.audio.select_pcm_format = AsyncMock(return_value=pcm_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_audio_source_stream.return_value = "audio-input"
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    player.live_stream_head_start.return_value = head_start
    response = SimpleNamespace(prepare=AsyncMock(), content_type=None, content_length=None)
    monkeypatch.setattr(web, "StreamResponse", MagicMock(return_value=response))
    with_head_start = MagicMock(return_value="head-started")
    passthrough = MagicMock(return_value="wav")
    module = "music_assistant.controllers.streams.live_sources"
    monkeypatch.setattr(f"{module}.audio_source_head_start", with_head_start)
    monkeypatch.setattr(f"{module}._pcm_passthrough_stream", passthrough)

    await ctrl._live_sources._prepare_audio_source_stream(
        SimpleNamespace(match_info={"fmt": "wav"}), player, session, MagicMock(), "tok-1"
    )

    player.live_stream_head_start.assert_called_once_with(ContentType.WAV)
    if head_start:
        with_head_start.assert_called_once_with("audio-input", pcm_format, head_start)
        passthrough.assert_called_once_with(
            "head-started", output_format, zero_wav_data_size=False, wav_data_size=None
        )
    else:
        with_head_start.assert_not_called()
        passthrough.assert_called_once_with(
            "audio-input", output_format, zero_wav_data_size=False, wav_data_size=None
        )


@pytest.mark.parametrize(
    ("pcm_content_type", "output_content_type", "header_size"),
    [
        (ContentType.PCM_S24LE, ContentType.WAV, 44),
        # a player that does not read a WAV header
        (ContentType.PCM_S24LE, ContentType.PCM_S24LE, 0),
        # the same depth in another sample format
        (ContentType.PCM_F32LE, ContentType.PCM_S32LE, None),
    ],
)
async def test_a_player_that_takes_the_pcm_of_a_live_source_gets_it_without_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
    pcm_content_type: ContentType,
    output_content_type: ContentType,
    header_size: int | None,
) -> None:
    """The PCM goes out as it comes, after a WAV header only for a WAV; other PCM is encoded."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    ctrl.audio = MagicMock()
    pass_live_dsp_through(ctrl.audio)
    player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)
    bit_depth = 24 if pcm_content_type == ContentType.PCM_S24LE else 32
    pcm_format = AudioFormat(content_type=pcm_content_type, sample_rate=48000, bit_depth=bit_depth)
    output_format = AudioFormat(
        content_type=output_content_type, sample_rate=48000, bit_depth=bit_depth
    )
    ctrl.audio.select_pcm_format = AsyncMock(return_value=pcm_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
    pcm = b"\x01" * 600

    async def _source() -> AsyncGenerator[bytes]:
        yield pcm

    ctrl.audio.get_audio_source_stream.return_value = _source()
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    player.icy_metadata = IcyMetadata.DISABLED
    player.live_stream_head_start.return_value = 0
    response = SimpleNamespace(prepare=AsyncMock(), content_type=None, content_length=None)
    monkeypatch.setattr(web, "StreamResponse", MagicMock(return_value=response))
    encode = MagicMock(return_value="encoded-audio")
    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream", encode
    )

    _resp, audio = await ctrl._live_sources._prepare_audio_source_stream(
        SimpleNamespace(match_info={"fmt": "wav"}), player, session, MagicMock(), "tok-1"
    )

    if header_size is None:
        assert audio == "encoded-audio"
        return
    encode.assert_not_called()
    sent = b"".join([chunk async for chunk in audio])
    assert sent.startswith(b"RIFF") is bool(header_size)
    if header_size:
        assert sent[4:8] == b"\xff" * 4
        assert sent[40:44] == bytes(4)
    assert sent[header_size:] == pcm


class _UnsentStreamResponse(web.StreamResponse):
    """A real response that builds its headers but sends nothing."""

    async def prepare(self, request: Any) -> None:
        """Send nothing."""


async def test_a_live_source_names_each_parameter_of_its_format_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Content-Type of a live source stream is the mime type of its format, as it is."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    ctrl.audio = MagicMock()
    output_format = AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24)
    ctrl.audio.select_pcm_format = AsyncMock(
        return_value=AudioFormat(
            content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24
        )
    )
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    player.icy_metadata = IcyMetadata.DISABLED
    player.live_stream_head_start.return_value = 0
    monkeypatch.setattr(web, "StreamResponse", _UnsentStreamResponse)

    resp, _audio = await ctrl._live_sources._prepare_audio_source_stream(
        SimpleNamespace(match_info={"fmt": "wav"}), player, session, MagicMock(), "tok-1"
    )

    assert resp.headers["Content-Type"] == get_mime_type(output_format.output_format_str)


@pytest.mark.parametrize("requires_content_length", [True, False])
async def test_a_live_source_declares_a_length_to_a_player_that_needs_one(
    monkeypatch: pytest.MonkeyPatch, requires_content_length: bool
) -> None:
    """A player that needs a content length gets one a live source never reaches."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    ctrl.audio = MagicMock()
    output_format = AudioFormat(content_type=ContentType.FLAC, sample_rate=48000, bit_depth=24)
    ctrl.audio.select_pcm_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    pass_live_dsp_through(ctrl.audio)
    player.playback_quirks = (
        {PlaybackQuirk.REQUIRES_CONTENT_LENGTH} if requires_content_length else set()
    )
    response = SimpleNamespace(prepare=AsyncMock(), content_type=None, content_length=None)
    monkeypatch.setattr(web, "StreamResponse", MagicMock(return_value=response))
    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream",
        MagicMock(return_value="encoded-audio"),
    )

    await ctrl._live_sources._prepare_audio_source_stream(
        SimpleNamespace(match_info={"fmt": "flac"}), player, session, MagicMock(), "tok-1"
    )

    never_reached = calculate_content_length(output_format, 12 * 3600)
    assert response.content_length == (never_reached if requires_content_length else None)


async def test_the_encode_of_a_live_source_is_paced_for_low_latency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The encode of a live source reads no further ahead than the low latency pacing allows."""
    session = _session()
    ctrl, _provider, player, _store = _controller(session)
    ctrl.audio = MagicMock()
    output_format = AudioFormat(content_type=ContentType.FLAC, sample_rate=48000, bit_depth=24)
    ctrl.audio.select_pcm_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    pass_live_dsp_through(ctrl.audio)
    response = SimpleNamespace(prepare=AsyncMock(), content_type=None, content_length=None)
    monkeypatch.setattr(web, "StreamResponse", MagicMock(return_value=response))
    encode = MagicMock(return_value="encoded-audio")
    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream", encode
    )

    await ctrl._live_sources._prepare_audio_source_stream(
        SimpleNamespace(match_info={"fmt": "flac"}), player, session, MagicMock(), "tok-1"
    )

    assert encode.call_args.kwargs["extra_input_args"] == output_pacing_args(
        PacingProfile.LOW_LATENCY
    )


def test_a_direct_pcm_request_from_a_superseded_session_is_refused() -> None:
    """
    The PCM consumers are held to the same token as the url renderers.

    They resolve the session from the player rather than a url, so without this a
    stale request would silently attach to whichever source is playing now.
    """
    session = _session()
    ctrl, _provider, _player, _store = _controller(session)

    with pytest.raises(AudioError, match="Unknown"):
        ctrl.get_stream(
            PlayerMedia(
                uri="x://audio_source/main",
                media_type=MediaType.AUDIO_SOURCE,
                source_id=OWNER_ID,
                queue_session_id="a-token-from-before",
            ),
            AudioFormat(),
            player_id=CONSUMER_ID,
        )


async def test_a_direct_pcm_request_carrying_the_live_token_is_served() -> None:
    """A consumer naming the session that is playing gets its stream."""
    session = _session()
    ctrl, _provider, _player, _store = _controller(session)

    async def _session_stream() -> AsyncGenerator[bytes]:
        yield b"pcm-stream"

    ctrl._live_sources.get_audio_source_session_stream = MagicMock(return_value=_session_stream())

    result = ctrl.get_stream(
        PlayerMedia(
            uri="x://audio_source/main",
            media_type=MediaType.AUDIO_SOURCE,
            source_id=OWNER_ID,
            queue_session_id=session.playback_session_id,
        ),
        AudioFormat(),
        player_id=CONSUMER_ID,
    )

    assert [chunk async for chunk in result] == [b"pcm-stream"]
    ctrl._live_sources.get_audio_source_session_stream.assert_called_once_with(
        session, AudioFormat(), CONSUMER_ID
    )


async def test_a_plugin_refusing_the_stream_takes_the_source_off_the_player() -> None:
    """
    A source that never starts is released, not left published.

    The play command that pointed the renderer here has already returned, so nothing
    else clears the session — and a plugin refusing the stream is a designed path
    (Ynison raises from the hook when it redirects to its configured target).
    """
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    provider.on_source_selected = AsyncMock(side_effect=RuntimeError("switching disabled"))

    with pytest.raises(web.HTTPNotFound):
        await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


async def test_a_plugin_refusing_a_pcm_consumer_is_logged_once_as_a_refusal() -> None:
    """
    A PCM consumer gets the refusal as such, logged in the line the route logs.

    It has no response to answer the refusal with, so it must be able to tell it from a
    failure; the source is still released.
    """
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    refusal = RuntimeError("switching disabled")
    provider.on_source_selected = AsyncMock(side_effect=refusal)
    media = PlayerMedia(
        uri="x://audio_source/main",
        media_type=MediaType.AUDIO_SOURCE,
        source_id=OWNER_ID,
        queue_session_id=session.playback_session_id,
    )

    with pytest.raises(AudioSourceRefusedError, match="switching disabled"):
        await ctrl.open_audio_source_stream(media, CONSUMER_ID)

    ctrl.logger.info.assert_called_once_with(
        "AudioSource %s aborted stream for player %s: %s", session.source_id, CONSUMER_ID, refusal
    )
    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


@pytest.mark.parametrize(
    ("consumer", "refusal"),
    [("pcm", AudioSourceRefusedError), ("http", web.HTTPNotFound)],
    ids=["pcm", "http"],
)
async def test_a_source_its_plugin_reports_gone_is_refused_and_released(
    consumer: str, refusal: type[Exception]
) -> None:
    """
    A source that is not there is refused, logged once, and taken off the player.

    A renderer drops a 404, where it would retry a server error as transient.
    """
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    gone = MediaNotFoundError("source is not connected")
    provider.on_source_selected = AsyncMock(side_effect=gone)

    if consumer == "pcm":
        media = PlayerMedia(
            uri="x://audio_source/main",
            media_type=MediaType.AUDIO_SOURCE,
            source_id=OWNER_ID,
            queue_session_id=session.playback_session_id,
        )
        refused = ctrl.open_audio_source_stream(media, CONSUMER_ID)
    else:
        refused = ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    with pytest.raises(refusal):
        await refused

    ctrl.logger.info.assert_called_once_with(
        "AudioSource %s is not available for player %s: %s", session.source_id, CONSUMER_ID, gone
    )
    _assert_selected_and_released_per_request(
        provider, session, OWNER_ID if consumer == "http" else CONSUMER_ID, 1
    )
    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


@pytest.mark.parametrize(
    ("consumer", "refusal"),
    [("pcm", AudioSourceRefusedError), ("http", web.HTTPNotFound)],
    ids=["pcm", "http"],
)
@pytest.mark.usefixtures("virtual_clock")
async def test_a_refusal_reaches_the_consumer_before_the_source_is_released(
    consumer: str, refusal: type[Exception]
) -> None:
    """
    A consumer gets a refusal at once, while the source still waits to be taken off the player.

    Taking it off waits for the player's lock, which the command that started the source
    holds until its consumer gives up, such as an AirPlay start waiting for the first audio.
    """
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    provider.on_source_selected = AsyncMock(side_effect=RuntimeError("switching disabled"))
    command_done = asyncio.Event()
    released = asyncio.Event()

    async def release_once_the_command_is_done(*_args: Any, **_kwargs: Any) -> None:
        await command_done.wait()
        released.set()

    ctrl.mass.players.deselect_source = AsyncMock(side_effect=release_once_the_command_is_done)
    if consumer == "pcm":
        media = PlayerMedia(
            uri="x://audio_source/main",
            media_type=MediaType.AUDIO_SOURCE,
            source_id=OWNER_ID,
            queue_session_id=session.playback_session_id,
        )
        refused = ctrl.open_audio_source_stream(media, CONSUMER_ID)
    else:
        refused = ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    with pytest.raises(refusal):
        await asyncio.wait_for(refused, 1)
    assert not released.is_set()

    command_done.set()
    await asyncio.wait_for(released.wait(), 1)
    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


async def test_failing_stream_details_also_takes_the_source_off_the_player() -> None:
    """The same holds when the plugin claims the source but cannot describe its stream."""
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    provider.get_stream_details = AsyncMock(side_effect=OSError("daemon gone"))

    with pytest.raises(web.HTTPNotFound):
        await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


async def test_failing_stream_details_are_logged_once_the_source_is_released() -> None:
    """The route logs that the source failed to open for the player, after releasing it."""
    session = _session()
    ctrl, provider, player, _store = _controller(session)
    player.display_name = "Kitchen"
    steps: list[str] = []
    failure = OSError("daemon gone")
    provider.get_stream_details = AsyncMock(side_effect=failure)
    provider.on_source_unselected = AsyncMock(side_effect=lambda *_args: steps.append("release"))
    ctrl.logger.error.side_effect = lambda *_args: steps.append("error")

    with pytest.raises(web.HTTPNotFound, match="Failed to open AudioSource"):
        await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    ctrl.logger.error.assert_called_once_with(
        "Failed to open AudioSource %s for %s: %s", session.source_id, "Kitchen", failure
    )
    assert steps == ["release", "error"]
    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


async def test_an_unexpected_error_of_the_plugin_at_select_is_a_404_logged_once() -> None:
    """A plugin that fails at select with an error that is no refusal gets a 404, not a 500."""
    session = _session()
    ctrl, provider, player, _store = _controller(session)
    player.display_name = "Kitchen"
    failure = ValueError("plugin broke")
    provider.on_source_selected = AsyncMock(side_effect=failure)

    with pytest.raises(web.HTTPNotFound, match="Failed to open AudioSource"):
        await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    ctrl.logger.error.assert_called_once_with(
        "Failed to open AudioSource %s for %s: %s", session.source_id, "Kitchen", failure
    )
    provider.on_source_unselected.assert_awaited_once()
    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


async def test_a_session_already_superseded_is_not_released() -> None:
    """A newer session on the player is not this request's to take away."""
    session = _session()
    ctrl, provider, _player, store = _controller(session)

    async def supersede_session(*_args: Any) -> None:
        # another selection landed on the player while this request was setting up
        store.audio_sources._source_sessions[OWNER_ID] = _session()

    provider.on_source_selected = AsyncMock(side_effect=supersede_session)

    with pytest.raises(web.HTTPNotFound, match="superseded"):
        await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    ctrl.mass.players.deselect_source.assert_not_awaited()


async def test_a_reselected_session_is_not_released_after_setup_failure() -> None:
    """A failed request cannot release a newer selection using the same session object."""
    session = _session()
    ctrl, provider, _player, _store = _controller(session)

    async def supersede_session(*_args: Any) -> None:
        session.playback_session_id = "replacement-session"
        raise RuntimeError("nope")

    provider.on_source_selected = AsyncMock(side_effect=supersede_session)

    with pytest.raises(web.HTTPNotFound):
        await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    ctrl.mass.players.deselect_source.assert_not_awaited()


async def test_http_setup_stops_when_the_session_is_reselected() -> None:
    """HTTP setup cannot stamp its stream token onto a newer source selection."""
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    request_session_id = session.playback_session_id

    async def supersede_session(*_args: Any) -> None:
        session.playback_session_id = "replacement-session"

    provider.on_source_selected = AsyncMock(side_effect=supersede_session)
    ctrl._live_sources._prepare_audio_source_stream = AsyncMock()

    with pytest.raises(web.HTTPNotFound, match="superseded"):
        await ctrl.serve_audio_source_stream(_request(session_id=request_session_id))

    ctrl._live_sources._prepare_audio_source_stream.assert_not_awaited()
    ctrl.mass.players.deselect_source.assert_not_awaited()


async def test_live_hls_setup_turns_a_reselected_session_away_without_an_error() -> None:
    """A live HLS stream of a session selected again meanwhile gets the 404 the stream route does."""
    session = _session()
    ctrl, provider, _player, _store = _controller(session)

    async def supersede_session(*_args: Any) -> None:
        session.playback_session_id = "replacement-session"

    provider.on_source_selected = AsyncMock(side_effect=supersede_session)
    request = _request(session_id=session.playback_session_id)
    request.match_info["hls_part"] = "index.m3u8"

    with pytest.raises(web.HTTPNotFound, match="superseded"):
        await ctrl.serve_audio_source_stream(request)

    ctrl.logger.error.assert_not_called()
    ctrl.logger.debug.assert_any_call(
        "Refusing %s request to %s: %s",
        "GET",
        request.path,
        "AudioSource session was superseded",
    )
    provider.on_source_unselected.assert_awaited_once()
    ctrl.mass.players.deselect_source.assert_not_awaited()


async def test_a_live_hls_refusal_is_logged_for_the_fetching_protocol() -> None:
    """A refusal of a live HLS stream names the protocol that fetched it; the plugin got the owner."""
    session = _session()
    ctrl, provider, _player, _store = _controller(session)
    refusal = RuntimeError("switching disabled")
    provider.on_source_selected = AsyncMock(side_effect=refusal)
    request = _request(session_id=session.playback_session_id)
    request.match_info["hls_part"] = "index.m3u8"

    with pytest.raises(web.HTTPNotFound, match="switching disabled"):
        await ctrl.serve_audio_source_stream(request)

    ctrl.logger.info.assert_called_once_with(
        "AudioSource %s aborted stream for player %s: %s", session.source_id, CONSUMER_ID, refusal
    )
    _assert_selected_and_released_per_request(provider, session, OWNER_ID, 1)


async def test_direct_pcm_setup_stops_when_the_session_is_reselected() -> None:
    """PCM setup cannot stamp its stream token onto a newer source selection."""
    session = _session()
    ctrl, provider, _player, _store = _controller(session)

    async def supersede_session(*_args: Any) -> None:
        session.playback_session_id = "replacement-session"

    provider.on_source_selected = AsyncMock(side_effect=supersede_session)
    stream = ctrl._live_sources.get_audio_source_session_stream(session, AudioFormat(), CONSUMER_ID)

    with pytest.raises(AudioError, match="superseded"):
        await anext(stream)

    ctrl.mass.players.deselect_source.assert_not_awaited()


@pytest.mark.parametrize(
    ("keeps_reserve", "burst"),
    [(True, LIVE_SOURCE_NO_INPUT_BURST), (False, LIVE_SOURCE_INPUT_BURST)],
)
async def test_direct_pcm_stream_gives_a_player_with_a_reserve_no_head_start(
    keeps_reserve: bool, burst: float
) -> None:
    """The output that plays the stream decides how far its source may run ahead."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, _provider, _player, _store = _controller(session)
    ctrl.audio = MagicMock()

    async def chunks() -> AsyncGenerator[bytes]:
        yield b"audio"

    ctrl.audio.get_audio_source_stream = MagicMock(return_value=chunks())
    ctrl.mass.players.get_output_protocol = MagicMock(
        return_value=MagicMock(keeps_live_source_reserve=keeps_reserve)
    )
    stream = ctrl._live_sources.get_audio_source_session_stream(session, AudioFormat(), CONSUMER_ID)

    assert [chunk async for chunk in stream] == [b"audio"]
    ctrl.mass.players.get_output_protocol.assert_called_once_with(CONSUMER_ID)
    assert ctrl.audio.get_audio_source_stream.call_args.kwargs["input_burst"] == burst


async def test_direct_pcm_stream_stops_when_the_session_is_reselected() -> None:
    """A running PCM stream ends before yielding audio for a newer selection."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)
    ctrl.audio = MagicMock()

    async def chunks() -> AsyncGenerator[bytes]:
        yield b"first"
        yield b"stale"

    ctrl.audio.get_audio_source_stream = MagicMock(return_value=chunks())
    pcm_format = AudioFormat()
    stream = ctrl._live_sources.get_audio_source_session_stream(session, pcm_format, CONSUMER_ID)

    assert await anext(stream) == b"first"
    ctrl.audio_processing.update_source_context.assert_called_once_with(
        OWNER_ID,
        session.playback_session_id,
        crossfade_enabled=provider.delivers_crossfaded_audio.return_value,
        volume_normalization_enabled=provider.delivers_normalized_audio.return_value,
    )
    session.playback_session_id = "replacement-session"

    with pytest.raises(StopAsyncIteration):
        await anext(stream)


async def test_the_pcm_claim_evicts_the_other_player() -> None:
    """
    The PCM path's claim is where a source moving between players commits.

    Once the new player's stream is claimed, the player the source came from
    stops publishing it.
    """
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, _provider, _player, store = _controller(session)
    store.audio_sources._source_sessions["old_player"] = _session("old_player")
    ctrl.audio = MagicMock()

    async def chunks() -> AsyncGenerator[bytes]:
        yield b"first"

    ctrl.audio.get_audio_source_stream = MagicMock(return_value=chunks())
    stream = ctrl._live_sources.get_audio_source_session_stream(session, AudioFormat(), CONSUMER_ID)

    assert await anext(stream) == b"first"
    assert store.audio_sources.get("old_player") is None
    assert store.updated_players == ["old_player"]

    with pytest.raises(StopAsyncIteration):
        await anext(stream)


async def test_an_opened_source_that_never_streams_is_released_once() -> None:
    """A consumer that opens a source for its stream details and then gives up releases it."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)
    media = PlayerMedia(
        uri="x://audio_source/main",
        media_type=MediaType.AUDIO_SOURCE,
        source_id=OWNER_ID,
        queue_session_id=session.playback_session_id,
    )

    source_stream = await ctrl.open_audio_source_stream(media, CONSUMER_ID)
    assert source_stream is not None
    assert source_stream.streamdetails is session.streamdetails
    await source_stream.aclose()
    await source_stream.aclose()

    provider.on_source_unselected.assert_awaited_once()
    ctrl.mass.players.deselect_source.assert_awaited_once_with(
        OWNER_ID,
        provider_instance_id=session.provider_instance_id,
        source_id=session.source_id,
        playback_session_id=session.playback_session_id,
    )


async def test_every_http_request_selects_the_source_for_its_owner_with_a_new_token() -> None:
    """
    The route tells the plugin the owner as both the player and the owner, never the url's.

    A plugin stores the player id to stop or re-target the player later, and the url's
    player can be a protocol bridge whose id is gone by then.
    """
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)

    async def audio() -> AsyncGenerator[bytes]:
        yield b"audio"

    ctrl._live_sources._prepare_audio_source_stream = AsyncMock(
        side_effect=lambda **_kwargs: (MagicMock(write=AsyncMock()), audio())
    )

    for _ in range(2):
        await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    _assert_selected_and_released_per_request(provider, session, OWNER_ID, requests=2)


async def test_every_pcm_open_selects_the_source_for_its_consumer_with_a_new_token() -> None:
    """
    A raw PCM consumer is told to the plugin as the player, next to the owner.

    Unlike the route, which names the owner for both, the opener passes the protocol the
    audio goes to as the player.
    """
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)
    media = PlayerMedia(
        uri="x://audio_source/main",
        media_type=MediaType.AUDIO_SOURCE,
        source_id=OWNER_ID,
        queue_session_id=session.playback_session_id,
    )

    for _ in range(2):
        source_stream = await ctrl.open_audio_source_stream(media, CONSUMER_ID)
        assert source_stream is not None
        await source_stream.aclose()

    _assert_selected_and_released_per_request(provider, session, CONSUMER_ID, requests=2)


def _serve_silent_source(
    ctrl: Any, provider: MagicMock, session: AudioSourceSession
) -> tuple[Any, list[str]]:
    """
    Answer a request for ``session`` with a source that never yields audio.

    :param ctrl: The streams controller.
    :param provider: The plugin of the source.
    :param session: The session of the source, playing on its owner.
    :return: The request, with a player that holds its connection, and the teardown steps
        in the order they ran.
    """
    teardown: list[str] = []

    async def silent_source() -> AsyncGenerator[bytes]:
        try:
            await asyncio.Event().wait()
            yield b"never"
        except asyncio.CancelledError:
            teardown.append("read cancelled")
            raise
        finally:
            teardown.append("source closed")

    ctrl._live_sources._prepare_audio_source_stream = AsyncMock(
        side_effect=lambda **_kwargs: (MagicMock(write=AsyncMock()), silent_source())
    )
    provider.on_source_unselected = AsyncMock(
        side_effect=lambda *_args: teardown.append("source released")
    )
    request = _request(session_id=session.playback_session_id)
    request.transport = MagicMock(is_closing=MagicMock(return_value=False))
    return request, teardown


@pytest.mark.usefixtures("virtual_clock")
async def test_a_stream_without_audio_ends_once_the_player_hangs_up() -> None:
    """A source that stays silent (a named pipe without audio) still ends with its player."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)
    request, teardown = _serve_silent_source(ctrl, provider, session)
    loop = asyncio.get_running_loop()
    hang_up_at = loop.time() + 5
    loop.call_at(hang_up_at, lambda: request.transport.is_closing.configure_mock(return_value=True))

    await asyncio.wait_for(ctrl.serve_audio_source_stream(request), 30)

    assert hang_up_at <= loop.time() <= hang_up_at + 1.5
    assert teardown == ["read cancelled", "source closed", "source released"]
    provider.on_source_unselected.assert_awaited_once()


@pytest.mark.usefixtures("virtual_clock")
async def test_a_stream_without_audio_ends_once_a_newer_request_takes_the_source() -> None:
    """A newer selection of the source ends the silent stream of the request it replaced."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, store = _controller(session)
    request, teardown = _serve_silent_source(ctrl, provider, session)
    loop = asyncio.get_running_loop()
    take_over_at = loop.time() + 5
    loop.call_at(
        take_over_at, lambda: store.audio_sources._source_sessions.update({OWNER_ID: _session()})
    )

    await asyncio.wait_for(ctrl.serve_audio_source_stream(request), 30)

    assert take_over_at <= loop.time() <= take_over_at + 1.5
    ctrl.logger.debug.assert_any_call(
        "Ending stream for %s: a newer request took the source over", session.source.name
    )
    assert teardown == ["read cancelled", "source closed", "source released"]


async def test_a_stream_whose_encode_fails_is_closed_and_releases_the_source() -> None:
    """The failure is logged once and the connection closed, before the source is released."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, player, _store = _controller(session)
    player.display_name = "Kitchen"
    teardown: list[str] = []
    response = MagicMock(write=AsyncMock())
    response.force_close = MagicMock(side_effect=lambda: teardown.append("response closed"))

    async def failing_encode() -> AsyncGenerator[bytes]:
        try:
            yield b"audio"
            raise AudioError("Error while feeding audio to FFmpeg") from AudioError(
                "encoder exited"
            )
        finally:
            teardown.append("encode closed")

    ctrl._live_sources._prepare_audio_source_stream = AsyncMock(
        side_effect=lambda **_kwargs: (response, failing_encode())
    )
    provider.on_source_unselected = AsyncMock(
        side_effect=lambda *_args: teardown.append("source released")
    )

    resp = await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    assert resp is response
    response.write.assert_awaited_once_with(b"audio")
    ctrl.logger.error.assert_called_once()
    assert ctrl.logger.error.call_args.args[1:3] == (session.source.name, "Kitchen")
    assert str(ctrl.logger.error.call_args.args[3]) == "encoder exited"
    assert teardown == ["encode closed", "response closed", "source released"]
    assert ctrl._active_output_streams == 0


@pytest.mark.parametrize(
    "take_over",
    [
        # a reconnect of the player claims the session with a token of its own
        lambda session: setattr(session, "stream_session_id", "newer-request"),
        # the source is selected again on the same player
        lambda session: setattr(session, "playback_session_id", "replacement-session"),
    ],
    ids=["newer_request", "new_playback_session"],
)
async def test_a_stream_ends_between_two_chunks_once_a_newer_request_takes_the_source(
    take_over: Any,
) -> None:
    """A stream taken over while its audio flows writes nothing more and releases the source."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)

    async def audio() -> AsyncGenerator[bytes]:
        yield b"first"
        yield b"second"

    response = MagicMock(write=AsyncMock(side_effect=lambda _chunk: take_over(session)))
    ctrl._live_sources._prepare_audio_source_stream = AsyncMock(
        side_effect=lambda **_kwargs: (response, audio())
    )

    await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    response.write.assert_awaited_once_with(b"first")
    ctrl.logger.debug.assert_any_call(
        "Ending stream for %s: a newer request took the source over", session.source.name
    )
    provider.on_source_unselected.assert_awaited_once()
    ctrl.mass.players.deselect_source.assert_not_awaited()


async def test_a_player_that_hangs_up_at_the_first_write_leaves_the_source_on_its_player() -> None:
    """A stream counts as served once its response is prepared, before any audio was read."""
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, _player, _store = _controller(session)

    async def audio() -> AsyncGenerator[bytes]:
        yield b"wav header"

    response = MagicMock(
        write=AsyncMock(side_effect=ConnectionResetError("Cannot write to closing transport"))
    )
    ctrl._live_sources._prepare_audio_source_stream = AsyncMock(
        side_effect=lambda **_kwargs: (response, audio())
    )

    await ctrl.serve_audio_source_stream(_request(session_id=session.playback_session_id))

    provider.on_source_unselected.assert_awaited_once()
    ctrl.mass.players.deselect_source.assert_not_awaited()
