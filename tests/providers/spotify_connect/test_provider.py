"""Tests for the Spotify Connect provider."""

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
from music_assistant_models.enums import ConfigEntryType, EventType, ProviderType
from music_assistant_models.errors import PlayerUnavailableError
from music_assistant_models.event import MassEvent
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.constants import CONF_CROSSFADE_DURATION
from music_assistant.helpers.player import PlayerAvailabilityTracker
from music_assistant.providers.spotify_connect import (
    BACKEND_SOLOIST,
    CONF_API_KEY,
    CONF_BACKEND,
    CONF_SOLOIST_CONSENT,
    CONF_VOLUME_MODE,
    SpotifyConnectProvider,
)
from music_assistant.providers.spotify_connect.base import (
    AUDIO_QUALITY_HIGH,
    AUDIO_QUALITY_LOSSLESS,
)
from music_assistant.providers.spotify_connect.go_librespot.backend import (
    API_PORT_RANGE_END,
    API_PORT_RANGE_START,
    SPOTIFY_REFUSAL_WARNINGS,
    GoLibrespotBackend,
)
from music_assistant.providers.spotify_connect.go_librespot.client import GoLibrespotClient
from music_assistant.providers.spotify_connect.helpers import generate_device_id
from music_assistant.providers.spotify_connect.models import (
    BackendEvent,
    BackendEventType,
    BackendTrackMetadata,
)
from music_assistant.providers.spotify_connect.provider import (
    CONF_AUDIO_QUALITY,
    CONF_LOUDNESS_NORMALIZATION,
    _PlayerDaemon,
)
from music_assistant.providers.spotify_connect.soloist.backend import (
    VOLUME_MODE_SYNC_SPOTIFY,
    SoloistBackend,
)
from tests.common import MockProvider, attach_mock, mock_player_mass

# the connected player the tested daemon is bound to; doubles as the source item_id
_PLAYER_ID = "player1"

# go-librespot log lines of Spotify refusing the login and a track's audio key
_LOGIN_REFUSED_LINE = (
    'level=error msg="failed creating new session from iPhone" error="failed authenticating '
    'with login5: failed authenticating with login5: INVALID_CREDENTIALS"'
)
_AUDIO_KEY_REFUSED_LINE = (
    'level=warning msg="failed handling dealer request" error="failed loading current track '
    "(transfer): failed creating stream for spotify:track:abc: failed retrieving audio key: "
    'failed retrieving aes key with code 1"'
)


def _make_daemon(publish_name: str = "Test Speaker") -> _PlayerDaemon:
    """Build a bare daemon state bound to the test player."""
    return _PlayerDaemon(
        player_id=_PLAYER_ID,
        safe_player_id=_PLAYER_ID,
        publish_name=publish_name,
        stream_metadata=StreamMetadata(title=f"Spotify Connect | {publish_name}"),
    )


async def test_backend_start_probes_api_port_on_ipv4_loopback() -> None:
    """The daemon API port is selected on the address go-librespot binds."""
    backend = object.__new__(GoLibrespotBackend)
    backend.mass = MagicMock()
    backend.logger = MagicMock()
    backend.mass.create_task.side_effect = lambda coroutine: coroutine.close()

    with (
        patch(
            "music_assistant.providers.spotify_connect.go_librespot.backend"
            ".get_go_librespot_binary",
            return_value="/usr/bin/go-librespot",
        ),
        patch(
            "music_assistant.providers.spotify_connect.go_librespot.backend.select_free_port",
            new=AsyncMock(return_value=38801),
        ) as select_port,
    ):
        await backend.start()

    select_port.assert_awaited_once_with(API_PORT_RANGE_START, API_PORT_RANGE_END, host="127.0.0.1")
    assert backend._client is not None
    assert backend._client.base_url == "http://127.0.0.1:38801"


@pytest.mark.parametrize(
    ("daemon_events", "expected"),
    [
        pytest.param(
            ["active", "playing", "paused", "playing"],
            [
                BackendEventType.SESSION_ACTIVE,
                BackendEventType.PLAYING,
                BackendEventType.PAUSED,
                BackendEventType.PLAYING,
            ],
            id="transfer",
        ),
        pytest.param(
            ["playing", "paused", "playing"],
            [
                BackendEventType.SESSION_ACTIVE,
                BackendEventType.PLAYING,
                BackendEventType.PAUSED,
                BackendEventType.PLAYING,
            ],
            id="play_request",
        ),
        pytest.param(
            ["active", "playing", "inactive", "stopped", "playing"],
            [
                BackendEventType.SESSION_ACTIVE,
                BackendEventType.PLAYING,
                BackendEventType.SESSION_INACTIVE,
                BackendEventType.STOPPED,
                BackendEventType.SESSION_ACTIVE,
                BackendEventType.PLAYING,
            ],
            id="play_request_after_deselect",
        ),
    ],
)
async def test_go_librespot_reports_an_active_session_once(
    daemon_events: list[str], expected: list[BackendEventType]
) -> None:
    """A session is reported as active once, also when playback started on request."""
    backend = object.__new__(GoLibrespotBackend)
    backend.logger = MagicMock()
    backend.name = "Spotify Test"
    backend._session_active = False
    backend._event_callback = event_callback = AsyncMock()

    for event_type in daemon_events:
        await backend._handle_event(event_type, {})

    assert [call.args[0].type for call in event_callback.await_args_list] == expected


async def test_go_librespot_reports_a_new_session_after_losing_one() -> None:
    """After the daemon lost its Spotify session, the next playback is a new session."""
    backend = object.__new__(GoLibrespotBackend)
    backend.logger = MagicMock()
    backend.name = "Spotify Test"
    backend._session_active = False
    backend._event_callback = event_callback = AsyncMock()

    await backend._handle_event("active", {})
    await backend._handle_event("playing", {})
    await backend._handle_event("playback_error", {"stage": "session", "kind": "network"})
    await backend._handle_event("playing", {})

    assert [call.args[0].type for call in event_callback.await_args_list] == [
        BackendEventType.SESSION_ACTIVE,
        BackendEventType.PLAYING,
        BackendEventType.CONNECTION_LOST,
        BackendEventType.SESSION_ACTIVE,
        BackendEventType.PLAYING,
    ]
    backend.logger.warning.assert_called_once()


async def test_daemon_runner_reselects_api_port_when_taken(tmp_path: Path) -> None:
    """An API port taken while the daemon was down is replaced before (re)starting."""
    backend = object.__new__(GoLibrespotBackend)
    backend.mass = MagicMock()
    backend.mass.streams.get_source_ip = AsyncMock(return_value="192.168.1.5")
    backend.logger = MagicMock()
    backend.name = "Spotify Test"
    backend.cache_dir = str(tmp_path)
    backend._binary = "/usr/bin/go-librespot"
    backend._api_port = 38800
    backend._client = GoLibrespotClient(backend.mass, "http://127.0.0.1:38800", backend.logger)
    backend._event_callback = AsyncMock()
    # exit the supervisor loop after a single iteration
    backend._stop_called = True
    backend._restart_error_count = 0

    async def _no_stderr() -> AsyncGenerator[str]:
        return
        yield

    proc = MagicMock()
    proc.start = AsyncMock()
    proc.close = AsyncMock()
    proc.iter_stderr = _no_stderr

    with (
        patch(
            "music_assistant.providers.spotify_connect.go_librespot.backend.is_port_in_use",
            new=AsyncMock(return_value=True),
        ) as port_probe,
        patch(
            "music_assistant.providers.spotify_connect.go_librespot.backend.select_free_port",
            new=AsyncMock(return_value=38801),
        ),
        patch(
            "music_assistant.providers.spotify_connect.go_librespot.backend.AsyncProcess",
            return_value=proc,
        ),
        patch.object(GoLibrespotBackend, "_write_config") as write_config,
    ):
        await backend._daemon_runner()

    port_probe.assert_awaited_once_with(38800, host="127.0.0.1")
    assert backend._api_port == 38801
    assert backend._client.base_url == "http://127.0.0.1:38801"
    # the daemon config pins the advertisement to the player-facing interface
    write_config.assert_called_once_with("192.168.1.5")


@pytest.mark.parametrize(
    ("stderr_lines", "expected_markers"),
    [
        pytest.param(
            [_LOGIN_REFUSED_LINE, _LOGIN_REFUSED_LINE],
            ["INVALID_CREDENTIALS"],
            id="login_refused",
        ),
        pytest.param(
            [_AUDIO_KEY_REFUSED_LINE, _AUDIO_KEY_REFUSED_LINE],
            ["failed retrieving aes key"],
            id="audio_key_refused",
        ),
        pytest.param(
            [_AUDIO_KEY_REFUSED_LINE, _LOGIN_REFUSED_LINE, _AUDIO_KEY_REFUSED_LINE],
            ["failed retrieving aes key", "INVALID_CREDENTIALS"],
            id="both_refused",
        ),
        pytest.param(
            [
                'level=info msg="authenticated Login5" username="user"',
                'level=warning msg="failed loading track" error="track is not available"',
            ],
            [],
            id="unrelated",
        ),
    ],
)
async def test_daemon_runner_warns_once_per_spotify_refusal(
    tmp_path: Path, stderr_lines: list[str], expected_markers: list[str]
) -> None:
    """Spotify refusing the daemon logs one warning per kind, also across daemon restarts."""
    mass = MagicMock()
    mass.cache_path = str(tmp_path)
    mass.streams.get_source_ip = AsyncMock(return_value=None)
    logger = MagicMock()
    backend = GoLibrespotBackend(
        mass,
        identity_key="identity",
        publish_name="Test Speaker",
        name="Spotify Test",
        logger=logger,
        event_callback=AsyncMock(),
    )
    backend._binary = "/usr/bin/go-librespot"
    backend._client = GoLibrespotClient(mass, "http://127.0.0.1:38800", logger)
    # exit the supervisor loop after a single daemon run
    backend._stop_called = True

    def _daemon_process(*_args: Any, **_kwargs: Any) -> MagicMock:
        async def _stderr() -> AsyncGenerator[str]:
            for line in stderr_lines:
                yield line

        proc = MagicMock()
        proc.start = AsyncMock()
        proc.close = AsyncMock()
        proc.iter_stderr = _stderr
        return proc

    with (
        patch(
            "music_assistant.providers.spotify_connect.go_librespot.backend.is_port_in_use",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "music_assistant.providers.spotify_connect.go_librespot.backend.AsyncProcess",
            side_effect=_daemon_process,
        ),
        patch.object(GoLibrespotBackend, "_write_config"),
    ):
        # a restarted daemon logs the same refusals again
        await backend._daemon_runner()
        await backend._daemon_runner()

    assert [call.args for call in logger.warning.call_args_list] == [
        (SPOTIFY_REFUSAL_WARNINGS[marker], "Test Speaker") for marker in expected_markers
    ]


async def test_deactivate_keeps_reading_until_the_daemon_stopped() -> None:
    """A daemon that waits for its audio to be read can still be released."""
    audio_read = asyncio.Event()
    reads = 0

    async def _read(_size: int) -> bytes:
        nonlocal reads
        reads += 1
        audio_read.set()
        await asyncio.sleep(0)
        return b"\x00" * 64

    backend = object.__new__(GoLibrespotBackend)
    backend.mass = MagicMock()
    backend.mass.create_task.side_effect = asyncio.create_task
    backend._proc = MagicMock(read=_read)
    backend._client = MagicMock()
    backend._client.stop = AsyncMock(side_effect=audio_read.wait)

    async with asyncio.timeout(1):
        await backend.deactivate()

    backend._client.stop.assert_awaited_once()
    # the audio of a next session is left to its own stream
    await asyncio.sleep(0)
    reads_after_stop = reads
    await asyncio.sleep(0.01)
    assert reads == reads_after_stop


def _volume_sync_provider(
    volume_level: int | None,
    group_volume: int | None = None,
) -> tuple[SpotifyConnectProvider, _PlayerDaemon, AsyncMock]:
    """
    Build a minimal provider whose linked player reports the given volume.

    :param volume_level: The player's own volume level, None for a group.
    :param group_volume: The group volume, defaulting to the player's own level as it
        does for anything that is not a group.
    """
    provider = object.__new__(SpotifyConnectProvider)
    provider.mass = MagicMock()
    provider.mass.players.audio_sources.get.return_value = MagicMock(
        playback_session_id="playback-session"
    )
    provider.logger = MagicMock()
    daemon = _make_daemon()
    backend = MagicMock()
    set_volume = AsyncMock()
    backend.set_volume = set_volume
    daemon.backend = backend
    provider._daemons = {_PLAYER_ID: daemon}
    player = MagicMock()
    player.volume_level = volume_level
    player.group_volume = volume_level if group_volume is None else group_volume
    provider.mass.players.get_player.return_value = player
    return provider, daemon, set_volume


async def test_sync_player_volume_pushes_player_volume_to_backend() -> None:
    """The player's volume is pushed to the backend and cached for echo dedupe."""
    provider, daemon, set_volume = _volume_sync_provider(50)

    await provider._sync_player_volume_to_spotify(daemon, "player1")

    set_volume.assert_awaited_once_with(50)
    assert daemon.last_volume_sent == 50


async def test_sync_player_volume_pushes_when_cache_matches() -> None:
    """The push is unconditional: the backend's volume resets between sessions."""
    provider, daemon, set_volume = _volume_sync_provider(50)
    daemon.last_volume_sent = 50

    await provider._sync_player_volume_to_spotify(daemon, "player1")

    set_volume.assert_awaited_once_with(50)


async def test_sync_player_volume_skips_when_volume_unknown() -> None:
    """No push happens when the player does not expose a volume level."""
    provider, daemon, set_volume = _volume_sync_provider(None)

    await provider._sync_player_volume_to_spotify(daemon, "player1")

    set_volume.assert_not_awaited()
    assert daemon.last_volume_sent is None


async def test_sync_player_volume_pushes_group_volume_for_a_group() -> None:
    """A group has no volume of its own, so its group volume is what gets pushed."""
    provider, daemon, set_volume = _volume_sync_provider(None, group_volume=44)

    await provider._sync_player_volume_to_spotify(daemon, "player1")

    # the backend otherwise keeps its 100% default and the first press blasts the group
    # (music-assistant/support#6218)
    set_volume.assert_awaited_once_with(44)


async def test_sync_player_volume_prefers_the_players_own_level_over_the_group() -> None:
    """A sync leader is commanded on its own, so its own level is what the app must show."""
    provider, daemon, set_volume = _volume_sync_provider(30, group_volume=60)

    await provider._sync_player_volume_to_spotify(daemon, "player1")

    # cmd_volume_set only redirects a PlayerType.GROUP, so a leader is commanded on its
    # own and pushing its group's 60 would send the first press to ~62
    set_volume.assert_awaited_once_with(30)


async def test_sync_player_volume_skips_a_group_with_no_powered_members() -> None:
    """group_volume reads powered members only, so it can be unknown before playback."""
    provider, daemon, set_volume = _volume_sync_provider(None)

    await provider._sync_player_volume_to_spotify(daemon, "player1")

    set_volume.assert_not_awaited()


async def test_sync_player_volume_restores_cache_on_failure() -> None:
    """A failed push restores the dedupe cache so a retry is not wrongly deduped."""
    provider, daemon, set_volume = _volume_sync_provider(50)
    set_volume.side_effect = OSError("daemon gone")

    await provider._sync_player_volume_to_spotify(daemon, "player1")

    assert daemon.last_volume_sent is None


async def test_volume_change_after_the_session_ended_is_not_synced() -> None:
    """A player volume change without a Spotify session neither syncs nor fails."""
    provider, _, set_volume = _volume_sync_provider(25)

    # raising here would abort the player's own volume set (music-assistant/support#7490)
    await provider.on_volume_change(_PLAYER_ID, 18)

    set_volume.assert_not_awaited()


def _tethered_provider() -> tuple[SpotifyConnectProvider, _PlayerDaemon, AsyncMock]:
    """Build a provider tethered to queue 'player1' with an active (paused) Spotify session."""
    provider = object.__new__(SpotifyConnectProvider)
    provider.mass = MagicMock()
    provider.logger = MagicMock()
    provider.config = ProviderConfig(
        values={},
        type=ProviderType.PLUGIN,
        domain="spotify_connect",
        instance_id="spotify_connect--test",
        name="Spotify Connect",
    )
    daemon = _make_daemon()
    backend = MagicMock()
    deactivate = AsyncMock()
    backend.deactivate = deactivate
    daemon.backend = backend
    daemon.active_player_id = "player1"
    daemon.spotify_session_active = True
    provider._daemons = {_PLAYER_ID: daemon}
    return provider, daemon, deactivate


def test_get_player_audio_sources_scopes_to_the_daemon_player() -> None:
    """Each daemon's source is bound to its own connected player only."""
    provider = object.__new__(SpotifyConnectProvider)
    provider.mass = MagicMock()
    provider.mass.players.resolve_player_id.side_effect = lambda player_id: player_id
    daemon = _make_daemon()
    daemon.audio_source = MagicMock()
    provider._daemons = {_PLAYER_ID: daemon}

    assert provider.get_player_audio_sources(_PLAYER_ID) == [daemon.audio_source]
    assert provider.get_player_audio_sources("other_player") == []


async def test_releasing_a_player_releases_a_paused_spotify_session() -> None:
    """Letting the player go releases the session the paused stream's teardown left behind."""
    provider, _daemon, deactivate = _tethered_provider()

    await provider.on_source_released(_PLAYER_ID, "player1")

    deactivate.assert_awaited_once()


async def test_release_while_the_stream_is_winding_down_still_releases() -> None:
    """
    A release landing before the paused stream finished tearing down still releases.

    The teardown itself releases nothing for a paused source, so waiting for it to hand the
    claim back would leave the Spotify app tethered for good.
    """
    provider, daemon, deactivate = _tethered_provider()
    daemon.in_use_by_player = "player1"

    await provider.on_source_released(_PLAYER_ID, "player1")

    deactivate.assert_awaited_once()


async def test_clearing_another_queue_leaves_the_session_alone() -> None:
    """Only the queue the source is tethered to may release it."""
    provider, _daemon, deactivate = _tethered_provider()

    await provider.on_source_released(_PLAYER_ID, "player2")

    deactivate.assert_not_awaited()


async def test_queue_clear_without_an_active_session_does_nothing() -> None:
    """There is nothing to release when MA is not the active Spotify device."""
    provider, daemon, deactivate = _tethered_provider()
    daemon.spotify_session_active = False

    await provider.on_source_released(_PLAYER_ID, "player1")

    deactivate.assert_not_awaited()


async def _session_inactive(provider: SpotifyConnectProvider, daemon: _PlayerDaemon) -> list[str]:
    """Run the backend's 'session inactive' answer and return the players it wanted stopped."""
    stopped: list[str] = []

    def _record_stop(daemon: _PlayerDaemon, player_id: str, *, paused: bool = False) -> None:
        del daemon
        # a session that ended leaves nothing to play on
        assert not paused
        stopped.append(player_id)

    provider._schedule_pause_stop = _record_stop  # type: ignore[method-assign]
    await provider._handle_backend_event(
        daemon, BackendEvent(type=BackendEventType.SESSION_INACTIVE)
    )
    return stopped


async def test_releasing_the_session_leaves_the_new_playback_alone() -> None:
    """
    Releasing must not stop the player that took the source's place.

    The backend answers a release with the same "session inactive" it sends when the user picks
    another device in the Spotify app - and that one does stop the player. By then this player is
    playing whatever replaced the source, so stopping it would cut the music the user just started.
    """
    provider, daemon, _ = _tethered_provider()

    await provider.on_source_released(_PLAYER_ID, "player1")

    assert await _session_inactive(provider, daemon) == []


async def test_a_spotify_side_deselect_still_stops_the_player() -> None:
    """Picking another device in the Spotify app does stop what MA was playing from it."""
    provider, daemon, _ = _tethered_provider()

    assert await _session_inactive(provider, daemon) == ["player1"]


async def test_queue_clear_survives_a_failing_release() -> None:
    """A backend that cannot be reached must not break clearing the queue."""
    provider, _daemon, deactivate = _tethered_provider()
    deactivate.side_effect = OSError("daemon gone")

    await provider.on_source_released(_PLAYER_ID, "player1")

    deactivate.assert_awaited_once()


def _starting_provider() -> tuple[SpotifyConnectProvider, _PlayerDaemon, AsyncMock, AsyncMock]:
    """
    Build a provider whose session, started from the Spotify app, plays on 'player1'.

    Returns the provider, its daemon, the backend's deactivate and the queues' play_media.
    """
    provider, daemon, deactivate = _tethered_provider()
    daemon.playing = True
    daemon.audio_source = MagicMock(uri=f"spotify_connect--test://audiosource/{_PLAYER_ID}")
    mass = cast("MagicMock", provider.mass)
    mass.players.resolve_player_id.side_effect = lambda player_id: player_id
    mass.player_queues.play_media = play_media = AsyncMock()
    return provider, daemon, deactivate, play_media


async def _start_playback(provider: SpotifyConnectProvider, daemon: _PlayerDaemon) -> None:
    """Run the start of the session's playback on its player, without the debounce."""
    with patch("music_assistant.providers.spotify_connect.provider.PLAY_MEDIA_DEBOUNCE_S", 0):
        await provider._deferred_play_media_fire(daemon)


async def test_a_start_on_an_unavailable_player_releases_the_session() -> None:
    """
    A speaker that is off releases the session, so the Spotify app stops showing it playing.

    The release asks nothing of the unavailable player itself.
    """
    provider, daemon, deactivate, play_media = _starting_provider()
    play_media.side_effect = PlayerUnavailableError("Player player1 is not available")

    await _start_playback(provider, daemon)

    deactivate.assert_awaited_once()
    assert await _session_inactive(provider, daemon) == []


async def test_a_rolled_back_start_is_released_only_once() -> None:
    """A start that fails after the player took the source is released by its rollback only."""
    provider, daemon, deactivate, play_media = _starting_provider()

    async def _fail_after_rollback(queue_id: str, _media: str) -> None:
        await provider.on_source_released(_PLAYER_ID, queue_id)
        raise PlayerUnavailableError("Player player1 is not available")

    play_media.side_effect = _fail_after_rollback

    await _start_playback(provider, daemon)

    deactivate.assert_awaited_once()


async def test_the_pause_a_release_starts_with_does_not_cut_it_short() -> None:
    """
    A failed start still gives up the device when the backend pauses before doing so.

    The 'paused' event answering that pause cancels the pending playback start, which is the
    very task that releases the session.
    """
    provider, daemon, _, play_media = _starting_provider()
    play_media.side_effect = PlayerUnavailableError("Player player1 is not available")
    mass = cast("MagicMock", provider.mass)
    mass.create_task.side_effect = asyncio.get_running_loop().create_task
    device_given_up = asyncio.Event()

    async def _pause_then_deactivate() -> None:
        await provider._handle_backend_event(daemon, BackendEvent(type=BackendEventType.PAUSED))
        # the pause acknowledgement
        await asyncio.sleep(0)
        device_given_up.set()

    cast("MagicMock", daemon.backend).deactivate = _pause_then_deactivate
    with patch("music_assistant.providers.spotify_connect.provider.PLAY_MEDIA_DEBOUNCE_S", 0):
        provider._schedule_play_media(daemon)
        start = daemon.pending_play_media_task
        assert start is not None
        with contextlib.suppress(asyncio.CancelledError):
            await start

    await asyncio.wait_for(device_given_up.wait(), timeout=1)


async def test_a_slow_stop_after_pause_is_reported() -> None:
    """A stop that takes its time is reported, and still runs to completion."""
    stopped = asyncio.Event()

    async def _slow_stop(*_args: str) -> None:
        await asyncio.sleep(0.05)
        stopped.set()

    provider, daemon, _ = _tethered_provider()
    mass = cast("Any", provider.mass)
    mass.loop = asyncio.get_running_loop()
    mass.players.pause_audio_source = AsyncMock(side_effect=_slow_stop)
    logger = cast("MagicMock", provider.logger)

    with patch("music_assistant.providers.spotify_connect.provider.SLOW_STOP_WARN_S", 0.01):
        await provider._stop_paused_player(daemon, "player1", paused=True)

    assert stopped.is_set()
    logger.warning.assert_called_once()


async def test_a_prompt_stop_after_pause_is_not_reported() -> None:
    """A stop that finishes promptly is not reported as slow."""
    provider, daemon, _ = _tethered_provider()
    mass = cast("Any", provider.mass)
    mass.loop = asyncio.get_running_loop()
    mass.players.cmd_stop = AsyncMock()
    logger = cast("MagicMock", provider.logger)

    await provider._stop_paused_player(daemon, "player1", paused=False)

    mass.players.cmd_stop.assert_awaited_once_with("player1")
    logger.warning.assert_not_called()


async def _play_state_event(
    provider: SpotifyConnectProvider,
    daemon: _PlayerDaemon,
    event_type: BackendEventType,
    now: float,
) -> None:
    """Deliver a play state event from the backend at a given wall clock time."""
    with patch("music_assistant.providers.spotify_connect.provider.time.time", return_value=now):
        await provider._handle_backend_event(daemon, BackendEvent(type=event_type))


async def test_a_resume_does_not_count_the_pause_as_play_time() -> None:
    """After a 5 minute pause, the position resumes where playback paused."""
    provider, daemon, _ = _tethered_provider()
    daemon.playing = True
    daemon.stream_metadata.elapsed_time = 30
    daemon.stream_metadata.elapsed_time_last_updated = 1000

    await _play_state_event(provider, daemon, BackendEventType.PAUSED, now=1060)
    await _play_state_event(provider, daemon, BackendEventType.PLAYING, now=1360)

    assert daemon.stream_metadata.elapsed_time == 90
    assert daemon.stream_metadata.elapsed_time_last_updated == 1360


def _at(now: float) -> Any:
    """Patch the provider's wall clock to a fixed time."""
    return patch("music_assistant.providers.spotify_connect.provider.time.time", return_value=now)


@pytest.mark.parametrize(
    "event",
    [
        BackendEvent(type=BackendEventType.POSITION, position=32.9),
        BackendEvent(type=BackendEventType.METADATA, metadata=BackendTrackMetadata(position=32.9)),
    ],
    ids=["position", "metadata"],
)
async def test_a_reported_position_keeps_its_fraction_of_a_second(event: BackendEvent) -> None:
    """32.9 s reported is 32.9 s shown, extrapolated from the exact moment it arrived."""
    provider, daemon, _ = _tethered_provider()
    daemon.playing = True

    with _at(1000.25):
        await provider._handle_backend_event(daemon, event)

    assert daemon.stream_metadata.elapsed_time == 32.9
    with _at(1001.25):
        assert daemon.stream_metadata.corrected_elapsed_time == pytest.approx(33.9)


async def test_a_pause_and_resume_keep_the_fraction_of_a_second() -> None:
    """Pausing 5.4 s after 10.6 s holds 16.0 s, and resuming continues from there."""
    provider, daemon, _ = _tethered_provider()
    daemon.playing = True
    with _at(100.0):
        await provider._handle_backend_event(
            daemon, BackendEvent(type=BackendEventType.POSITION, position=10.6)
        )

    await _play_state_event(provider, daemon, BackendEventType.PAUSED, now=105.4)
    assert daemon.stream_metadata.elapsed_time == pytest.approx(16.0)
    await _play_state_event(provider, daemon, BackendEventType.PLAYING, now=200.5)

    with _at(201.5):
        assert daemon.stream_metadata.corrected_elapsed_time == pytest.approx(17.0)


async def test_a_repeated_pause_event_keeps_the_paused_position() -> None:
    """The backend reports a pause through several events, which must not add up."""
    provider, daemon, _ = _tethered_provider()
    daemon.playing = True
    daemon.stream_metadata.elapsed_time = 30
    daemon.stream_metadata.elapsed_time_last_updated = 1000

    await _play_state_event(provider, daemon, BackendEventType.PAUSED, now=1060)
    await _play_state_event(provider, daemon, BackendEventType.PAUSED, now=1120)

    assert daemon.stream_metadata.elapsed_time == 90


def _provider_with_stored_config(
    setup_data: dict[str, Any], tmp_path: Path
) -> SpotifyConnectProvider:
    """Build a provider whose stored setup_data resolves through the real accessors."""
    provider = object.__new__(SpotifyConnectProvider)
    provider.mass = MagicMock()
    provider.mass.storage_path = str(tmp_path / "storage")
    provider.mass.cache_path = str(tmp_path / "cache")
    provider.mass.config.get.return_value = setup_data
    provider.mass.config.decrypt_string.side_effect = lambda value: value
    provider.logger = MagicMock()
    provider.config = ProviderConfig(
        values={},
        type=ProviderType.PLUGIN,
        domain="spotify_connect",
        instance_id="spotify_connect",
        name="Spotify Connect",
    )
    return provider


def test_config_without_backend_choice_loads_go_librespot(tmp_path: Path) -> None:
    """A config from before the backend choice existed loads go-librespot unchanged."""
    provider = _provider_with_stored_config({}, tmp_path)

    backend = provider._create_backend(_make_daemon(), "Player 1")

    assert isinstance(backend, GoLibrespotBackend)


def test_soloist_setup_data_loads_soloist_backend(tmp_path: Path) -> None:
    """A flow-configured soloist instance loads the soloist backend with its stored values."""
    provider = _provider_with_stored_config(
        {
            CONF_BACKEND: BACKEND_SOLOIST,
            CONF_API_KEY: "soloist-api-key-0123456789abcdef",
            CONF_SOLOIST_CONSENT: True,
        },
        tmp_path,
    )
    # the volume mode lives in the provider options, not in the setup data
    provider.config.values[CONF_VOLUME_MODE] = ConfigEntry(
        key=CONF_VOLUME_MODE,
        type=ConfigEntryType.STRING,
        value=VOLUME_MODE_SYNC_SPOTIFY,
    )

    provider.config.values[CONF_CROSSFADE_DURATION] = ConfigEntry(
        key=CONF_CROSSFADE_DURATION,
        type=ConfigEntryType.INTEGER,
        value=8,
    )
    provider.config.values[CONF_LOUDNESS_NORMALIZATION] = ConfigEntry(
        key=CONF_LOUDNESS_NORMALIZATION,
        type=ConfigEntryType.BOOLEAN,
        value=False,
    )
    provider.config.values[CONF_AUDIO_QUALITY] = ConfigEntry(
        key=CONF_AUDIO_QUALITY,
        type=ConfigEntryType.STRING,
        value=AUDIO_QUALITY_HIGH,
    )

    backend = provider._create_backend(_make_daemon(), "Player 1")

    assert isinstance(backend, SoloistBackend)
    assert backend._api_key == "soloist-api-key-0123456789abcdef"
    assert backend._consent is True
    assert backend._volume_mode == VOLUME_MODE_SYNC_SPOTIFY
    assert backend._crossfade_ms == 8000
    assert backend._loudness_normalization is False
    assert backend._audio_quality == AUDIO_QUALITY_HIGH


def test_audio_behavior_defaults_reach_the_backend(tmp_path: Path) -> None:
    """Without stored values, crossfade is off and normalization enabled."""
    provider = _provider_with_stored_config({}, tmp_path)

    backend = provider._create_backend(_make_daemon(), "Player 1")

    assert isinstance(backend, GoLibrespotBackend)
    assert backend._crossfade_ms == 0
    assert backend._loudness_normalization is True
    assert backend._audio_quality == AUDIO_QUALITY_LOSSLESS


def test_audio_behavior_values_reach_the_backend(tmp_path: Path) -> None:
    """The configured crossfade seconds (as ms) and normalization reach the backend."""
    provider = _provider_with_stored_config({}, tmp_path)
    provider.config.values[CONF_CROSSFADE_DURATION] = ConfigEntry(
        key=CONF_CROSSFADE_DURATION,
        type=ConfigEntryType.INTEGER,
        value=8,
    )
    provider.config.values[CONF_LOUDNESS_NORMALIZATION] = ConfigEntry(
        key=CONF_LOUDNESS_NORMALIZATION,
        type=ConfigEntryType.BOOLEAN,
        value=False,
    )
    provider.config.values[CONF_AUDIO_QUALITY] = ConfigEntry(
        key=CONF_AUDIO_QUALITY,
        type=ConfigEntryType.STRING,
        value=AUDIO_QUALITY_HIGH,
    )

    backend = provider._create_backend(_make_daemon(), "Player 1")

    assert isinstance(backend, GoLibrespotBackend)
    assert backend._crossfade_ms == 8000
    assert backend._loudness_normalization is False
    assert backend._audio_quality == AUDIO_QUALITY_HIGH


def test_source_processing_defaults_are_reported(tmp_path: Path) -> None:
    """Spotify reports its default source processing as normalization only."""
    provider = _provider_with_stored_config({}, tmp_path)

    assert provider.delivers_crossfaded_audio(MagicMock()) is False
    assert provider.delivers_normalized_audio(MagicMock()) is True


def test_source_processing_config_is_reported(tmp_path: Path) -> None:
    """Spotify reports the source processing configured for its backend."""
    provider = _provider_with_stored_config({}, tmp_path)
    provider.config.values[CONF_CROSSFADE_DURATION] = ConfigEntry(
        key=CONF_CROSSFADE_DURATION,
        type=ConfigEntryType.INTEGER,
        value=8,
    )
    provider.config.values[CONF_LOUDNESS_NORMALIZATION] = ConfigEntry(
        key=CONF_LOUDNESS_NORMALIZATION,
        type=ConfigEntryType.BOOLEAN,
        value=False,
    )

    assert provider.delivers_crossfaded_audio(MagicMock()) is True
    assert provider.delivers_normalized_audio(MagicMock()) is False


def test_write_config_carries_the_audio_behavior_keys(tmp_path: Path) -> None:
    """The generated config.yml carries crossfade_duration (ms) and normalisation_disabled."""
    backend = object.__new__(GoLibrespotBackend)
    backend.mass = MagicMock()
    backend.logger = MagicMock()
    backend._publish_name = "Test Speaker"
    backend._identity_key = "spotify_connect_player1"
    backend._api_port = 38800
    backend.cache_dir = str(tmp_path)
    backend._crossfade_ms = 8000
    backend._loudness_normalization = False
    backend._audio_quality = AUDIO_QUALITY_HIGH

    backend._write_config(None)

    config = json.loads((tmp_path / "config.yml").read_text(encoding="utf-8"))
    assert config["crossfade_duration"] == 8000
    assert config["normalisation_disabled"] is True
    assert config["bitrate"] == 160


def test_write_config_caps_lossless_at_the_engine_maximum(tmp_path: Path) -> None:
    """go-librespot cannot do lossless, so that tier lands on its 320 kbps ceiling."""
    backend = object.__new__(GoLibrespotBackend)
    backend.mass = MagicMock()
    backend.logger = MagicMock()
    backend._publish_name = "Test Speaker"
    backend._identity_key = "spotify_connect_player1"
    backend._api_port = 38800
    backend.cache_dir = str(tmp_path)
    backend._crossfade_ms = 0
    backend._loudness_normalization = True
    backend._audio_quality = AUDIO_QUALITY_LOSSLESS

    backend._write_config(None)

    config = json.loads((tmp_path / "config.yml").read_text(encoding="utf-8"))
    assert config["bitrate"] == 320


async def test_soloist_data_dir_matches_the_migration_target(tmp_path: Path) -> None:
    """The per-player soloist data dir is exactly where the migration moves old data to."""
    provider = _provider_with_stored_config(
        {
            CONF_BACKEND: BACKEND_SOLOIST,
            CONF_API_KEY: "soloist-api-key-0123456789abcdef",
            CONF_SOLOIST_CONSENT: True,
        },
        tmp_path,
    )
    provider.manifest = MagicMock()
    provider.manifest.domain = "spotify_connect"
    provider._daemons = {}
    player = MagicMock()
    player.player_id = "player one!"
    player.name = "Player One"

    with patch.object(SoloistBackend, "start", new=AsyncMock()):
        await provider._start_daemon("player one!", player, "Player One | Music Assistant")

    daemon = provider._daemons["player one!"]
    backend = cast("SoloistBackend", daemon.backend)
    assert backend._data_dir == (
        tmp_path / "storage" / "spotify_connect" / "spotify_connect_player_one_" / "soloist-data"
    )


async def test_a_started_daemon_has_no_title_until_a_track_plays(tmp_path: Path) -> None:
    """The source carries the provider's name and its player, and no title of its own."""
    provider = _provider_with_stored_config(
        {
            CONF_BACKEND: BACKEND_SOLOIST,
            CONF_API_KEY: "soloist-api-key-0123456789abcdef",
            CONF_SOLOIST_CONSENT: True,
        },
        tmp_path,
    )
    provider.manifest = MagicMock()
    provider.manifest.domain = "spotify_connect"
    provider._daemons = {}
    player = MagicMock()
    player.player_id = "kitchen"
    player.name = "Kitchen"

    with patch.object(SoloistBackend, "start", new=AsyncMock()):
        await provider._start_daemon("kitchen", player, "Kitchen | Music Assistant")

    daemon = provider._daemons["kitchen"]
    assert (daemon.audio_source.name, daemon.audio_source.owner_player_id) == (
        provider.name,
        "kitchen",
    )
    # the server shows the source by its name while the title is empty
    assert daemon.stream_metadata.title == ""


# --- Daemon reconciliation -----------------------------------------------------


@dataclass
class _ReconcileMocks:
    """The mocked collaborators of a reconcile-test provider."""

    mass: MagicMock
    start_daemon: AsyncMock
    stop_daemon: AsyncMock


def _reconcile_provider(
    assigned: tuple[str, ...],
    registered: dict[str, str],
    unavailable: set[str] | None = None,
    legacy_ids: dict[str, str] | None = None,
) -> tuple[SpotifyConnectProvider, _ReconcileMocks]:
    """
    Build a bare provider with the real reconcile logic and mocked daemon control.

    :param assigned: The connected player ids the provider was loaded with.
    :param registered: Currently registered player ids mapped to their display name.
    :param unavailable: Registered player ids that are currently unavailable.
    :param legacy_ids: The ids of merged players, mapped to the player they went into;
        the caller may change it afterwards.
    """
    prov = SpotifyConnectProvider.__new__(SpotifyConnectProvider)
    prov.logger = MagicMock()
    prov.config = MagicMock()
    prov.mass = mass = MagicMock()
    prov._daemons = {}
    prov._failed_player_ids = set()
    prov._reconcile_lock = asyncio.Lock()
    prov._unload_called = False
    prov._unsubscribe = None
    prov._assigned_player_ids = assigned
    prov.get_config_value = MagicMock(return_value="player_mass")  # type: ignore[method-assign]

    legacy = legacy_ids if legacy_ids is not None else {}

    def get_player(player_id: str) -> MagicMock | None:
        player_id = legacy.get(player_id, player_id)
        if player_id not in registered:
            return None
        player = MagicMock()
        player.player_id = player_id
        player.name = registered[player_id]
        player.available = player_id not in (unavailable or set())
        return player

    mass.players.get_player.side_effect = get_player
    mass.players.resolve_player_id.side_effect = lambda player_id: legacy.get(player_id, player_id)
    prov._availability = PlayerAvailabilityTracker(mass)

    async def start_daemon(player_id: str, _player: MagicMock, publish_name: str) -> None:
        # stop_called / active_player_id are spelled out: a bare MagicMock attribute is
        # truthy, which would trip the stopped-daemon guard and the deselect path
        prov._daemons[player_id] = MagicMock(
            player_id=player_id,
            publish_name=publish_name,
            stop_called=False,
            active_player_id=None,
        )

    start_mock = AsyncMock(side_effect=start_daemon)
    stop_mock = AsyncMock()
    prov._start_daemon = start_mock  # type: ignore[method-assign]
    prov._stop_daemon = stop_mock  # type: ignore[method-assign]
    return prov, _ReconcileMocks(mass=mass, start_daemon=start_mock, stop_daemon=stop_mock)


async def test_reconcile_starts_daemon_when_assigned_player_registers() -> None:
    """A daemon starts only once its connected player has actually registered."""
    registered: dict[str, str] = {}
    prov, mocks = _reconcile_provider(("p1",), registered)

    # cold boot: the player has not registered yet, so nothing starts
    await prov._reconcile()
    mocks.start_daemon.assert_not_awaited()

    registered["p1"] = "Kitchen"
    await prov._reconcile()
    mocks.start_daemon.assert_awaited_once()
    assert mocks.start_daemon.call_args.args[2] == "Kitchen | Music Assistant"
    assert "p1" in prov._daemons


async def test_reconcile_starts_the_daemon_of_a_player_whose_id_is_not_its_protocols() -> None:
    """A connected player with an id of its own gets its daemon, keyed by the player id."""
    prov, mocks = _reconcile_provider((), {})
    prov.mass = mocks.mass = mock_player_mass()
    prov._availability = PlayerAvailabilityTracker(prov.mass)
    player, _protocol = attach_mock(MockProvider("airplay", mass=prov.mass), "ap_1", "Kitchen")
    player.update_state()
    prov._assigned_player_ids = (player.player_id,)

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_ADDED, object_id="pl_ap_1"))

    mocks.start_daemon.assert_awaited_once()
    assert mocks.start_daemon.call_args.args[1] is player
    assert list(prov._daemons) == ["pl_ap_1"]


async def test_reconcile_restarts_daemon_on_advertised_name_drift() -> None:
    """A renamed player gets its daemon restarted with the new advertised name."""
    registered = {"p1": "Kitchen"}
    prov, mocks = _reconcile_provider(("p1",), registered)
    await prov._reconcile()
    old_daemon = prov._daemons["p1"]

    # a second pass without changes is a no-op
    await prov._reconcile()
    mocks.stop_daemon.assert_not_awaited()
    assert mocks.start_daemon.await_count == 1

    # a live session on the old daemon is released before the daemon is replaced
    old_daemon.active_player_id = "consumer"
    registered["p1"] = "Cellar"
    await prov._reconcile()
    mocks.stop_daemon.assert_awaited_once_with(old_daemon)
    assert prov._daemons["p1"].publish_name == "Cellar | Music Assistant"
    mocks.mass.players.deselect_source.assert_called_once()
    assert mocks.mass.players.deselect_source.call_args.args[0] == "consumer"


async def test_reconcile_keeps_daemon_for_temporarily_unavailable_player() -> None:
    """A temporarily unregistered player keeps its running daemon (stable identity)."""
    registered = {"p1": "Kitchen"}
    prov, mocks = _reconcile_provider(("p1",), registered)
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    registered.clear()
    await prov._reconcile()
    mocks.stop_daemon.assert_not_awaited()
    assert prov._daemons["p1"] is daemon


async def test_reconcile_keeps_daemon_for_a_registered_player_turning_unavailable() -> None:
    """A registered player that turns unavailable keeps its running daemon (stable identity)."""
    unavailable: set[str] = set()
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"}, unavailable)
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    unavailable.add("p1")
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    mocks.stop_daemon.assert_not_awaited()
    assert prov._daemons["p1"] is daemon


async def test_player_removed_event_stops_daemon() -> None:
    """A permanently removed player gets its daemon stopped and dropped."""
    registered = {"p1": "Kitchen"}
    prov, mocks = _reconcile_provider(("p1",), registered)
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p1"))
    mocks.stop_daemon.assert_awaited_once_with(daemon)
    assert not prov._daemons


async def test_daemon_of_a_merged_player_runs_once_under_its_stored_id() -> None:
    """A connected player merged before the load gets one daemon, on the player it went into."""
    prov, mocks = _reconcile_provider(
        ("p_old",), {"p_new": "Kitchen"}, legacy_ids={"p_old": "p_new"}
    )

    await prov._reconcile()
    await prov._reconcile()

    mocks.start_daemon.assert_awaited_once()
    assert mocks.start_daemon.call_args.args[1].player_id == "p_new"
    assert list(prov._daemons) == ["p_old"]


async def test_removal_of_the_player_a_connected_one_went_into_stops_its_daemon() -> None:
    """The player a connected one was merged into is removed for good: its daemon stops."""
    prov, mocks = _reconcile_provider(
        ("p_old",), {"p_new": "Kitchen"}, legacy_ids={"p_old": "p_new"}
    )
    await prov._reconcile()
    daemon = prov._daemons["p_old"]

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p_new"))

    mocks.stop_daemon.assert_awaited_once_with(daemon)
    assert not prov._daemons


SOLOIST_SETUP = {
    CONF_BACKEND: BACKEND_SOLOIST,
    CONF_API_KEY: "soloist-api-key-0123456789abcdef",
    CONF_SOLOIST_CONSENT: True,
}


def _daemon_provider(
    setup_data: dict[str, Any],
    tmp_path: Path,
    assigned: tuple[str, ...],
    registered: dict[str, str],
    legacy_ids: dict[str, str],
) -> tuple[SpotifyConnectProvider, _ReconcileMocks]:
    """
    Build a provider with the real reconcile logic and the real daemon start.

    Only the start of the backend itself is left to the test (see _backends_started).

    :param setup_data: The stored setup data, which selects the backend.
    :param tmp_path: Root of the storage and cache paths.
    :param assigned: The connected player ids the provider was loaded with.
    :param registered: Currently registered player ids mapped to their display name.
    :param legacy_ids: The ids of merged players, mapped to the player they went into.
    """
    prov, mocks = _reconcile_provider(assigned, registered, legacy_ids=legacy_ids)
    stored = _provider_with_stored_config(setup_data, tmp_path)
    prov.config = stored.config
    mocks.mass.storage_path = stored.mass.storage_path
    mocks.mass.cache_path = stored.mass.cache_path
    mocks.mass.config.get.return_value = setup_data
    mocks.mass.config.decrypt_string.side_effect = lambda value: value
    prov.manifest = MagicMock(domain="spotify_connect")
    del prov._start_daemon
    return prov, mocks


@contextlib.contextmanager
def _backends_started() -> Iterator[None]:
    """Let both backends start without launching a daemon process."""
    with (
        patch.object(GoLibrespotBackend, "start", new=AsyncMock()),
        patch.object(SoloistBackend, "start", new=AsyncMock()),
    ):
        yield


def _spotify_device(daemon: _PlayerDaemon) -> tuple[str, ...]:
    """Return what names the device of a daemon towards Spotify and on disk."""
    if isinstance(backend := daemon.backend, SoloistBackend):
        return (str(backend._data_dir), str(backend._cache_dir))
    backend = cast("GoLibrespotBackend", backend)
    return (generate_device_id(backend._identity_key), backend.cache_dir)


@pytest.mark.parametrize("setup_data", [{}, SOLOIST_SETUP], ids=["go_librespot", "soloist"])
async def test_merge_of_a_connected_player_keeps_its_spotify_device(
    setup_data: dict[str, Any], tmp_path: Path
) -> None:
    """
    The connected player is merged into another: its daemon goes on with the device it had.

    The device id, the stored credentials and the storage stay, also after a restart.
    """
    registered = {"p_old": "Kitchen"}
    legacy_ids: dict[str, str] = {}
    prov, mocks = _daemon_provider(setup_data, tmp_path, ("p_old",), registered, legacy_ids)
    with _backends_started():
        prov._subscribe_player_events()
        await prov._reconcile()
        device = _spotify_device(prov._daemons["p_old"])

        registered["p_new"] = registered.pop("p_old")
        legacy_ids["p_old"] = "p_new"
        await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p_old"))
        await prov._reconcile()

    assert [_spotify_device(daemon) for daemon in prov._daemons.values()] == [device]
    mocks.stop_daemon.assert_not_awaited()
    assert prov.get_player_audio_sources("p_new") == [
        daemon.audio_source for daemon in prov._daemons.values()
    ]
    # the events of the player it went into are followed from now on
    assert mocks.mass.subscribe.call_args.kwargs["id_filter"] == ("p_new",)

    restarted, _ = _daemon_provider(setup_data, tmp_path, ("p_old",), registered, legacy_ids)
    with _backends_started():
        await restarted._reconcile()
    assert [_spotify_device(daemon) for daemon in restarted._daemons.values()] == [device]


async def test_merge_of_two_connected_players_keeps_the_device_of_the_one_that_stays(
    tmp_path: Path,
) -> None:
    """Two connected players turn out to be one: one daemon stays, that of the kept player."""
    registered = {"p_old": "Kitchen", "p_new": "Kitchen"}
    legacy_ids: dict[str, str] = {}
    prov, mocks = _daemon_provider({}, tmp_path, ("p_old", "p_new"), registered, legacy_ids)
    with _backends_started():
        await prov._reconcile()
        absorbed = prov._daemons["p_old"]
        device = _spotify_device(prov._daemons["p_new"])

        registered.pop("p_old")
        legacy_ids["p_old"] = "p_new"
        await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p_old"))

    assert [_spotify_device(daemon) for daemon in prov._daemons.values()] == [device]
    mocks.stop_daemon.assert_awaited_once_with(absorbed)

    restarted, _ = _daemon_provider({}, tmp_path, ("p_old", "p_new"), registered, legacy_ids)
    with _backends_started():
        await restarted._reconcile()
    assert [_spotify_device(daemon) for daemon in restarted._daemons.values()] == [device]


async def test_player_added_event_triggers_reconcile() -> None:
    """A player registering (cold boot path) starts its daemon via the event handler."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_ADDED, object_id="p1"))
    mocks.start_daemon.assert_awaited_once()


async def test_loaded_in_mass_with_empty_connected_players_is_idle() -> None:
    """An empty connected-players selection loads the provider fully idle."""
    prov, mocks = _reconcile_provider((), {})

    await prov.loaded_in_mass()
    mocks.mass.subscribe.assert_not_called()
    mocks.start_daemon.assert_not_awaited()
    assert not prov._daemons


async def test_loaded_in_mass_subscribes_to_assigned_players_only() -> None:
    """Player events are only watched for the connected players."""
    prov, mocks = _reconcile_provider(("p1", "p2"), {})

    await prov.loaded_in_mass()
    mocks.mass.subscribe.assert_called_once()
    assert mocks.mass.subscribe.call_args.kwargs["id_filter"] == ("p1", "p2")


async def test_unload_stops_all_daemons() -> None:
    """Unload stops every running daemon and stops watching player events."""
    registered = {"p1": "Kitchen", "p2": "Garage"}
    prov, mocks = _reconcile_provider(("p1", "p2"), registered)
    await prov._reconcile()
    unsubscribe = MagicMock()
    prov._unsubscribe = unsubscribe

    await prov.unload()
    unsubscribe.assert_called_once()
    assert mocks.stop_daemon.await_count == 2
    assert not prov._daemons


async def test_fatal_backend_error_gives_up_only_the_failed_daemon() -> None:
    """A permanently failed backend drops its own daemon and leaves the others running."""
    prov, mocks = _reconcile_provider(("p1", "p2"), {"p1": "Kitchen", "p2": "Garage"})
    unload_with_error = MagicMock()
    prov.unload_with_error = unload_with_error  # type: ignore[method-assign]
    await prov._reconcile()
    daemon = prov._daemons["p1"]
    daemon.active_player_id = "consumer"

    await prov._handle_backend_event(
        daemon, BackendEvent(type=BackendEventType.FATAL_ERROR, error="boom")
    )
    # the give-up is a deferred task so it does not stop the runner task it is called from
    assert mocks.mass.create_task.call_args.kwargs == {"eager_start": False}
    give_up = mocks.mass.create_task.call_args.args[0]
    await give_up

    assert "p1" not in prov._daemons
    assert "p2" in prov._daemons
    mocks.stop_daemon.assert_awaited_once_with(daemon)
    assert prov._failed_player_ids == {"p1"}
    mocks.mass.players.trigger_player_update.assert_called_with("p1")
    mocks.mass.players.deselect_source.assert_called_once()
    cast("MagicMock", prov.logger).warning.assert_called_once()
    unload_with_error.assert_not_called()


async def test_provider_wide_fatal_error_unloads_the_provider() -> None:
    """An engine-level failure keeps taking the whole provider down."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    unload_with_error = MagicMock()
    prov.unload_with_error = unload_with_error  # type: ignore[method-assign]
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    await prov._handle_backend_event(
        daemon,
        BackendEvent(
            type=BackendEventType.FATAL_ERROR, error="api key revoked", provider_wide=True
        ),
    )

    unload_with_error.assert_called_once_with("api key revoked")
    mocks.mass.create_task.assert_not_called()
    assert "p1" in prov._daemons


async def test_reconcile_skips_a_given_up_daemon() -> None:
    """A daemon that gave up permanently is not relaunched by an ordinary reconcile."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    prov._failed_player_ids = {"p1"}

    await prov._reconcile()

    mocks.start_daemon.assert_not_awaited()
    assert "p1" not in prov._daemons


async def test_player_added_gives_a_failed_daemon_a_fresh_start() -> None:
    """A player re-registering lifts the block and starts its daemon again."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    prov._failed_player_ids = {"p1"}

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_ADDED, object_id="p1"))

    assert "p1" not in prov._failed_player_ids
    mocks.start_daemon.assert_awaited_once()
    assert "p1" in prov._daemons


async def test_reconcile_waits_for_an_unavailable_player() -> None:
    """A registered but unavailable player gets its daemon once it turns available."""
    unavailable = {"p1"}
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"}, unavailable)

    await prov._reconcile()
    mocks.start_daemon.assert_not_awaited()

    unavailable.clear()
    await prov._reconcile()
    mocks.start_daemon.assert_awaited_once()
    assert "p1" in prov._daemons


async def test_player_turning_available_gives_a_failed_daemon_a_fresh_start() -> None:
    """A registered player that comes back lifts the block and starts its daemon again."""
    unavailable = {"p1"}
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"}, unavailable)
    prov._failed_player_ids = {"p1"}

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    assert prov._failed_player_ids == {"p1"}

    unavailable.clear()
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))

    assert "p1" not in prov._failed_player_ids
    mocks.start_daemon.assert_awaited_once()
    assert "p1" in prov._daemons


async def test_merged_player_turning_available_gives_its_failed_daemon_a_fresh_start() -> None:
    """The player a connected one was merged into coming back lifts the block of its daemon."""
    unavailable = {"p_new"}
    prov, mocks = _reconcile_provider(
        ("p_old",), {"p_new": "Kitchen"}, unavailable, legacy_ids={"p_old": "p_new"}
    )
    prov._failed_player_ids = {"p_old"}
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p_new"))

    unavailable.clear()
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p_new"))

    assert not prov._failed_player_ids
    mocks.start_daemon.assert_awaited_once()
    assert list(prov._daemons) == ["p_old"]


async def test_update_of_an_available_player_keeps_a_failed_daemon_blocked() -> None:
    """A player that stayed available does not lift the block of its failed daemon."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    mocks.mass.players.iter_players.return_value = [mocks.mass.players.get_player("p1")]
    prov._availability = PlayerAvailabilityTracker(mocks.mass)
    prov._failed_player_ids = {"p1"}

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))

    assert prov._failed_player_ids == {"p1"}
    mocks.start_daemon.assert_not_awaited()


async def test_give_up_on_a_replaced_daemon_is_a_noop() -> None:
    """A give-up landing after the daemon was replaced leaves the replacement running."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    await prov._reconcile()
    old_daemon = prov._daemons["p1"]
    replacement = MagicMock(player_id="p1", publish_name="Kitchen | Music Assistant")
    prov._daemons["p1"] = replacement

    await prov._give_up_daemon(old_daemon, "boom")

    mocks.stop_daemon.assert_not_awaited()
    assert not prov._failed_player_ids
    assert prov._daemons["p1"] is replacement


async def test_diagnostics_describe_each_soloist_daemon_by_player_id(tmp_path: Path) -> None:
    """Every daemon is listed under its player id, without the names or secrets it runs with."""
    api_key = "soloist-api-key-0123456789abcdef"
    provider = _provider_with_stored_config(
        {CONF_BACKEND: BACKEND_SOLOIST, CONF_API_KEY: api_key, CONF_SOLOIST_CONSENT: True},
        tmp_path,
    )
    daemon = _make_daemon("Living Room Speaker")
    daemon.backend = provider._create_backend(daemon, "Living Room")
    provider._daemons = {_PLAYER_ID: daemon}
    provider._failed_player_ids = {"player2"}
    manager = MagicMock()
    manager.diagnostics.return_value = {"installed": True, "version": "1.3.7.345"}

    with patch(
        "music_assistant.providers.spotify_connect.provider.SoloistBinaryManager",
        return_value=manager,
    ):
        diagnostics = await provider.get_diagnostics()

    assert diagnostics is not None
    assert diagnostics["soloist"] == {"installed": True, "version": "1.3.7.345"}
    daemons = cast("dict[str, Any]", diagnostics["daemons"])
    assert list(daemons) == [_PLAYER_ID]
    assert daemons[_PLAYER_ID]["running"] is False
    assert diagnostics["given_up_players"] == ["player2"]
    assert "Living Room" not in repr(diagnostics)
    assert api_key not in repr(diagnostics)


async def test_a_go_librespot_instance_has_no_diagnostics(tmp_path: Path) -> None:
    """Only the Soloist daemons are described."""
    provider = _provider_with_stored_config({}, tmp_path)

    assert await provider.get_diagnostics() is None
