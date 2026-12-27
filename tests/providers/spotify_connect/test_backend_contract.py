"""
Contract tests for the provider <-> SpotifyConnectBackend boundary.

These tests drive the provider with a fake backend implementing the abstract
base contract: normalized events flow in through the provider's event callback
and commands flow out through the backend methods — no network, no processes.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    RepeatMode,
    SourceControl,
    StreamType,
)
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.controllers.players import PlayerController
from music_assistant.providers.spotify_connect import provider as provider_mod
from music_assistant.providers.spotify_connect.base import (
    AUDIO_QUALITY_HIGH,
    AUDIO_QUALITY_LOSSLESS,
    AUDIO_QUALITY_NORMAL,
    AUDIO_QUALITY_VERY_HIGH,
    SpotifyConnectBackend,
    spotify_source_audio_format,
)
from music_assistant.providers.spotify_connect.go_librespot.backend import (
    GoLibrespotBackend,
)
from music_assistant.providers.spotify_connect.models import (
    BackendEvent,
    BackendEventType,
    BackendPlaybackOptions,
    BackendQueueState,
    BackendStreamSource,
    BackendTrackMetadata,
)
from music_assistant.providers.spotify_connect.provider import (
    SpotifyConnectProvider,
    _PlayerDaemon,
)
from tests.common import use_queue_id_binding

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant.providers.spotify_connect.models import AudioChunkReader

_INSTANCE_ID = "spotify_connect_test"
# the connected player the tested daemon is bound to; doubles as the source item_id
_PLAYER_ID = "player1"
_SOURCE_URI = f"audiosource://{_INSTANCE_ID}/{_PLAYER_ID}"


class FakeBackend(SpotifyConnectBackend):
    """Minimal in-memory backend recording every command the provider dispatches."""

    def __init__(self) -> None:
        """Initialize the fake with an empty command log."""
        self.calls: list[tuple[str, Any]] = []
        # invoked from play/resume so tests can flip the provider into 'playing'
        # like a real backend would via a PLAYING event
        self.on_acquire: Callable[[], None] | None = None
        self._format = AudioFormat(
            content_type=ContentType.PCM_S16LE,
            sample_rate=44100,
            bit_depth=16,
            channels=2,
        )

    @property
    def audio_format(self) -> AudioFormat:
        """Return the source audio format."""
        return self._format

    @property
    def decoded_audio_format(self) -> AudioFormat:
        """Return the decoded PCM format."""
        return self._format

    async def start(self) -> None:
        """Record the start call."""
        self.calls.append(("start", None))

    async def stop(self) -> None:
        """Record the stop call."""
        self.calls.append(("stop", None))

    async def get_stream_source(self) -> BackendStreamSource:
        """Return the same CUSTOM stream source the go-librespot backend uses."""
        return BackendStreamSource(
            stream_type=StreamType.CUSTOM,
            extra_input_args=["-fflags", "nobuffer"],
        )

    def get_audio_reader(self) -> AudioChunkReader | None:
        """Return no audio reader (audio is not exercised in these tests)."""
        return None

    async def play(self, uri: str, *, skip_to_uri: str | None = None) -> None:
        """Record a play command."""
        self.calls.append(("play", (uri, skip_to_uri)))
        if self.on_acquire:
            self.on_acquire()

    async def resume(self) -> None:
        """Record a resume command."""
        self.calls.append(("resume", None))
        if self.on_acquire:
            self.on_acquire()

    async def pause(self) -> None:
        """Record a pause command."""
        self.calls.append(("pause", None))

    async def deactivate(self) -> None:
        """Record a deactivate command."""
        self.calls.append(("deactivate", None))

    async def next(self) -> None:
        """Record a next command."""
        self.calls.append(("next", None))

    async def previous(self) -> None:
        """Record a previous command."""
        self.calls.append(("previous", None))

    async def seek(self, position_ms: int) -> None:
        """Record a seek command."""
        self.calls.append(("seek", position_ms))

    async def set_volume(self, volume: int) -> None:
        """Record a set_volume command."""
        self.calls.append(("set_volume", volume))


class QueueControlFakeBackend(FakeBackend):
    """Fake backend that additionally implements the queue-session verbs."""

    @property
    def supports_queue_control(self) -> bool:
        """The queue verbs below are implemented."""
        return True

    async def add_to_queue(self, uri: str) -> None:
        """Record an add_to_queue command."""
        self.calls.append(("add_to_queue", uri))

    async def set_shuffle(self, enabled: bool) -> None:
        """Record a set_shuffle command."""
        self.calls.append(("set_shuffle", enabled))

    async def set_repeat(self, repeat: RepeatMode) -> None:
        """Record a set_repeat command."""
        self.calls.append(("set_repeat", repeat))

    async def request_queue(self, limit: int = 10) -> None:
        """Record a request_queue command."""
        self.calls.append(("request_queue", limit))


def _create_task(coro_or_result: Any, *, eager_start: bool = True, **_kwargs: Any) -> Any:
    """Run coroutines as real tasks, started eagerly like mass.create_task; mock the rest."""
    if asyncio.iscoroutine(coro_or_result):
        return asyncio.Task(
            coro_or_result, loop=asyncio.get_running_loop(), eager_start=eager_start
        )
    return MagicMock()


def _make_provider(
    backend: FakeBackend,
    *,
    playing: bool = False,
    session_active: bool = False,
    active_player_id: str | None = None,
    in_use_by_queue: str | None = None,
    active_session_id: str | None = None,
    last_volume_sent: int | None = None,
    last_context_uri: str | None = None,
    last_track_uri: str | None = None,
) -> tuple[SpotifyConnectProvider, _PlayerDaemon, MagicMock]:
    """Build a provider with one daemon wired to the fake backend, mirroring the start defaults."""
    mass = MagicMock()
    mass.create_task.side_effect = _create_task
    # awaited inline by the deferred play_media trigger
    mass.player_queues.play_media = AsyncMock()
    use_queue_id_binding(mass.player_queues)
    # a player that keeps no lead to re-sync, unless a test says otherwise
    output = mass.players.get_player.return_value.resolve_output_protocol.return_value
    output.resync_live_source = AsyncMock(return_value=None)
    output.resolve_output_protocol.return_value = output
    # no live source session yet: every stream request starts a fresh selection
    mass.players.audio_sources.get.return_value = None
    provider = object.__new__(SpotifyConnectProvider)
    provider.mass = mass
    provider.logger = MagicMock()
    provider.config = MagicMock()
    provider.config.instance_id = _INSTANCE_ID
    provider.manifest = MagicMock()
    provider.manifest.domain = "spotify_connect"
    daemon = _PlayerDaemon(
        player_id=_PLAYER_ID,
        safe_player_id=_PLAYER_ID,
        publish_name="Test Device",
        stream_metadata=StreamMetadata(title="Spotify Connect | Test Device"),
    )
    daemon.backend = backend
    daemon.audio_source = MagicMock()
    daemon.audio_source.uri = _SOURCE_URI
    daemon.active_player_id = active_player_id
    daemon.in_use_by_player = in_use_by_queue
    daemon.active_session_id = active_session_id
    daemon.playing = playing
    daemon.spotify_session_active = session_active
    daemon.last_volume_sent = last_volume_sent
    daemon.last_context_uri = last_context_uri
    daemon.last_track_uri = last_track_uri
    provider._daemons = {_PLAYER_ID: daemon}
    return provider, daemon, mass


def _source_session(
    mass: MagicMock, owner_player_id: str, playback_session_id: str, *, paused: bool = False
) -> None:
    """Give the given player a live source session with the given playback session id."""
    session = MagicMock(playback_session_id=playback_session_id, paused=paused)
    mass.players.audio_sources.get.side_effect = lambda player_id: (
        session if player_id == owner_player_id else None
    )


def _player_with_volume(mass: MagicMock, volume_level: int) -> MagicMock:
    """Make player lookups on the mass mock return a player with the given volume."""
    player = MagicMock()
    player.volume_level = volume_level
    # group_volume mirrors the player's own volume for anything that is not a group
    player.group_volume = volume_level
    mass.players.get_player.return_value = player
    return player


async def test_session_active_marks_session_and_syncs_volume() -> None:
    """A SESSION_ACTIVE event marks the session active and pushes the player volume."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, active_player_id="player1")
    _player_with_volume(mass, 40)
    # a deferred play_media pending from a stale 'playing' must be superseded
    pending: Any = MagicMock()
    pending.done.return_value = False
    daemon.pending_play_media_task = pending

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.SESSION_ACTIVE))

    assert daemon.spotify_session_active is True
    assert daemon.last_session_active_time > 0
    pending.cancel.assert_called_once()
    assert daemon.pending_play_media_task is None
    assert backend.calls == [("set_volume", 40)]
    assert daemon.last_volume_sent == 40


async def test_playing_fires_play_media_after_debounce(monkeypatch: pytest.MonkeyPatch) -> None:
    """An external 'playing' event starts play_media on the target player after the debounce."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend, session_active=True, active_player_id="player1"
    )
    mass.players.get_player.return_value = MagicMock()

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))

    assert daemon.playing is True
    task = daemon.pending_play_media_task
    assert task is not None
    await task
    mass.player_queues.play_media.assert_called_once_with("player1", _SOURCE_URI)


async def test_playing_on_the_daemon_of_a_merged_player_starts_the_player_it_went_into(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connected player was merged into another: playback starts on that one."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True)
    mass.players.resolve_player_id.side_effect = lambda player_id: (
        "kept_player" if player_id == _PLAYER_ID else player_id
    )
    mass.players.get_player.return_value = MagicMock()

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))

    task = daemon.pending_play_media_task
    assert task is not None
    await task
    mass.player_queues.play_media.assert_called_once_with("kept_player", _SOURCE_URI)
    assert daemon.active_player_id == "kept_player"


async def test_stop_daemon_awaits_inflight_play_and_ignores_late_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Teardown awaits an in-flight play_media; late backend events schedule nothing."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend, session_active=True, active_player_id="player1"
    )
    mass.players.get_player.return_value = MagicMock()
    play_started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_play(_player_id: str, _uri: str) -> None:
        play_started.set()
        await release.wait()

    mass.player_queues.play_media = AsyncMock(side_effect=blocking_play)

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    await asyncio.wait_for(play_started.wait(), 1)
    task = daemon.pending_play_media_task
    assert task is not None
    assert not task.done()

    await provider._stop_daemon(daemon)

    # the in-flight play was cancelled and awaited (else _stop_daemon would hang on
    # the release event), and only then was the backend stopped
    assert task.cancelled()
    assert ("stop", None) in backend.calls
    # a late backend event on the stopped daemon schedules no replacement work
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    assert daemon.pending_play_media_task is None
    mass.player_queues.play_media.assert_awaited_once()


async def test_playing_before_session_active_fires_play_media(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Playback starts when 'playing' arrives before the session becomes active."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, active_player_id="player1")
    _player_with_volume(mass, 40)

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))

    pending_before_active = daemon.pending_play_media_task
    assert pending_before_active is None

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.SESSION_ACTIVE))

    task = daemon.pending_play_media_task
    assert task is not None
    await task
    mass.player_queues.play_media.assert_called_once_with("player1", _SOURCE_URI)


async def test_playing_without_active_session_fires_no_play_media() -> None:
    """A 'playing' from a daemon that is not the active Connect device grabs no player."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(backend, active_player_id="player1")

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))

    assert daemon.playing is True
    assert daemon.pending_play_media_task is None


async def test_paused_within_debounce_cancels_play_media(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 'paused' during the debounce window cancels the deferred play_media."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 5.0)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend, session_active=True, active_player_id="player1"
    )
    mass.players.get_player.return_value = MagicMock()

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    task = daemon.pending_play_media_task
    assert task is not None
    await asyncio.sleep(0)  # let the deferred fire enter its debounce sleep
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))

    assert daemon.playing is False
    assert daemon.pending_play_media_task is None
    await task  # the deferred fire swallows the cancellation and exits
    mass.player_queues.play_media.assert_not_called()


async def test_playing_while_claimed_does_not_fire_play_media() -> None:
    """No play_media is scheduled while a queue already claims the source."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(backend, in_use_by_queue="queue1")

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))

    assert daemon.playing is True
    assert daemon.pending_play_media_task is None


@pytest.mark.parametrize(
    "event_types",
    [
        (BackendEventType.BUFFERING, BackendEventType.SESSION_ACTIVE),
        (BackendEventType.SESSION_ACTIVE, BackendEventType.BUFFERING),
    ],
    ids=["buffering_first", "session_active_first"],
)
async def test_buffering_of_the_active_session_fires_play_media(
    monkeypatch: pytest.MonkeyPatch, event_types: tuple[BackendEventType, BackendEventType]
) -> None:
    """A session buffering until a stream reads its audio starts playback like 'playing'."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, active_player_id="player1")
    _player_with_volume(mass, 40)

    for event_type in event_types:
        await provider._handle_backend_event(daemon, BackendEvent(event_type))

    task = daemon.pending_play_media_task
    assert task is not None
    await task
    mass.player_queues.play_media.assert_called_once_with("player1", _SOURCE_URI)


async def test_buffering_ended_by_a_pause_fires_no_play_media() -> None:
    """A session that paused after buffering starts no playback once it becomes active."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, active_player_id="player1")
    _player_with_volume(mass, 40)

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.BUFFERING))
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.SESSION_ACTIVE))

    assert daemon.pending_play_media_task is None


async def test_metadata_event_updates_stream_metadata_and_pushes() -> None:
    """A METADATA event updates the live StreamMetadata and pushes it to the active queue."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, in_use_by_queue="queue1")

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.METADATA,
            context_uri="spotify:playlist:ctx",
            track_uri="spotify:track:tr",
            metadata=BackendTrackMetadata(
                track_uri="spotify:track:tr",
                title="Song",
                artist="Artist",
                album="Album",
                image_url="http://img",
                duration=200,
                position=5,
            ),
        ),
    )

    assert daemon.stream_metadata.uri == "spotify:track:tr"
    assert daemon.stream_metadata.title == "Song"
    assert daemon.stream_metadata.artist == "Artist"
    assert daemon.stream_metadata.album == "Album"
    assert daemon.stream_metadata.image_url == "http://img"
    assert daemon.stream_metadata.duration == 200
    assert daemon.stream_metadata.elapsed_time == 5
    assert daemon.last_context_uri == "spotify:playlist:ctx"
    assert daemon.last_track_uri == "spotify:track:tr"
    mass.players.audio_sources.update_metadata.assert_called_once_with(
        "queue1", _PLAYER_ID, _INSTANCE_ID, daemon.stream_metadata
    )

    # a metadata event without a title keeps the previous one
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.METADATA, metadata=BackendTrackMetadata())
    )
    assert daemon.stream_metadata.title == "Song"


async def test_other_event_refreshes_context_uris() -> None:
    """Uncategorized backend events still refresh the cached context/track uris."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(backend)

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.OTHER,
            context_uri="spotify:album:ctx",
            track_uri="spotify:track:willplay",
        ),
    )

    assert daemon.last_context_uri == "spotify:album:ctx"
    assert daemon.last_track_uri == "spotify:track:willplay"


async def test_volume_event_applies_with_dedupe_and_grace() -> None:
    """Volume events are deduped against echoes and gated by the activation grace period."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, in_use_by_queue="queue1", last_volume_sent=30)
    mass.players.cmd_volume_set = AsyncMock()

    # echo of the value we just pushed ourselves: ignored
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.VOLUME, volume=30))
    mass.players.cmd_volume_set.assert_not_awaited()

    # within the session-activation grace period: ignored
    daemon.last_session_active_time = time.time()
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.VOLUME, volume=45))
    mass.players.cmd_volume_set.assert_not_awaited()

    # past the grace period: applied to the claiming queue's player and cached
    daemon.last_session_active_time = time.time() - 10
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.VOLUME, volume=45))
    mass.players.cmd_volume_set.assert_awaited_once_with("queue1", 45)
    assert daemon.last_volume_sent == 45


async def test_session_inactive_stops_active_player() -> None:
    """A SESSION_INACTIVE event clears all claims and stops the active MA player."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="player1",
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.SESSION_INACTIVE))
    # the stop runs as a bounded background task; let it start
    await asyncio.sleep(0)

    assert daemon.spotify_session_active is False
    assert daemon.playing is False
    assert daemon.active_player_id is None
    assert daemon.in_use_by_player is None
    assert daemon.active_session_id is None
    mass.players.cmd_stop.assert_called_once_with("player1")
    # signing out is not a provider failure: it must never schedule an unload
    mass.call_later.assert_not_called()


async def test_stream_teardown_while_playing_releases_spotify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An MA-side stop/queue-clear releases the Spotify session so the app drops the device."""
    monkeypatch.setattr(provider_mod, "STREAM_REOPEN_GRACE_S", 0)
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )

    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
    release = daemon.pending_release_task
    assert release is not None
    await release

    assert daemon.in_use_by_player is None
    assert daemon.active_session_id is None
    assert backend.calls == [("deactivate", None)]


async def test_stream_teardown_while_buffering_releases_spotify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop before a buffering session reports 'playing' releases the Spotify session too."""
    monkeypatch.setattr(provider_mod, "STREAM_REOPEN_GRACE_S", 0)
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(
        backend,
        session_active=True,
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )
    daemon.buffering = True

    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
    release = daemon.pending_release_task
    assert release is not None
    await release

    assert daemon.in_use_by_player is None
    assert daemon.active_session_id is None
    assert backend.calls == [("deactivate", None)]


async def test_stream_reopened_within_grace_keeps_spotify() -> None:
    """A renderer that drops its stream and reopens it at once keeps the Spotify session."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="queue1",
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )
    _player_with_volume(mass, 25)

    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
    await provider.on_source_selected(_PLAYER_ID, "queue1", "queue1", "sess2")

    assert ("deactivate", None) not in backend.calls
    assert daemon.pending_release_task is None
    assert daemon.active_session_id == "sess2"
    assert daemon.in_use_by_player == "queue1"


@pytest.mark.parametrize("buffering", [False, True], ids=["playing", "buffering"])
async def test_reopened_stream_keeps_its_claim_and_unread_audio(buffering: bool) -> None:
    """A renderer reopening its own stream (Sonos) keeps its claim and the audio waiting for it."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=not buffering,
        session_active=True,
        active_player_id="queue1",
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )
    _player_with_volume(mass, 25)
    daemon.buffering = buffering
    daemon.streamed_playback_session_id = "pb1"
    _source_session(mass, "queue1", "pb1")
    discard = AsyncMock()

    with patch.object(backend, "discard_unread_audio", discard):
        await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
        await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess2")

    discard.assert_not_awaited()
    assert daemon.pending_release_task is None
    assert daemon.active_session_id == "sess2"
    assert daemon.in_use_by_player == "queue1"
    assert backend.calls == [("set_volume", 25)]


async def test_stream_teardown_holds_claim_during_grace() -> None:
    """A 'playing' event during the grace period starts no playback on the player."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="queue1",
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )

    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
    await provider._handle_backend_event(daemon, BackendEvent(type=BackendEventType.PLAYING))

    assert daemon.in_use_by_player == "queue1"
    assert daemon.pending_play_media_task is None
    assert backend.calls == []
    await provider._stop_daemon(daemon)


async def test_stop_daemon_cancels_pending_release() -> None:
    """A stopped daemon sends no release for a stream that ended just before."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )

    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
    pending = daemon.pending_release_task
    await provider._stop_daemon(daemon)

    assert pending is not None
    assert pending.cancelled()
    assert backend.calls == [("stop", None)]


async def test_stop_daemon_cancels_a_pending_resync() -> None:
    """A stopped daemon leaves no re-sync behind to reach its player."""
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")

    await provider._stop_daemon(daemon)

    mass.cancel_task.assert_any_call(f"spotify_connect_resync_{daemon.player_id}")


def _announcement_player(
    provider: SpotifyConnectProvider, daemon: _PlayerDaemon, mass: MagicMock
) -> tuple[Any, MagicMock]:
    """Set up a player streaming Spotify through the real announcement controller."""
    provider.config.name = "Spotify Connect"
    source = daemon.audio_source = provider._build_audio_source(daemon)
    provider._supported_features = provider_mod.SUPPORTED_FEATURES
    mass.config.get_raw_core_config_value.return_value = "INFO"
    mass.get_provider.return_value = provider
    mass.music.get_audio_source = AsyncMock(return_value=source)
    mass.player_queues.get.return_value = None
    controller: Any = PlayerController(mass)
    player = MagicMock(player_id=_PLAYER_ID, active_group=None, synced_to=None, extra_data={})
    player.state = player
    player.offline_by_power_control = False
    controller.get_player = MagicMock(return_value=player)
    controller._players[_PLAYER_ID] = player
    controller._announcement_audience = MagicMock(return_value=[])
    controller._wait_for_playback_state = AsyncMock()
    controller._power_on_for_playback = AsyncMock()
    controller.audio_sources.start(_PLAYER_ID, source, _INSTANCE_ID)
    player.active_source = source.uri
    player.playback_state = PlaybackState.PLAYING
    mass.players.audio_sources = controller.audio_sources

    async def wait_for_player(*_args: str) -> None:
        await asyncio.Event().wait()

    mass.players.pause_audio_source = AsyncMock(side_effect=wait_for_player)
    mass.players.deselect_source = AsyncMock()
    mass.players.cmd_stop = AsyncMock()
    return controller, player


@pytest.mark.parametrize("action", ["resume", "transfer", "next", "stop"])
async def test_announcement_during_spotify_playback(action: str) -> None:
    """A delayed pause keeps the device selected until the user moves playback elsewhere."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id=_PLAYER_ID,
        in_use_by_queue=_PLAYER_ID,
        active_session_id="old",
        last_context_uri="spotify:album:abc",
    )
    controller, player = _announcement_player(provider, daemon, mass)
    source = daemon.audio_source

    async def stop_output(player_id: str) -> None:
        assert backend.calls == [("pause", None)]
        await provider.on_source_unselected(source.item_id, player_id, "old")
        assert daemon.pending_release_task is None
        await provider._handle_backend_event(daemon, BackendEvent(type=BackendEventType.PAUSED))
        player.playback_state = PlaybackState.IDLE

    async def play_media(player_id: str, media: PlayerMedia) -> None:
        if media.media_type == MediaType.AUDIO_SOURCE:
            await provider.on_source_selected(source.item_id, player_id, player_id, "new")
        elif action == "transfer":
            await provider._handle_backend_event(
                daemon, BackendEvent(type=BackendEventType.SESSION_INACTIVE)
            )
        elif action == "next":
            await provider._handle_backend_event(
                daemon, BackendEvent(type=BackendEventType.PLAYING)
            )

    controller._handle_cmd_stop = AsyncMock(side_effect=stop_output)
    controller._handle_play_media = AsyncMock(side_effect=play_media)

    def report_playing() -> None:
        mass.create_task(
            provider._handle_backend_event(daemon, BackendEvent(type=BackendEventType.PLAYING))
        )

    backend.on_acquire = report_playing
    await controller._play_announcement(
        player, PlayerMedia(uri="clip", media_type=MediaType.ANNOUNCEMENT, duration=2)
    )
    if action == "stop":
        controller._handle_cmd_stop = AsyncMock()
        controller.trigger_player_update = MagicMock()
        await controller.cmd_stop(_PLAYER_ID)
        if daemon.pending_play_media_task:
            await daemon.pending_play_media_task
        mass.player_queues.play_media.assert_not_awaited()
        assert ("deactivate", None) in backend.calls
        return
    if action != "transfer":
        assert daemon.pending_play_media_task is not None
        await daemon.pending_play_media_task
        mass.player_queues.play_media.assert_awaited_once()
    controller._handle_play_media.assert_awaited_once()
    expected = [("pause", None)]
    if action == "resume":
        assert daemon.pending_pause_stop_task is None
        expected.append(("resume", None))
    assert backend.calls == expected


async def test_stream_teardown_after_spotify_pause_does_not_pause_again() -> None:
    """A teardown that resulted from a Spotify-side pause sends no pause command."""
    backend = FakeBackend()
    provider, _daemon, _mass = _make_provider(
        backend,
        playing=False,
        session_active=True,
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )

    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")

    assert backend.calls == []


async def test_stale_stream_teardown_is_ignored() -> None:
    """A late unselect from a superseded stream session releases and pauses nothing."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        in_use_by_queue="queue1",
        active_session_id="sess2",
    )

    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")

    assert daemon.in_use_by_player == "queue1"
    assert daemon.active_session_id == "sess2"
    assert backend.calls == []


async def test_connection_lost_resets_session_without_stopping_players() -> None:
    """CONNECTION_LOST silently resets session state; player claims are left alone."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="player1",
        in_use_by_queue="queue1",
    )

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.CONNECTION_LOST))

    assert daemon.spotify_session_active is False
    assert daemon.playing is False
    # the claim survives a backend restart; only session state resets
    assert daemon.active_player_id == "player1"
    assert daemon.in_use_by_player == "queue1"
    mass.players.cmd_stop.assert_not_called()


async def test_provider_wide_fatal_error_unloads_provider_with_error() -> None:
    """A provider-wide FATAL_ERROR unloads the provider with the backend's error message."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend)

    await provider._handle_backend_event(
        daemon,
        BackendEvent(BackendEventType.FATAL_ERROR, error="daemon kaput", provider_wide=True),
    )

    mass.call_later.assert_called_once_with(
        1, mass.unload_provider_with_error, _INSTANCE_ID, "daemon kaput"
    )


async def test_source_control_commands_dispatch_to_backend() -> None:
    """Transport commands on the source map onto the matching backend calls."""
    backend = FakeBackend()
    provider, _daemon, _mass = _make_provider(backend, playing=True)

    await provider.on_source_control(_PLAYER_ID, SourceControl.PLAY)
    await provider.on_source_control(_PLAYER_ID, SourceControl.PAUSE)
    await provider.on_source_control(_PLAYER_ID, SourceControl.NEXT)
    await provider.on_source_control(_PLAYER_ID, SourceControl.PREVIOUS)
    await provider.on_source_control(_PLAYER_ID, SourceControl.SEEK, 42)

    assert backend.calls == [
        ("resume", None),
        ("pause", None),
        ("next", None),
        ("previous", None),
        ("seek", 42000),
    ]


async def test_play_after_a_lost_session_takes_playback_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Play on a source whose session ended replays the last context on the player kept."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="queue1",
        in_use_by_queue="queue1",
        active_session_id="sess1",
        last_context_uri="spotify:playlist:ctx",
        last_track_uri="spotify:track:tr",
    )
    _player_with_volume(mass, 25)
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.CONNECTION_LOST))
    # the stream ends without audio, the player keeps the source
    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")

    with pytest.raises(AudioError, match="not the active Spotify playback device"):
        await provider.on_source_control(_PLAYER_ID, SourceControl.PAUSE)
    await provider.on_source_control(_PLAYER_ID, SourceControl.PLAY)
    assert backend.calls == [("play", ("spotify:playlist:ctx", "spotify:track:tr"))]

    # the backend reports the new session and its playback, which restarts the stream
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.SESSION_ACTIVE))
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    task = daemon.pending_play_media_task
    assert task is not None
    await task
    mass.player_queues.play_media.assert_called_once_with("queue1", _SOURCE_URI)


async def test_play_without_session_or_last_context_is_refused() -> None:
    """Play without an active session or a context to take back points to the Spotify app."""
    backend = FakeBackend()
    provider, _daemon, _mass = _make_provider(backend)

    with pytest.raises(AudioError, match="not the active Spotify playback device"):
        await provider.on_source_control(_PLAYER_ID, SourceControl.PLAY)

    assert backend.calls == []


async def test_on_volume_change_pushes_deduped_volume_to_backend() -> None:
    """on_volume_change pushes new volumes to the backend and skips unchanged ones."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(backend, playing=True)

    await provider.on_volume_change(_PLAYER_ID, 60)
    assert backend.calls == [("set_volume", 60)]
    assert daemon.last_volume_sent == 60

    # unchanged value: deduped, nothing sent
    await provider.on_volume_change(_PLAYER_ID, 60)
    assert backend.calls == [("set_volume", 60)]


async def test_queue_control_contract_defaults() -> None:
    """A backend without queue control reports so and refuses the queue-session verbs."""
    backend = FakeBackend()

    assert backend.supports_queue_control is False
    with pytest.raises(NotImplementedError):
        await backend.add_to_queue("spotify:track:t1")
    with pytest.raises(NotImplementedError):
        await backend.set_shuffle(True)
    with pytest.raises(NotImplementedError):
        await backend.set_repeat(RepeatMode.OFF)
    with pytest.raises(NotImplementedError):
        await backend.request_queue()


async def test_shuffle_and_repeat_controls_dispatch_to_backend() -> None:
    """SHUFFLE and REPEAT source controls map onto the backend's queue-session verbs."""
    backend = QueueControlFakeBackend()
    provider, _daemon, _mass = _make_provider(backend, playing=True)

    await provider.on_source_control(_PLAYER_ID, SourceControl.SHUFFLE, True)
    await provider.on_source_control(_PLAYER_ID, SourceControl.SHUFFLE, False)
    await provider.on_source_control(_PLAYER_ID, SourceControl.REPEAT, RepeatMode.ALL)

    assert backend.calls == [
        ("set_shuffle", True),
        ("set_shuffle", False),
        ("set_repeat", RepeatMode.ALL),
    ]
    # the shuffle payload is passed through strictly typed, never coerced
    assert all(type(value) is bool for name, value in backend.calls if name == "set_shuffle")


async def test_shuffle_control_ignores_non_bool_payloads() -> None:
    """A None (or misrouted enum) payload never silently toggles shuffle."""
    backend = QueueControlFakeBackend()
    provider, _daemon, _mass = _make_provider(backend, playing=True)

    await provider.on_source_control(_PLAYER_ID, SourceControl.SHUFFLE, None)
    await provider.on_source_control(_PLAYER_ID, SourceControl.SHUFFLE, RepeatMode.OFF)

    assert backend.calls == []


async def test_seek_control_accepts_floats_but_not_bools() -> None:
    """A float seek position still works; a bool must not become a 1-second seek."""
    backend = FakeBackend()
    provider, _daemon, _mass = _make_provider(backend, playing=True)

    await provider.on_source_control(_PLAYER_ID, SourceControl.SEEK, 42.7)  # type: ignore[arg-type]
    await provider.on_source_control(_PLAYER_ID, SourceControl.SEEK, True)

    assert backend.calls == [("seek", 42000)]


async def test_shuffle_control_refused_without_active_session() -> None:
    """The existing not-active gate also covers the new queue controls."""
    backend = QueueControlFakeBackend()
    provider, _daemon, _mass = _make_provider(backend)

    with pytest.raises(AudioError, match="not the active Spotify playback device"):
        await provider.on_source_control(_PLAYER_ID, SourceControl.SHUFFLE, True)

    assert backend.calls == []


async def test_options_changed_pushes_options_to_the_claiming_player() -> None:
    """An OPTIONS_CHANGED event mirrors the session's shuffle/repeat to the active queue."""
    backend = QueueControlFakeBackend()
    provider, daemon, mass = _make_provider(backend, in_use_by_queue="queue1")

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.OPTIONS_CHANGED,
            options=BackendPlaybackOptions(shuffle=True, repeat=RepeatMode.ALL),
        ),
    )

    mass.players.audio_sources.update_options.assert_called_once_with(
        "queue1",
        _PLAYER_ID,
        _INSTANCE_ID,
        shuffle_enabled=True,
        repeat_mode=RepeatMode.ALL,
    )
    # an options report is no reason to re-push the (unchanged) stream metadata
    mass.players.audio_sources.update_metadata.assert_not_called()


async def test_options_changed_without_claiming_queue_pushes_nothing() -> None:
    """Session options are only mirrored while a queue is streaming the source."""
    backend = QueueControlFakeBackend()
    provider, daemon, mass = _make_provider(backend)

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.OPTIONS_CHANGED,
            options=BackendPlaybackOptions(shuffle=True, repeat=RepeatMode.ALL),
        ),
    )

    mass.players.audio_sources.update_options.assert_not_called()
    # the options are cached for the push that follows once a queue claims the source
    assert daemon.last_playback_options == BackendPlaybackOptions(
        shuffle=True, repeat=RepeatMode.ALL
    )


async def test_options_cached_before_claim_are_pushed_on_claim() -> None:
    """Options reported before the queue claim exists are pushed once the claim is set."""
    backend = QueueControlFakeBackend()
    provider, daemon, mass = _make_provider(backend, playing=True, session_active=True)
    _player_with_volume(mass, 25)

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.OPTIONS_CHANGED,
            options=BackendPlaybackOptions(shuffle=True, repeat=RepeatMode.ALL),
        ),
    )
    mass.players.audio_sources.update_options.assert_not_called()

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    mass.players.audio_sources.update_options.assert_called_once_with(
        "queue1",
        _PLAYER_ID,
        _INSTANCE_ID,
        shuffle_enabled=True,
        repeat_mode=RepeatMode.ALL,
    )


async def test_claim_discards_unread_audio_before_resuming() -> None:
    """A claimed stream does not open with audio the backend played before the claim."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True)
    _player_with_volume(mass, 25)

    def _mark_playing() -> None:
        daemon.playing = True

    backend.on_acquire = _mark_playing

    async def _record_discard() -> None:
        backend.calls.append(("discard_unread_audio", None))

    with patch.object(backend, "discard_unread_audio", side_effect=_record_discard):
        await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    names = [name for name, _ in backend.calls]
    assert names.index("discard_unread_audio") < names.index("resume")


@pytest.mark.parametrize("playing", [True, False], ids=["playing", "buffering"])
async def test_external_claim_drains_only_audio_from_before_it(playing: bool) -> None:
    """A claim keeps the unread start of a playing session and drains a buffering one's pipe."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, playing=playing, session_active=True)
    _player_with_volume(mass, 25)
    mass.loop = asyncio.get_running_loop()
    daemon.buffering = not playing
    discard = AsyncMock()

    with patch.object(backend, "discard_unread_audio", discard):
        async with asyncio.timeout(1):
            await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    assert discard.await_count == (0 if playing else 1)
    assert daemon.in_use_by_player == "queue1"


async def test_claim_of_a_buffering_session_neither_resumes_nor_waits() -> None:
    """A claim on a buffering session starts its stream without resuming or awaiting 'playing'."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True)
    _player_with_volume(mass, 25)
    mass.loop = asyncio.get_running_loop()
    daemon.buffering = True

    async with asyncio.timeout(1):
        await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    assert daemon.in_use_by_player == "queue1"
    assert daemon.active_session_id == "sess1"
    assert backend.calls == [("set_volume", 25)]


async def test_session_inactive_clears_cached_options() -> None:
    """Cached options do not outlive the session they were reported by."""
    backend = QueueControlFakeBackend()
    provider, daemon, _mass = _make_provider(backend, session_active=True)

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.OPTIONS_CHANGED,
            options=BackendPlaybackOptions(shuffle=True, repeat=RepeatMode.ALL),
        ),
    )
    assert daemon.last_playback_options is not None

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.SESSION_INACTIVE))

    assert daemon.last_playback_options is None


async def test_queue_changed_event_is_ignored_for_now() -> None:
    """QUEUE_CHANGED snapshots are not consumed yet and skip the metadata push tail."""
    backend = QueueControlFakeBackend()
    provider, daemon, mass = _make_provider(backend, in_use_by_queue="queue1")

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.QUEUE_CHANGED,
            queue=BackendQueueState(),
            context_uri="spotify:playlist:ctx",
        ),
    )

    mass.players.audio_sources.update_metadata.assert_not_called()
    mass.players.audio_sources.update_options.assert_not_called()
    # the context memo still applies: it piggybacks on every event type
    assert daemon.last_context_uri == "spotify:playlist:ctx"


def test_audio_source_declares_ordering_with_queue_control() -> None:
    """A queue-control backend makes the AudioSource declare it orders its session."""
    backend = QueueControlFakeBackend()
    provider, daemon, _mass = _make_provider(backend)
    provider.config.name = "Spotify Connect Test"

    source = provider._build_audio_source(daemon)

    assert source.item_id == _PLAYER_ID
    assert (source.name, source.owner_player_id) == ("Spotify Connect Test", _PLAYER_ID)
    assert source.can_shuffle is True
    assert source.can_repeat is True
    # account verification arrives with the play redirect
    assert source.account_id is None


def test_audio_source_stays_transport_only_without_queue_control() -> None:
    """A transport-only backend leaves the AudioSource unable to order itself."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(backend)
    provider.config.name = "Spotify Connect Test"

    source = provider._build_audio_source(daemon)

    assert source.can_shuffle is False
    assert source.can_repeat is False


async def test_source_selected_takes_playback_back_via_backend() -> None:
    """Selecting the source without an active session replays the last context (take-back)."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        last_context_uri="spotify:playlist:ctx",
        last_track_uri="spotify:track:tr",
    )
    _player_with_volume(mass, 25)

    def _mark_playing() -> None:
        daemon.playing = True

    backend.on_acquire = _mark_playing

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    assert daemon.in_use_by_player == "queue1"
    assert daemon.active_player_id == "queue1"
    assert daemon.active_session_id == "sess1"
    assert backend.calls == [
        ("play", ("spotify:playlist:ctx", "spotify:track:tr")),
        ("set_volume", 25),
    ]


async def test_source_selected_resumes_active_session_via_backend() -> None:
    """Selecting the source with a paused-but-active session resumes it on the backend."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True)
    _player_with_volume(mass, 25)

    def _mark_playing() -> None:
        daemon.playing = True

    backend.on_acquire = _mark_playing

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    assert backend.calls == [("resume", None), ("set_volume", 25)]


async def test_source_selected_does_not_wait_for_volume_push() -> None:
    """Selecting the source returns while the backend still holds the volume push."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True)
    _player_with_volume(mass, 25)
    volume_tasks: list[asyncio.Task[None]] = []
    release = asyncio.Event()

    def _track_task(coro: Any) -> Any:
        task = _create_task(coro)
        volume_tasks.append(task)
        return task

    def _mark_playing() -> None:
        daemon.playing = True

    async def _set_volume_until_released(volume: int) -> None:
        # go-librespot answers only once the stream reads its audio
        await release.wait()
        backend.calls.append(("set_volume", volume))

    mass.create_task.side_effect = _track_task
    backend.on_acquire = _mark_playing
    backend.set_volume = _set_volume_until_released  # type: ignore[method-assign]

    async with asyncio.timeout(1):
        await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")
    assert backend.calls == [("resume", None)]

    release.set()
    await asyncio.gather(*volume_tasks)
    assert backend.calls == [("resume", None), ("set_volume", 25)]
    assert daemon.last_volume_sent == 25


@pytest.mark.parametrize(
    "session_active",
    [True, False],
    ids=["paused_session_not_resumed", "playback_not_taken_back"],
)
@pytest.mark.parametrize("reopened", [True, False], ids=["reopened", "requested_late"])
async def test_stream_requested_after_a_pause_leaves_playback_alone(
    session_active: bool, reopened: bool
) -> None:
    """A stream requested during a pause, again (Sonos) or late (Cast), claims nothing."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        session_active=session_active,
        active_player_id="queue1",
        last_context_uri="spotify:playlist:ctx",
    )
    _player_with_volume(mass, 25)
    # reopened: the same selection the provider streamed before
    daemon.streamed_playback_session_id = "pb1" if reopened else None
    _source_session(mass, "queue1", "pb1", paused=not reopened)

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess2")

    assert daemon.playing is False
    assert backend.calls == []
    assert daemon.in_use_by_player is None
    assert daemon.active_session_id is None


async def test_second_request_during_acquisition_takes_over_the_claim() -> None:
    """A renderer opening two requests at the start (Sonos) streams on the last of them."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True)
    _player_with_volume(mass, 25)
    mass.loop = asyncio.get_running_loop()
    _source_session(mass, "queue1", "pb1")

    first = asyncio.create_task(
        provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")
    )
    await asyncio.sleep(0)
    second = asyncio.create_task(
        provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess2")
    )
    await asyncio.sleep(0)
    daemon.playing = True
    await asyncio.gather(first, second)
    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")

    assert daemon.active_session_id == "sess2"
    assert daemon.in_use_by_player == "queue1"
    assert ("deactivate", None) not in backend.calls


@pytest.mark.parametrize("reopened", [True, False], ids=["reopened", "requested_late"])
async def test_resume_after_a_stream_requested_in_the_pause_restarts_playback(
    monkeypatch: pytest.MonkeyPatch, reopened: bool
) -> None:
    """A resume restarts playback; the teardown of a stream from the pause releases nothing."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True, active_player_id="queue1")
    daemon.streamed_playback_session_id = "pb1" if reopened else None
    _source_session(mass, "queue1", "pb1", paused=not reopened)
    # the speaker requests its stream during the pause and drops it again unnoticed
    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess2")

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    # the dropped stream only ends at the first write after the resume
    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess2")
    task = daemon.pending_play_media_task
    assert task is not None
    await task

    assert ("deactivate", None) not in backend.calls
    mass.player_queues.play_media.assert_awaited_once_with("queue1", _SOURCE_URI)


@pytest.mark.parametrize("claim_waits_for", ["previous_player", "unread_audio"])
async def test_a_pause_while_a_player_claims_the_source_stands(
    monkeypatch: pytest.MonkeyPatch, claim_waits_for: str
) -> None:
    """A pause during a stream request does not resume Spotify, and the next play is heard."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        session_active=True,
        active_player_id="queue_old" if claim_waits_for == "previous_player" else "queue1",
    )
    daemon.buffering = True
    _player_with_volume(mass, 25)
    _source_session(mass, "queue1", "pb1")
    mass.players.pause_audio_source = AsyncMock()

    async def _pause(*_args: Any) -> None:
        await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))

    def _mark_playing() -> None:
        daemon.playing = True

    backend.on_acquire = _mark_playing
    if claim_waits_for == "previous_player":
        mass.players.cmd_stop = AsyncMock(side_effect=_pause)
    else:
        monkeypatch.setattr(backend, "discard_unread_audio", _pause)

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    mass.players.pause_audio_source.assert_awaited_once_with("queue1", _PLAYER_ID, _INSTANCE_ID)
    assert ("resume", None) not in backend.calls

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    task = daemon.pending_play_media_task
    assert task is not None
    await task
    mass.player_queues.play_media.assert_awaited_once_with("queue1", _SOURCE_URI)


async def test_reselected_source_resumes_paused_session() -> None:
    """Selecting the source again on its player starts a fresh selection, which resumes."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, session_active=True)
    _player_with_volume(mass, 25)
    # a reselect starts a new playback session on the same player
    daemon.streamed_playback_session_id = "pb1"
    _source_session(mass, "queue1", "pb2")

    def _mark_playing() -> None:
        daemon.playing = True

    backend.on_acquire = _mark_playing

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess2")

    assert backend.calls == [("resume", None), ("set_volume", 25)]


async def test_stream_reopened_during_pause_stop_keeps_spotify_paused() -> None:
    """A Sonos reopening its stream while it is stopped after a pause keeps the pause."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="queue1",
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )
    _player_with_volume(mass, 25)
    daemon.streamed_playback_session_id = "pb1"
    _source_session(mass, "queue1", "pb1")
    stopped: list[str] = []

    async def _pause_audio_source(player_id: str, *_source: str) -> None:
        stopped.append(player_id)
        # the speaker drops its stream on the stop and requests it again at once
        await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
        await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess2")
        await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess2")

    mass.players.pause_audio_source = _pause_audio_source

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    for _ in range(3):
        await asyncio.sleep(0)

    assert stopped == ["queue1"]
    assert daemon.playing is False
    assert ("resume", None) not in backend.calls
    assert ("deactivate", None) not in backend.calls
    assert daemon.pending_pause_stop_task is None


async def test_get_stream_details_built_from_backend_stream_source() -> None:
    """StreamDetails mirror the backend's stream source, formats and live metadata."""
    backend = FakeBackend()
    provider, daemon, _mass = _make_provider(backend, playing=True)

    details = await provider.get_stream_details(_PLAYER_ID, MediaType.AUDIO_SOURCE)

    assert details.provider == _INSTANCE_ID
    assert details.item_id == _PLAYER_ID
    assert details.media_type is MediaType.AUDIO_SOURCE
    assert details.stream_type is StreamType.CUSTOM
    assert details.path is None
    assert details.extra_input_args == ["-fflags", "nobuffer"]
    assert details.audio_format is backend.audio_format
    assert details.decoded_audio_format is backend.decoded_audio_format
    assert details.stream_metadata is daemon.stream_metadata
    assert details.expiration == 0


async def test_get_stream_details_ask_to_be_paced() -> None:
    """A Connect backend delivers its audio faster than it plays, so the core must pace it."""
    backend = FakeBackend()
    provider, _daemon, _mass = _make_provider(backend, playing=True)

    details = await provider.get_stream_details(_PLAYER_ID, MediaType.AUDIO_SOURCE)

    assert details.needs_pacing


async def test_go_librespot_stream_source_is_custom_with_nobuffer() -> None:
    """The go-librespot backend delivers audio as a CUSTOM source with unbuffered input."""
    source = await object.__new__(GoLibrespotBackend).get_stream_source()

    assert source.stream_type is StreamType.CUSTOM
    assert source.path is None
    assert source.extra_input_args == ["-fflags", "nobuffer"]


@pytest.mark.parametrize(
    ("quality", "lossless", "codec", "bit_depth", "bit_rate"),
    [
        (AUDIO_QUALITY_LOSSLESS, True, ContentType.FLAC, 24, None),
        # an engine or item that cannot be served losslessly keeps the tier's ceiling
        (AUDIO_QUALITY_LOSSLESS, False, ContentType.VORBIS, 16, 320),
        (AUDIO_QUALITY_VERY_HIGH, False, ContentType.VORBIS, 16, 320),
        (AUDIO_QUALITY_HIGH, False, ContentType.VORBIS, 16, 160),
        (AUDIO_QUALITY_NORMAL, False, ContentType.VORBIS, 16, 96),
        ("future_tier", False, ContentType.VORBIS, 16, 320),
    ],
)
def test_the_advertised_source_format_follows_the_tier(
    quality: str,
    lossless: bool,
    codec: ContentType,
    bit_depth: int,
    bit_rate: int | None,
) -> None:
    """Every soloist/librespot engine advertises the tier it was configured with."""
    fmt = spotify_source_audio_format(quality, lossless=lossless)

    assert fmt.codec_type is codec
    assert fmt.sample_rate == 44100
    assert fmt.bit_depth == bit_depth
    assert fmt.channels == 2
    assert fmt.bit_rate == bit_rate


def _make_backend() -> GoLibrespotBackend:
    """Build a bare backend instance, enough to exercise event translation."""
    return object.__new__(GoLibrespotBackend)


@pytest.mark.parametrize(
    ("raw_type", "expected"),
    [
        ("active", BackendEventType.SESSION_ACTIVE),
        ("inactive", BackendEventType.SESSION_INACTIVE),
        ("playing", BackendEventType.PLAYING),
        ("paused", BackendEventType.PAUSED),
        ("stopped", BackendEventType.STOPPED),
        ("will_play", BackendEventType.OTHER),
        ("some_future_event", BackendEventType.OTHER),
    ],
)
def test_translate_event_maps_lifecycle_types(raw_type: str, expected: BackendEventType) -> None:
    """Raw lifecycle events map to their normalized type, unknown types to OTHER."""
    event = _make_backend()._translate_event(
        raw_type, {"context_uri": "spotify:playlist:ctx", "uri": "spotify:track:t1"}
    )
    assert event.type is expected
    assert event.context_uri == "spotify:playlist:ctx"
    assert event.track_uri == "spotify:track:t1"


def test_translate_event_maps_metadata_fields() -> None:
    """Metadata fields map 1:1 with millisecond durations converted to seconds."""
    event = _make_backend()._translate_event(
        "metadata",
        {
            "uri": "spotify:track:t1",
            "name": "Track Title",
            "artist_names": ["Main Artist", "Feat Artist"],
            "album_name": "The Album",
            "album_cover_url": "http://img.invalid/c.jpg",
            "duration": 215500,
            "position": 32900,
        },
    )
    assert event.type is BackendEventType.METADATA
    metadata = event.metadata
    assert metadata is not None
    assert metadata.track_uri == "spotify:track:t1"
    assert metadata.title == "Track Title"
    assert metadata.artist == "Main Artist"
    assert metadata.album == "The Album"
    assert metadata.image_url == "http://img.invalid/c.jpg"
    assert metadata.duration == 215.5
    assert metadata.position == 32.9


def test_translate_event_maps_seek_position_ms_to_seconds() -> None:
    """Seek events carry the position converted from milliseconds to seconds, to the ms."""
    event = _make_backend()._translate_event("seek", {"position": 61999})
    assert event.type is BackendEventType.POSITION
    assert event.position == 61.999


@pytest.mark.parametrize(
    ("value", "max_value", "expected_pct"),
    [
        (0, 100, 0),
        (50, 100, 50),
        (100, 100, 100),
        (33, 100, 33),
        (10, 16, 62),  # non-default scale, truncating conversion
    ],
)
def test_translate_event_scales_volume_to_percentage(
    value: int, max_value: int, expected_pct: int
) -> None:
    """Volume events translate the daemon's 0..max scale to a 0-100 percentage."""
    event = _make_backend()._translate_event("volume", {"value": value, "max": max_value})
    assert event.type is BackendEventType.VOLUME
    assert event.volume == expected_pct


def test_translate_event_volume_without_value_is_other() -> None:
    """A volume event without a value carries no volume and degrades to OTHER."""
    event = _make_backend()._translate_event("volume", {"max": 100})
    assert event.type is BackendEventType.OTHER
    assert event.volume is None


@pytest.mark.parametrize("stage", ["load", "playback"])
def test_translate_event_maps_playback_error_to_error(stage: str) -> None:
    """A failed track load or output carries the daemon's message as a backend error."""
    message = "failed creating stream for spotify:track:t1: media is restricted"
    event = _make_backend()._translate_event(
        "playback_error",
        {
            "context_uri": "spotify:playlist:ctx",
            "uri": "spotify:track:t1",
            "stage": stage,
            "kind": "restricted",
            "unplayable": True,
            "message": message,
        },
    )
    assert event.type is BackendEventType.ERROR
    assert event.error == message
    assert event.track_uri == "spotify:track:t1"


def test_translate_event_maps_lost_session_to_connection_lost() -> None:
    """A playback error for a session the daemon gave up on reports the connection as lost."""
    event = _make_backend()._translate_event(
        "playback_error",
        {"stage": "session", "kind": "network", "message": "lost the connection to Spotify"},
    )
    assert event.type is BackendEventType.CONNECTION_LOST


@pytest.mark.parametrize(
    ("stream_ends", "stopped_players"),
    [(True, []), (False, ["player-1"])],
    ids=["ending_stream_plays_out", "endless_stream_is_stopped"],
)
@pytest.mark.parametrize("playing", [True, False], ids=["playing", "buffering"])
async def test_stopped_only_stops_player_when_stream_does_not_end(
    playing: bool, stream_ends: bool, stopped_players: list[str]
) -> None:
    """The end of what Spotify plays leaves the player its buffered audio."""

    class _Backend(FakeBackend):
        @property
        def stream_ends_on_pause(self) -> bool:
            return stream_ends

    provider, daemon, mass = _make_provider(
        _Backend(), playing=playing, active_player_id="player-1"
    )
    daemon.buffering = not playing
    stopped: list[str] = []

    async def _cmd_stop(player_id: str) -> None:
        stopped.append(player_id)

    mass.players.cmd_stop = _cmd_stop

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.STOPPED))
    await asyncio.sleep(0)

    assert daemon.playing is False
    assert stopped == stopped_players


@pytest.mark.parametrize("playing", [True, False], ids=["playing", "buffering"])
async def test_paused_stops_player(playing: bool) -> None:
    """A pause silences the consuming player at once, and leaves it paused on the source."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, playing=playing, active_player_id="player-1")
    daemon.buffering = not playing
    mass.players.pause_audio_source = AsyncMock()
    mass.players.cmd_stop = AsyncMock()

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    await asyncio.sleep(0)

    assert daemon.playing is False
    mass.players.pause_audio_source.assert_awaited_once_with("player-1", _PLAYER_ID, _INSTANCE_ID)
    # a stop would give up the source
    mass.players.cmd_stop.assert_not_awaited()
    # the claim survives so the next 'playing' event can resume playback
    assert daemon.active_player_id == "player-1"
    # the finished stop task's handle is dropped again
    await asyncio.sleep(0)
    assert daemon.pending_pause_stop_task is None


@pytest.mark.parametrize("playing", [True, False], ids=["playing", "buffering"])
async def test_duplicate_paused_events_stop_player_once(playing: bool) -> None:
    """The backend reports a pause via multiple events; only one stop is issued."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, playing=playing, active_player_id="player-1")
    daemon.buffering = not playing
    stopped: list[str] = []

    async def _pause_audio_source(player_id: str, *_source: str) -> None:
        stopped.append(player_id)

    mass.players.pause_audio_source = _pause_audio_source

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    await asyncio.sleep(0)

    assert stopped == ["player-1"]


@pytest.mark.parametrize("resumed", [BackendEventType.PLAYING, BackendEventType.BUFFERING])
async def test_resume_cancels_pending_pause_stop(resumed: BackendEventType) -> None:
    """A quick resume cancels the in-flight pause-stop so it can't kill the new stream."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend, playing=True, active_player_id="player-1", in_use_by_queue="queue1"
    )
    stop_started = asyncio.Event()
    stopped: list[str] = []

    async def _pause_audio_source(player_id: str, *_source: str) -> None:
        stop_started.set()
        await asyncio.sleep(3600)  # an unresponsive player holds the stop in flight
        stopped.append(player_id)

    mass.players.pause_audio_source = _pause_audio_source

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    task = daemon.pending_pause_stop_task
    assert task is not None
    async with asyncio.timeout(1.0):
        await stop_started.wait()

    await provider._handle_backend_event(daemon, BackendEvent(resumed))

    assert daemon.pending_pause_stop_task is None
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert stopped == []  # the stale stop never reached the player


@pytest.mark.parametrize("resumed", [BackendEventType.PLAYING, BackendEventType.BUFFERING])
@pytest.mark.parametrize("stop_seconds", [0, 3600], ids=["stop_done", "stop_in_flight"])
async def test_resume_before_the_stopped_stream_ends_restarts_playback(
    monkeypatch: pytest.MonkeyPatch, stop_seconds: int, resumed: BackendEventType
) -> None:
    """A quick resume starts playback anew; the late end of the old stream releases nothing."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="queue1",
        in_use_by_queue="queue1",
        active_session_id="sess1",
    )

    async def _pause_audio_source(*_args: str) -> None:
        await asyncio.sleep(stop_seconds)

    mass.players.pause_audio_source = _pause_audio_source

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    for _ in range(3):
        await asyncio.sleep(0)
    await provider._handle_backend_event(daemon, BackendEvent(resumed))
    await provider.on_source_unselected(_PLAYER_ID, "queue1", "sess1")
    task = daemon.pending_play_media_task
    assert task is not None
    await task

    assert ("deactivate", None) not in backend.calls
    mass.player_queues.play_media.assert_awaited_once_with("queue1", _SOURCE_URI)


async def test_released_source_cancels_pending_pause_stop() -> None:
    """A player that moved on to something else is not stopped by a pause from before."""
    provider, daemon, mass = _make_provider(
        FakeBackend(), playing=True, session_active=True, active_player_id="queue1"
    )
    stopped: list[str] = []
    lock = asyncio.Lock()
    await lock.acquire()

    async def _pause_audio_source(player_id: str, *_source: str) -> None:
        async with lock:
            stopped.append(player_id)

    mass.players.pause_audio_source = _pause_audio_source

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    await asyncio.sleep(0)
    await provider.on_source_released(_PLAYER_ID, "queue1")
    lock.release()
    for _ in range(3):
        await asyncio.sleep(0)

    assert stopped == []


async def test_paused_replaces_pending_pause_stop() -> None:
    """A new pause-stop supersedes a still-pending one instead of piling up."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(backend, playing=True, active_player_id="player-1")
    mass.players.pause_audio_source = AsyncMock()
    stale: Any = MagicMock()
    stale.done.return_value = False
    daemon.pending_pause_stop_task = stale

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))

    stale.cancel.assert_called_once()
    assert daemon.pending_pause_stop_task is not stale
    # let the replacement stop task run to completion (and drop its handle)
    for _ in range(3):
        await asyncio.sleep(0)
    assert daemon.pending_pause_stop_task is None
    mass.players.pause_audio_source.assert_awaited_once()


async def test_handoff_kick_cannot_release_the_session() -> None:
    """An old stream's teardown during the handoff kick must not deactivate the session."""
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="queue_old",
        in_use_by_queue="queue_old",
        active_session_id="sess_old",
    )
    _player_with_volume(mass, 25)

    async def _stop_old_player(_player_id: str) -> None:
        # a fast player: its stream teardown completes within the awaited stop, so
        # only the already-replaced session id keeps this from releasing the session
        await provider.on_source_unselected(_PLAYER_ID, "queue_old", "sess_old")

    mass.players.cmd_stop = AsyncMock(side_effect=_stop_old_player)

    await provider.on_source_selected(_PLAYER_ID, "proto_new", "queue_new", "sess_new")

    assert ("deactivate", None) not in backend.calls
    assert daemon.in_use_by_player == "queue_new"
    assert daemon.active_session_id == "sess_new"
    assert daemon.active_player_id == "queue_new"
    mass.players.cmd_stop.assert_awaited_once_with("queue_old")


def _resync_output(mass: MagicMock) -> AsyncMock:
    """
    Make the player's output re-sync.

    :return: A mock awaited with the position the output read, once per re-sync.
    """
    output = mass.players.get_player.return_value.resolve_output_protocol.return_value
    # a single player's protocol renders its own stream
    output.resolve_output_protocol.return_value = output
    resync = AsyncMock()

    async def _resync_live_source(get_position: Any) -> None:
        await resync(get_position())

    output.resync_live_source = _resync_live_source
    return resync


async def _let_the_resync_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _set_clock(monkeypatch: pytest.MonkeyPatch, now: list[float]) -> None:
    """Make the provider's wall clock read now[0]."""
    monkeypatch.setattr(
        "music_assistant.providers.spotify_connect.provider.time.time", lambda: now[0]
    )


async def test_seeking_from_the_player_resyncs_its_queued_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seek drops what the player queued, so the new position is heard right away."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, _daemon, mass = _make_provider(
        FakeBackend(), playing=True, active_player_id="player1"
    )
    resync = _resync_output(mass)

    await provider.on_source_control(_PLAYER_ID, SourceControl.SEEK, 42)
    await _let_the_resync_run()

    resync.assert_awaited_once()


async def test_seeking_from_the_player_resyncs_to_the_seek_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-sync uses the target, even before the backend reports the new position."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    resync = _resync_output(mass)
    _set_clock(monkeypatch, [100.0])
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=10)
    )

    await provider.on_source_control(_PLAYER_ID, SourceControl.SEEK, 42)
    await _let_the_resync_run()

    resync.assert_awaited_once_with(42.0)


async def test_a_pause_without_a_position_report_is_not_a_seek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Time spent paused does not count as playback when the backend resumes."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    daemon.stream_metadata.uri = "spotify:track:a"
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)

    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=10)
    )
    now[0] = 105.0
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    now[0] = 165.0
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    now[0] = 170.0
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=20)
    )
    await _let_the_resync_run()

    resync.assert_not_awaited()


async def test_a_position_jump_during_playback_resyncs_the_player(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seek made in the Spotify app shows up as a jump in the reported position."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    daemon.stream_metadata.uri = "spotify:track:a"
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)

    for at, position in ((100.0, 10), (105.0, 15)):
        now[0] = at
        await provider._handle_backend_event(
            daemon, BackendEvent(BackendEventType.POSITION, position=position)
        )
    await _let_the_resync_run()
    # playback moving on as expected is not a seek
    resync.assert_not_awaited()

    now[0] = 106.0
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=80)
    )
    await _let_the_resync_run()

    resync.assert_awaited_once_with(80.0)


async def test_a_seek_on_a_sync_group_resyncs_the_protocol_of_its_leader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group whose leader plays its stream is re-synced through that leader's protocol."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, _daemon, mass = _make_provider(
        FakeBackend(), playing=True, active_player_id="syncgroup1"
    )
    group_protocol = mass.players.get_player.return_value.resolve_output_protocol.return_value
    group_protocol.resync_live_source = AsyncMock()
    leader_protocol = MagicMock(resync_live_source=AsyncMock())
    group_protocol.resolve_output_protocol.return_value = leader_protocol

    await provider.on_source_control(_PLAYER_ID, SourceControl.SEEK, 42)
    await _let_the_resync_run()

    leader_protocol.resync_live_source.assert_awaited_once()
    group_protocol.resync_live_source.assert_not_awaited()


@pytest.mark.parametrize(("jump", "resynced"), [(1.9, False), (2.1, True)])
async def test_a_position_jump_of_more_than_two_seconds_is_a_seek(
    monkeypatch: pytest.MonkeyPatch, jump: float, resynced: bool
) -> None:
    """
    A report up to 2 s off where playback should be is the backend's own jitter, not a seek.

    :param jump: How far the reported position is off, in seconds.
    :param resynced: Whether the player re-syncs.
    """
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=10)
    )

    now[0] = 105.0
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=15 + jump)
    )
    await _let_the_resync_run()

    assert resync.await_count == int(resynced)


async def test_a_seek_reported_only_as_a_position_after_metadata_resyncs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend that reports a position only on a seek is measured against the metadata."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.METADATA,
            metadata=BackendTrackMetadata(track_uri="spotify:track:a", position=10),
        ),
    )
    now[0] = 105.0
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=80)
    )
    await _let_the_resync_run()

    resync.assert_awaited_once_with(80.0)


async def test_selecting_the_source_does_not_resync_the_player() -> None:
    """A start keeps the audio read while the speaker starts up, so the intro is heard."""
    backend = QueueControlFakeBackend()
    provider, _daemon, mass = _make_provider(backend, playing=True, session_active=True)
    _player_with_volume(mass, 25)
    resync = _resync_output(mass)

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")
    await _let_the_resync_run()

    resync.assert_not_awaited()


async def test_a_pause_and_a_resume_refresh_the_players_position() -> None:
    """The player is told the position moved, so a resume does not count the paused time."""
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    daemon.in_use_by_player = "player1"

    for event_type in (
        BackendEventType.PAUSED,
        BackendEventType.PLAYING,
        BackendEventType.PLAYING,
    ):
        await provider._handle_backend_event(daemon, BackendEvent(event_type))

    assert mass.players.trigger_player_update.call_args_list == [call("player1"), call("player1")]


async def test_a_resume_after_a_pause_stop_refreshes_the_active_player() -> None:
    """A pause that stopped the player dropped the stream's claim; the active player is told."""
    provider, daemon, mass = _make_provider(FakeBackend(), active_player_id="player1")
    daemon.in_use_by_player = None

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))

    mass.players.trigger_player_update.assert_called_once_with("player1")


async def test_a_start_settles_a_seek_still_waiting_to_resync() -> None:
    """The new stream already plays from Spotify's position, so a waiting re-sync is dropped."""
    backend = QueueControlFakeBackend()
    provider, daemon, mass = _make_provider(backend, playing=True, session_active=True)
    _player_with_volume(mass, 25)

    await provider.on_source_selected(_PLAYER_ID, "proto1", "queue1", "sess1")

    mass.cancel_task.assert_any_call(f"spotify_connect_resync_{daemon.player_id}")


async def test_a_seek_made_while_paused_is_heard_from_the_new_stream_on_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pause lets the player's stream go, so the resume plays a new one from the new position."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    provider, daemon, mass = _make_provider(
        FakeBackend(),
        playing=True,
        session_active=True,
        active_player_id="player1",
        in_use_by_queue="player1",
        active_session_id="sess1",
    )
    _player_with_volume(mass, 25)
    mass.players.pause_audio_source = AsyncMock()
    resync = _resync_output(mass)
    _set_clock(monkeypatch, [100.0])
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=20)
    )

    async def _stream_opens(*_args: Any) -> None:
        await provider.on_source_selected(_PLAYER_ID, "proto1", "player1", "sess2")

    mass.player_queues.play_media = AsyncMock(side_effect=_stream_opens)

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    await _let_the_resync_run()
    mass.players.pause_audio_source.assert_awaited_once()
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=90)
    )
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    assert daemon.pending_play_media_task is not None
    await daemon.pending_play_media_task
    await _let_the_resync_run()

    mass.player_queues.play_media.assert_called_once_with("player1", _SOURCE_URI)
    assert daemon.stream_metadata.elapsed_time == 90
    resync.assert_not_awaited()


async def test_a_track_that_starts_seconds_in_after_buffering_is_not_a_seek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Soloist reports a new track at 0 while buffering; with crossfade on it then plays seconds in.

    That jump is the track's start, not a seek.
    """
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)

    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.METADATA,
            metadata=BackendTrackMetadata(track_uri="spotify:track:b", position=0),
        ),
    )
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.BUFFERING))
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=0)
    )
    now[0] = 100.2
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=3.92)
    )
    await _let_the_resync_run()

    resync.assert_not_awaited()


async def test_a_seek_reported_while_buffering_resyncs_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Soloist reports a seek at the new position while buffering, then again once it plays."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=10)
    )

    now[0] = 105.0
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.BUFFERING))
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=178.4)
    )
    await _let_the_resync_run()
    now[0] = 105.1
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=178.4)
    )
    await _let_the_resync_run()

    resync.assert_awaited_once_with(178.4)


async def test_a_new_track_starting_from_zero_is_not_a_seek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The position resetting for the next track does not re-sync the player."""
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    daemon.stream_metadata.uri = "spotify:track:a"
    resync = _resync_output(mass)
    _set_clock(monkeypatch, [100.0])

    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=200)
    )
    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.METADATA,
            metadata=BackendTrackMetadata(track_uri="spotify:track:b", position=0),
        ),
    )
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=0)
    )
    await _let_the_resync_run()

    resync.assert_not_awaited()


async def test_a_position_correction_is_not_a_seek(monkeypatch: pytest.MonkeyPatch) -> None:
    """A track a Spotify Mix started seconds in reports that late, which is no seek (#7611)."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)
    await provider._handle_backend_event(
        daemon,
        BackendEvent(
            BackendEventType.METADATA,
            metadata=BackendTrackMetadata(track_uri="spotify:track:b", position=0),
        ),
    )
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=0, correction=True)
    )

    now[0] = 114.9
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=21.8, correction=True)
    )
    await _let_the_resync_run()

    assert daemon.stream_metadata.elapsed_time == 21.8
    resync.assert_not_awaited()


async def test_a_session_that_moves_over_at_its_position_is_not_a_seek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session landing mid-track reports its position before it plays, which is no seek."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), active_player_id="player1")
    resync = _resync_output(mass)
    _set_clock(monkeypatch, [100.0])

    for event in (
        BackendEvent(
            BackendEventType.METADATA,
            metadata=BackendTrackMetadata(track_uri="spotify:track:a", position=0),
        ),
        BackendEvent(BackendEventType.POSITION, position=97),
        BackendEvent(BackendEventType.PLAYING),
        BackendEvent(BackendEventType.POSITION, position=97),
    ):
        await provider._handle_backend_event(daemon, event)
    await _let_the_resync_run()

    assert daemon.stream_metadata.elapsed_time == 97
    resync.assert_not_awaited()


async def test_starting_playback_does_not_resync_the_player(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start from the Spotify app plays the track from its start, without a re-sync."""
    monkeypatch.setattr(provider_mod, "PLAY_MEDIA_DEBOUNCE_S", 0.01)
    provider, daemon, mass = _make_provider(
        FakeBackend(), session_active=True, active_player_id="player1"
    )
    _player_with_volume(mass, 25)
    resync = _resync_output(mass)

    async def _stream_opens(*_args: Any) -> None:
        # the player opens the source's stream, which selects it
        await provider.on_source_selected(_PLAYER_ID, "proto1", "player1", "sess1")

    mass.player_queues.play_media = AsyncMock(side_effect=_stream_opens)

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    assert daemon.pending_play_media_task is not None
    await daemon.pending_play_media_task
    await _let_the_resync_run()

    mass.player_queues.play_media.assert_called_once_with("player1", _SOURCE_URI)
    resync.assert_not_awaited()


async def test_a_repeated_track_is_not_a_seek(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same track starting over (repeat one) reports its uri at 0, which is no seek."""
    monkeypatch.setattr(provider_mod, "SEEK_RESYNC_SETTLE_S", 0)
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    resync = _resync_output(mass)
    now = [100.0]
    _set_clock(monkeypatch, now)
    track = BackendTrackMetadata(track_uri="spotify:track:a", position=0)

    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.METADATA, metadata=track)
    )
    now[0] = 300.0
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.METADATA, metadata=track)
    )
    await _let_the_resync_run()

    resync.assert_not_awaited()


async def test_a_pause_cancels_a_pending_resync() -> None:
    """A re-sync waiting for audio a paused source no longer delivers is cancelled."""
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))

    mass.cancel_task.assert_any_call(f"spotify_connect_resync_{daemon.player_id}")


async def test_a_plain_pause_and_resume_does_not_resync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resuming without a seek leaves the player's queue alone."""
    provider, daemon, mass = _make_provider(FakeBackend(), playing=True, active_player_id="player1")
    daemon.stream_metadata.uri = "spotify:track:a"
    resync = _resync_output(mass)
    _set_clock(monkeypatch, [100.0])
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=20)
    )

    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PAUSED))
    await provider._handle_backend_event(
        daemon, BackendEvent(BackendEventType.POSITION, position=20)
    )
    await provider._handle_backend_event(daemon, BackendEvent(BackendEventType.PLAYING))
    await _let_the_resync_run()

    resync.assert_not_awaited()


@pytest.mark.parametrize(
    "event_type", [BackendEventType.SESSION_INACTIVE, BackendEventType.CONNECTION_LOST]
)
async def test_the_session_ending_cancels_a_running_resync(event_type: BackendEventType) -> None:
    """A re-sync would wait for audio a session that ended no longer sends."""
    provider, daemon, mass = _make_provider(
        FakeBackend(), playing=True, session_active=True, active_player_id="player1"
    )

    await provider._handle_backend_event(daemon, BackendEvent(event_type))

    mass.cancel_task.assert_any_call(f"spotify_connect_resync_{daemon.player_id}")


async def test_reselect_during_handoff_kick_is_no_reopen(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request keeps the selection it came for when the target is reselected meanwhile."""
    monkeypatch.setattr(provider_mod, "STREAM_REOPEN_GRACE_S", 0)
    backend = FakeBackend()
    provider, daemon, mass = _make_provider(
        backend,
        playing=True,
        session_active=True,
        active_player_id="queue_old",
        in_use_by_queue="queue_old",
        active_session_id="sess_old",
        last_context_uri="spotify:playlist:ctx",
    )
    _player_with_volume(mass, 25)
    _source_session(mass, "queue_new", "pb1")

    async def _reselect_while_stopping(_player_id: str) -> None:
        _source_session(mass, "queue_new", "pb2")

    mass.players.cmd_stop = AsyncMock(side_effect=_reselect_while_stopping)

    await provider.on_source_selected(_PLAYER_ID, "proto_new", "queue_new", "sess1")
    # the superseded request ends while it still holds the claim, releasing Spotify
    await provider.on_source_unselected(_PLAYER_ID, "queue_new", "sess1")
    assert daemon.pending_release_task is not None
    await daemon.pending_release_task
    assert ("deactivate", None) in backend.calls
    daemon.playing = False
    daemon.spotify_session_active = False
    backend.calls.clear()

    def _mark_playing() -> None:
        daemon.playing = True

    backend.on_acquire = _mark_playing

    # the request of the new selection takes playback back instead of staying silent
    await provider.on_source_selected(_PLAYER_ID, "proto_new", "queue_new", "sess2")

    assert backend.calls == [("play", ("spotify:playlist:ctx", None)), ("set_volume", 25)]
