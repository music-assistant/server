"""
Tests for the refusals of the queue routes before they start anything.

The item route and the flow route answer a url that names a queue, a playback session or a
player that is gone with a 404 that says which, before anything is claimed or opened for it.
When more than one is gone, the queue is named first, then the session, then the player.
"""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from music_assistant.controllers.streams.controller import StreamsController
from tests.controllers.streams.route_rig import (
    ITEM_ID,
    PLAYER_ID,
    QUEUE_ID,
    SESSION_ID,
    SingleItemRig,
)

ROUTES = {
    "single": StreamsController.serve_queue_item_stream,
    "flow": StreamsController.serve_queue_flow_stream,
}
REASONS = {
    "queue": f"Unknown Queue: {QUEUE_ID}",
    "session": f"Unknown (or invalid) session: {SESSION_ID}",
    "player": f"Unknown Player: {PLAYER_ID}",
}


def _make_gone(rig: SingleItemRig, what: str) -> None:
    """
    Take the queue, the playback session or the player a url names away.

    :param rig: The rig to take it from.
    :param what: What to take away: "queue", "session" or "player".
    """
    if what == "queue":
        rig.ctrl.mass.player_queues.get.return_value = None
    elif what == "session":
        # playback moved on to a session of its own
        rig.queue_data.session_id = "sess2"
    else:
        rig.ctrl.mass.players.get_output_protocol.return_value = None


@pytest.mark.parametrize("route", list(ROUTES))
@pytest.mark.parametrize(
    ("gone", "named"),
    [
        (("queue",), "queue"),
        (("session",), "session"),
        (("player",), "player"),
        (("queue", "session", "player"), "queue"),
        (("session", "player"), "session"),
    ],
    ids=["queue", "session", "player", "all", "session_and_player"],
)
async def test_a_url_that_names_what_is_gone_is_refused_with_why(
    route: str, gone: tuple[str, ...], named: str
) -> None:
    """The refusal names the first of them that is gone, and nothing is claimed or opened."""
    rig = SingleItemRig(b"", duration=180)
    for what in gone:
        _make_gone(rig, what)
    path = f"/{route}/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.{rig.fmt}"
    request = make_mocked_request(
        "GET",
        path,
        match_info={
            "session_id": SESSION_ID,
            "queue_id": QUEUE_ID,
            "queue_item_id": ITEM_ID,
            "player_id": PLAYER_ID,
            "fmt": rig.fmt,
        },
    )

    with pytest.raises(web.HTTPNotFound) as refusal:
        await ROUTES[route](rig.ctrl, request)

    assert refusal.value.reason == REASONS[named]
    rig.ctrl.logger.debug.assert_called_once_with(
        "Refusing %s request to %s: %s", "GET", path, REASONS[named]
    )
    assert rig.ctrl.audio.method_calls == []
    assert rig.ctrl._queue_stream_requests._open_item_streams == {}
