"""The queue DJ of a player through the lifecycle of that player, on a running server."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import EventType, IdentifierType, PlayerFeature, QueueOption

from music_assistant.providers.ai_radio.constants import ATTR_AIRED_AT, ATTR_QUEUE_DJ
from tests.scenarios.harness import DEFAULT_FEATURES, MUSIC_PROVIDER

from .test_queue_dj import DummyQueueDJ

if TYPE_CHECKING:
    from pathlib import Path

    from tests.scenarios.harness import Scenario

LIVING = {IdentifierType.MAC_ADDRESS: "A8:40:41:00:00:01"}
# the events the provider follows the queues with
DJ_EVENTS = (
    EventType.QUEUE_ADDED,
    EventType.QUEUE_ITEMS_UPDATED,
    EventType.QUEUE_UPDATED,
    EventType.PLAYER_REMOVED,
)


def _queue_dj(scenario: Scenario, tmp_path: Path) -> DummyQueueDJ:
    """
    Return a queue DJ that follows the events of the running server.

    :param scenario: The running server.
    :param tmp_path: Where the DJ stores its assignments.
    """
    dj = DummyQueueDJ(tmp_path)
    dj.mass = scenario.mass  # type: ignore[assignment]
    scenario.mass.subscribe(dj._on_dj_queue_event, DJ_EVENTS)
    return dj


async def test_a_dj_stays_on_the_queue_of_a_player_that_is_disabled_and_enabled(
    scenario: Scenario, tmp_path: Path
) -> None:
    """Disabling a player is no removal: its queue keeps its DJ once it is enabled again."""
    wiim = await scenario.add_provider("wiim")
    living = wiim.protocol("wiim_living", "Living", identifiers=LIVING)
    await scenario.register(living)
    player_id = scenario.single_player(living).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    dj = _queue_dj(scenario, tmp_path)
    await scenario.play(player_id)
    await dj.set_queue_dj(queue_id, "rick")
    await scenario.idle()

    await scenario.disable(player_id)
    await scenario.idle()
    await scenario.enable(player_id)
    await scenario.idle()

    assert scenario.player(player_id) is not None
    assert dj._dj_queues[queue_id].host_id == "rick"


async def test_a_dj_goes_with_its_player_when_that_is_removed(
    scenario: Scenario, tmp_path: Path
) -> None:
    """A removed player is gone: its queue loses its DJ."""
    wiim = await scenario.add_provider("wiim")
    living = wiim.protocol("wiim_living", "Living", identifiers=LIVING)
    await scenario.register(living)
    player_id = scenario.single_player(living).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    dj = _queue_dj(scenario, tmp_path)
    await dj.set_queue_dj(queue_id, "rick")
    await scenario.idle()

    await scenario.remove(player_id)
    await scenario.idle()

    assert queue_id not in dj._dj_queues
    assert _stored_queue_djs(tmp_path) == {}


async def test_a_dj_keeps_a_browser_player_whose_client_disconnects(
    scenario: Scenario, tmp_path: Path
) -> None:
    """
    A DJ switched on for the queue of a browser player keeps that player while it is away.

    Its queue is empty; the player stays, unavailable, and when its client connects again its
    queue still has the DJ. Switching the DJ off again does not undo that.
    """
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True)
    await scenario.register(browser)
    queue_id = scenario.mass.player_queues.queue_id_for("sendspin_web_3f2a")
    dj = _queue_dj(scenario, tmp_path)
    await dj.set_queue_dj(queue_id, "rick")
    await scenario.idle()

    await scenario.unregister(browser)
    await scenario.idle()

    away = scenario.player("sendspin_web_3f2a")
    assert away is not None
    assert away.available is False
    assert scenario.removals() == []

    await scenario.register(scenario.protocol("sendspin_web_3f2a"))
    await scenario.idle()

    assert dj._dj_queues[queue_id].host_id == "rick"

    await dj.set_queue_dj(queue_id, None)
    await scenario.unregister(scenario.protocol("sendspin_web_3f2a"))
    await scenario.idle()

    assert scenario.player("sendspin_web_3f2a") is not None
    assert scenario.removals() == []


async def test_a_dj_goes_with_a_disabled_player_that_is_removed(
    scenario: Scenario, tmp_path: Path
) -> None:
    """A disabled player that is then removed is gone: its queue loses its DJ."""
    wiim = await scenario.add_provider("wiim")
    living = wiim.protocol("wiim_living", "Living", identifiers=LIVING)
    await scenario.register(living)
    player_id = scenario.single_player(living).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    dj = _queue_dj(scenario, tmp_path)
    await dj.set_queue_dj(queue_id, "rick")
    await scenario.disable(player_id)
    await scenario.idle()

    await scenario.remove(player_id)
    await scenario.idle()

    assert queue_id not in dj._dj_queues


async def test_a_dj_goes_with_a_disabled_player_that_goes_in_a_merge(
    scenario: Scenario, tmp_path: Path
) -> None:
    """A disabled player merged into another one is gone: its queue loses its DJ."""
    airplay = await scenario.add_provider("airplay")
    chromecast = await scenario.add_provider("chromecast")
    tv_airplay = airplay.protocol(
        "ap_tv", "Living TV", role="audio", identifiers={IdentifierType.AIRPLAY_ID: "C0:FF:EE:01"}
    )
    tv_cast = chromecast.protocol(
        "cast_tv", "Living TV", role="audio", identifiers={IdentifierType.CAST_UUID: "6f0c1a2b"}
    )
    await scenario.register(tv_airplay)
    await scenario.advance(15)
    await scenario.register(tv_cast)
    await scenario.advance(15)
    keep_id = scenario.single_player(tv_airplay).player_id
    absorb_id = scenario.single_player(tv_cast).player_id
    absorb_queue_id = scenario.mass.player_queues.queue_id_for(absorb_id)
    dj = _queue_dj(scenario, tmp_path)
    await dj.set_queue_dj(absorb_queue_id, "rick")
    await scenario.disable(absorb_id)
    await scenario.idle()

    await scenario.mass.players.merge(absorb_id, keep_id)
    await scenario.idle()

    assert absorb_queue_id not in dj._dj_queues


async def test_a_clip_that_starts_playing_keeps_its_aired_time_over_a_restart(
    scenario: Scenario, tmp_path: Path
) -> None:
    """The clip a queue starts playing gets its aired time, which the saved queue holds."""
    wiim = await scenario.add_provider("wiim")
    living = wiim.protocol(
        "wiim_living",
        "Living",
        identifiers=LIVING,
        supported_features={*DEFAULT_FEATURES, PlayerFeature.ENQUEUE},
    )
    await scenario.register(living)
    player_id = scenario.single_player(living).player_id
    dj = _queue_dj(scenario, tmp_path)
    await scenario.play(player_id)
    await dj.set_queue_dj(scenario.mass.player_queues.queue_id_for(player_id), "rick")
    queues = scenario.mass.player_queues
    await scenario.command(
        queues.play_media(player_id, f"{MUSIC_PROVIDER}://track/0_0_1", option=QueueOption.ADD)
    )
    await scenario.idle()
    clip = queues.items(player_id)[1]
    clip.extra_attributes[ATTR_QUEUE_DJ] = True

    await scenario.command(queues.next(player_id))
    await scenario.idle()

    aired_at = clip.extra_attributes[ATTR_AIRED_AT]
    await scenario.restart()
    restored = scenario.mass.player_queues.items(player_id)[1]
    assert restored.extra_attributes[ATTR_AIRED_AT] == aired_at


async def test_a_dj_stored_under_the_id_of_a_player_moves_to_its_queue_when_that_registers(
    scenario: Scenario, tmp_path: Path
) -> None:
    """
    A DJ stored under the id of a player is the DJ of that player's queue once it registers.

    The DJ starts before the player registers, and its queue gets its id at that registration.
    """
    _store_queue_djs(tmp_path, {"sendspin_web_3f2a": {"host_id": "rick"}})
    dj = _queue_dj(scenario, tmp_path)
    await dj._load_queue_dj()
    sendspin = await scenario.add_provider("sendspin")

    await scenario.register(
        sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True)
    )
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for("sendspin_web_3f2a")
    assert list(dj._dj_queues) == [queue_id]
    assert dj._dj_queues[queue_id].queue_id == queue_id
    assert list(_stored_queue_djs(tmp_path)) == [queue_id]
    assert await dj.get_queue_dj_status() == {
        "sendspin_web_3f2a": {"host_id": "rick", "station_id": ""}
    }


def _store_queue_djs(tmp_path: Path, queues: dict[str, Any]) -> None:
    """
    Write the stored DJ assignments.

    :param tmp_path: Where the DJ stores its assignments.
    :param queues: The assignments, by key.
    """
    (tmp_path / "queue_dj.json").write_text(json.dumps({"version": 1, "queues": queues}))


def _stored_queue_djs(tmp_path: Path) -> dict[str, Any]:
    """
    Return the stored DJ assignments, by key.

    :param tmp_path: Where the DJ stores its assignments.
    """
    queues: dict[str, Any] = json.loads((tmp_path / "queue_dj.json").read_text())["queues"]
    return queues


async def test_a_dj_whose_queue_moved_to_a_browser_player_keeps_that_player(
    scenario: Scenario, tmp_path: Path
) -> None:
    """
    A DJ picked for Living's queue stays with it once its music moved to a browser player.

    The browser player has no stored config. Its queue is cleared and its client disconnects:
    the player stays, unavailable, and the queue it holds keeps its DJ.
    """
    wiim = await scenario.add_provider("wiim")
    living = wiim.protocol("wiim_living", "Living", identifiers=LIVING)
    await scenario.register(living)
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True)
    await scenario.register(browser)
    player_id = scenario.single_player(living).player_id
    queues = scenario.mass.player_queues
    queue_id = queues.queue_id_for(player_id)
    dj = _queue_dj(scenario, tmp_path)
    await scenario.play(player_id)
    await dj.set_queue_dj(queue_id, "rick")
    await scenario.idle()

    await queues.transfer_queue(player_id, "sendspin_web_3f2a", auto_play=False)
    await scenario.idle()
    queues.clear(queue_id)
    await scenario.unregister(browser)
    await scenario.idle()

    assert queue_id in dj._dj_queues
    assert dj._dj_queues[queue_id].host_id == "rick"
    assert await dj.get_queue_dj_status() == {
        "sendspin_web_3f2a": {"host_id": "rick", "station_id": ""}
    }
    assert queues.queue_id_for("sendspin_web_3f2a") == queue_id
    away = scenario.player("sendspin_web_3f2a")
    assert away is not None
    assert away.available is False
    assert scenario.removals() == []
