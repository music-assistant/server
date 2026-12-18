"""Tests for the Snapcast Unix-socket server payload serialization."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import ImageType, RepeatMode
from music_assistant_models.media_items import MediaItemImage
from music_assistant_models.media_items.metadata import IMAGE_PROXY_ID_RESOLVER

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    set_current_user,
    user_auth_context,
)
from music_assistant.helpers.api import APICommandHandler
from music_assistant.providers.snapcast.socket_server import SnapcastSocketServer
from tests.common import bind_queue_id, use_queue_id_binding

if TYPE_CHECKING:
    from tests.scenarios.harness import Scenario


def _fake_compute_image_id(provider: str, path: str) -> str:
    """Return a deterministic marker id so assertions can pin the (provider, path)."""
    return f"id::{provider}::{path}"


def _make_server(socket_path: Path) -> SnapcastSocketServer:
    """Build a socket server whose mass resolves image ids via the fake above."""
    mass = MagicMock()
    mass.metadata.compute_image_id = _fake_compute_image_id
    return SnapcastSocketServer(
        mass=mass,
        queue_id="queue-1",
        socket_path=str(socket_path),
        streamserver_ip="127.0.0.1",
        streamserver_port=8097,
    )


def test_serialize_injects_proxy_id_on_images(tmp_path: Path) -> None:
    """A serialized MediaItemImage carries the proxy_id the control script builds its URL from."""
    server = _make_server(tmp_path / "control.sock")
    image = MediaItemImage(type=ImageType.THUMB, path="/covers/a.jpg", provider="filesystem")

    result = server._serialize(image)

    assert result["proxy_id"] == "id::filesystem::/covers/a.jpg"


def test_serialize_passes_through_non_models(tmp_path: Path) -> None:
    """Plain data without a to_dict is returned unchanged."""
    server = _make_server(tmp_path / "control.sock")
    assert server._serialize("ok") == "ok"
    assert server._serialize({"a": 1}) == {"a": 1}


def test_serialize_resets_resolver(tmp_path: Path) -> None:
    """The imageproxy resolver must not leak onto the context after serialization."""
    server = _make_server(tmp_path / "control.sock")
    server._serialize(MediaItemImage(type=ImageType.THUMB, path="/x.jpg", provider="filesystem"))
    assert IMAGE_PROXY_ID_RESOLVER.get() is None


async def test_command_reaches_a_queue_by_a_legacy_id_of_its_player(tmp_path: Path) -> None:
    """A control script command that names its queue by a legacy id runs for that queue."""
    server = _make_server(tmp_path / "control.sock")
    played: list[str] = []

    async def play(queue_id: str) -> None:
        played.append(queue_id)

    mass = cast("MagicMock", server.mass)
    mass.command_handlers = {
        "player_queues/play": APICommandHandler.parse("player_queues/play", play)
    }
    mass.players.resolve_player_id = lambda player_id: (
        "player-1" if player_id == "old-player" else player_id
    )
    mass.player_queues.queue_id_for = lambda player_id: (
        "queue-1" if player_id == "player-1" else player_id
    )

    await server._execute_command("player_queues/play", {"queue_id": "old-player"})

    assert played == ["queue-1"]


async def test_player_command_with_the_queue_id_runs_for_the_player_of_that_queue(
    tmp_path: Path,
) -> None:
    """A player command, which the control script sends with its queue id, runs for its player."""
    server = _make_server(tmp_path / "control.sock")
    skipped: list[str] = []

    async def next_track(player_id: str) -> None:
        skipped.append(player_id)

    mass = cast("MagicMock", server.mass)
    mass.command_handlers = {
        "players/cmd/next": APICommandHandler.parse("players/cmd/next", next_track)
    }
    mass.players.resolve_player_id = lambda player_id: player_id
    use_queue_id_binding(mass.player_queues)
    queue_id = bind_queue_id(mass.player_queues, "player-1")

    await server._execute_command("players/cmd/next", {"player_id": queue_id})

    assert skipped == ["player-1"]


async def test_repeat_from_snapcast_keeps_the_queue_readable(
    scenario: Scenario, tmp_path: Path
) -> None:
    """A repeat mode set from a Snapcast client is stored as a repeat mode the queue can report."""
    snapcast = await scenario.add_provider("snapcast")
    amp = snapcast.protocol("snapcast-amp", "Amp")
    await scenario.register(amp)
    await scenario.idle()
    queue_id = scenario.mass.player_queues.queue_id_for(scenario.single_player(amp).player_id)
    server = SnapcastSocketServer(
        mass=scenario.mass,
        queue_id=queue_id,
        socket_path=str(tmp_path / "control.sock"),
        streamserver_ip="127.0.0.1",
        streamserver_port=8097,
    )

    # the control script sends the repeat mode as plain text
    for repeat_mode in ("all", "one", "off"):
        await server._execute_command(
            "player_queues/repeat", {"queue_id": queue_id, "repeat_mode": repeat_mode}
        )
        queue = await server._execute_command("player_queues/get", {"queue_id": queue_id})

        assert queue.repeat_mode is RepeatMode(repeat_mode)
        assert server._serialize(queue)["repeat_mode"] == repeat_mode


async def test_command_runs_as_the_server(tmp_path: Path) -> None:
    """A command on a connection that carries the user who started the stream runs as the server."""
    server = _make_server(tmp_path / "control.sock")
    senders: list[User | None] = []

    async def play() -> None:
        senders.append(get_current_user())

    mass = cast("MagicMock", server.mass)
    mass.command_handlers = {
        "player_queues/play": APICommandHandler.parse("player_queues/play", play)
    }

    with user_auth_context(User(user_id="user-a", username="a", role=UserRole.USER)):
        await server._execute_command("player_queues/play", {})

    assert senders == [None]


async def test_user_set_by_a_command_does_not_reach_the_next_command(tmp_path: Path) -> None:
    """A user a command sets while it runs is not the user of the next command on the connection."""
    server = _make_server(tmp_path / "control.sock")
    senders: list[User | None] = []

    async def play() -> None:
        senders.append(get_current_user())
        set_current_user(User(user_id="user-b", username="b", role=UserRole.USER))

    mass = cast("MagicMock", server.mass)
    mass.command_handlers = {
        "player_queues/play": APICommandHandler.parse("player_queues/play", play)
    }

    await server._execute_command("player_queues/play", {})
    await server._execute_command("player_queues/play", {})

    assert senders == [None, None]
