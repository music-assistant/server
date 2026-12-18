"""
Tests for the one-shot step that keeps the continuous stream for crossfade and overlay users.

A Google Cast, Roku or Raumfeld player switched to one continuous stream by itself while its
queue had crossfade on, and every player did while its queue had the audio overlay on, and so
did the leader of a sync group for the queue of the group. The step stores the continuous stream
as the playback method of exactly those players, from the stored settings and cached queues only,
once per install.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from music_assistant.constants import (
    CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED,
    CONF_CORE,
    CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYER_PROTOCOLS,
    PlaybackMethod,
)
from music_assistant.controllers.config.playback_method_migration import (
    migrate_bluesound_playback_method,
    migrate_crossfade_overlay_playback_method,
)
from music_assistant.controllers.player_queues.constants import CACHE_CATEGORY_PLAYER_QUEUE_STATE

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

CONTINUOUS = PlaybackMethod.CONTINUOUS.value
OVERLAY_SOURCE = {"item_id": "rain", "provider": "ambient", "name": "Rain", "media_type": "sound"}


def _prepare(mass: MusicAssistant, protocols: dict[str, Any], *, crossfade_default: bool) -> None:
    """
    Give the server the given protocol records and crossfade default, before the step ran.

    :param mass: The MusicAssistant instance to store them on.
    :param protocols: The stored protocol records, by protocol id.
    :param crossfade_default: The global crossfade default.
    """
    mass.config.set(CONF_PLAYER_PROTOCOLS, protocols)
    mass.config.set(f"{CONF_CORE}/player_queues/values/crossfade_enabled", crossfade_default)
    # the full boot of the fixture already ran (and marked) the steps
    mass.config.remove(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED)
    mass.config.remove(CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED)


def _record(
    player_id: Any, provider: str, values: Any = None, role: str = "native"
) -> dict[str, Any]:
    """
    Return a stored protocol record.

    :param player_id: The id of the player the protocol belongs to.
    :param provider: The instance id of its provider.
    :param values: Its stored values.
    :param role: Its role within the player.
    """
    record: dict[str, Any] = {"player_id": player_id, "provider": provider, "role": role}
    if values is not None:
        record["values"] = values
    return record


async def _cache_queue(mass: MusicAssistant, queue_id: str, state: Any) -> None:
    """
    Store the cached state of a queue, as the queue controller persists it.

    :param mass: The MusicAssistant instance to store it in.
    :param queue_id: The key the state is stored under: the id of the queue, or the id of its
        player as an older version stored it.
    :param state: The cached state.
    """
    await mass.cache.set(
        key=queue_id,
        data=state,
        provider="player_queues",
        category=CACHE_CATEGORY_PLAYER_QUEUE_STATE,
        persistent=True,
    )


def _queue_state(
    *, crossfade_override: Any = None, overlay_enabled: Any = False, overlay_source: Any = None
) -> dict[str, Any]:
    """
    Return the cached state of a queue in the layout the queue controller writes.

    :param crossfade_override: The crossfade the queue pins, None to follow the global default.
    :param overlay_enabled: Whether the audio overlay is on.
    :param overlay_source: The sound picked for the overlay.
    """
    return {
        "cache_format_version": 1,
        "queue": {"overlay_enabled": overlay_enabled, "overlay_source": overlay_source},
        "crossfade_override": crossfade_override,
    }


def _group(group_id: Any, members: Any, provider: str = "sync_group") -> dict[str, Any]:
    """
    Return the stored record of a group with the given configured members.

    :param group_id: The id of the group's player.
    :param members: The stored member list.
    :param provider: The instance id of its provider.
    """
    return _record(group_id, provider, values={"group_members": members}, role="virtual")


def _method(mass: MusicAssistant, protocol_id: str) -> Any:
    """Return the playback method stored for a protocol, where its protocol object reads it."""
    return mass.config.get_protocol_value(protocol_id, CONF_PLAYBACK_METHOD)


async def test_crossfade_keeps_the_continuous_stream_on_the_three_kinds(
    mass: MusicAssistant,
) -> None:
    """With crossfade on, Cast, Roku and Raumfeld outputs get the continuous stream, others not."""
    _prepare(
        mass,
        {
            "cast_1": _record("player_cast", "chromecast"),
            "cast_1_airplay": _record("player_cast", "airplay", role="audio"),
            "roku_1": _record("player_roku", "roku_media_assistant--abc"),
            "raumfeld_1": _record("player_raumfeld", "raumfeld--def", values={"volume": 30}),
            "sonos_1": _record("player_sonos", "sonos"),
        },
        crossfade_default=False,
    )
    for player_id in ("player_cast", "player_roku", "player_raumfeld", "player_sonos"):
        await _cache_queue(mass, player_id, _queue_state(crossfade_override=True))

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") == CONTINUOUS
    assert _method(mass, "roku_1") == CONTINUOUS
    assert _method(mass, "raumfeld_1") == CONTINUOUS
    # the other values of a record stay as they are
    assert mass.config.get_protocol_value("raumfeld_1", "volume") == 30
    # a Sonos speaker plays gapless and AirPlay plays a continuous stream anyway
    assert _method(mass, "sonos_1") is None
    assert _method(mass, "cast_1_airplay") is None
    assert mass.config.get(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED) is True


@pytest.mark.parametrize(
    ("crossfade_default", "crossfade_override", "expected"),
    [
        (True, None, CONTINUOUS),
        (False, None, None),
        (True, False, None),
        (False, True, CONTINUOUS),
    ],
    ids=["global default on", "global default off", "pinned off", "pinned on"],
)
async def test_crossfade_is_the_pinned_one_else_the_global_default(
    mass: MusicAssistant, crossfade_default: bool, crossfade_override: Any, expected: Any
) -> None:
    """A queue that pins crossfade follows its pin, any other queue the global default."""
    _prepare(mass, {"cast_1": _record("player_cast", "chromecast")}, crossfade_default=True)
    mass.config.set(f"{CONF_CORE}/player_queues/values/crossfade_enabled", crossfade_default)
    await _cache_queue(mass, "player_cast", _queue_state(crossfade_override=crossfade_override))

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") == expected


async def test_a_player_without_a_cached_queue_follows_the_global_default(
    mass: MusicAssistant,
) -> None:
    """An offline player, or one whose queue is not cached, plays the global default."""
    _prepare(mass, {"cast_1": _record("player_offline", "chromecast")}, crossfade_default=True)

    await migrate_crossfade_overlay_playback_method(mass)

    assert mass.players.get_player("player_offline") is None
    assert _method(mass, "cast_1") == CONTINUOUS


async def test_the_overlay_keeps_the_continuous_stream_on_every_output(
    mass: MusicAssistant,
) -> None:
    """With the overlay on, every output of the player gets the continuous stream."""
    _prepare(
        mass,
        {
            "sonos_1": _record("player_a", "sonos"),
            "sonos_1_airplay": _record("player_a", "airplay", role="audio"),
            "sonos_1_cast": _record("player_a", "chromecast", role="audio"),
            "hass_1": _record("player_a", "hass_players", role="control"),
            "sonos_2": _record("player_b", "sonos"),
        },
        crossfade_default=False,
    )
    await _cache_queue(
        mass, "player_a", _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE)
    )
    await _cache_queue(mass, "player_b", _queue_state())

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_1") == CONTINUOUS
    assert _method(mass, "sonos_1_airplay") == CONTINUOUS
    assert _method(mass, "sonos_1_cast") == CONTINUOUS
    # a protocol that only controls the device plays nothing
    assert _method(mass, "hass_1") is None
    assert _method(mass, "sonos_2") is None


@pytest.mark.parametrize(
    ("overlay_enabled", "overlay_source"),
    [(True, None), (False, OVERLAY_SOURCE), ("yes", OVERLAY_SOURCE), (True, "rain")],
    ids=["no sound picked", "switched off", "not a bool", "broken sound"],
)
async def test_an_overlay_that_does_not_play_changes_nothing(
    mass: MusicAssistant, overlay_enabled: Any, overlay_source: Any
) -> None:
    """Only an overlay that is on with a sound picked kept the player on a continuous stream."""
    _prepare(mass, {"sonos_1": _record("player_a", "sonos")}, crossfade_default=False)
    await _cache_queue(
        mass,
        "player_a",
        _queue_state(overlay_enabled=overlay_enabled, overlay_source=overlay_source),
    )

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_1") is None


async def test_a_group_of_its_own_kind_is_left_alone(mass: MusicAssistant) -> None:
    """A sync group plays with the method of its leader and has no setting of its own."""
    _prepare(
        mass,
        {
            "syncgroup_1": _record("syncgroup_1", "sync_group", role="virtual"),
            "cast_group": _record("cast_group", "chromecast"),
        },
        crossfade_default=True,
    )
    await _cache_queue(
        mass, "syncgroup_1", _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE)
    )

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "syncgroup_1") is None
    # a Cast group is a Cast player of its own
    assert _method(mass, "cast_group") == CONTINUOUS


async def test_the_overlay_of_a_sync_group_keeps_the_continuous_stream_on_its_members(
    mass: MusicAssistant,
) -> None:
    """With the overlay on a sync group's queue, every output of each member gets it."""
    _prepare(
        mass,
        {
            "syncgroup_1": _group("syncgroup_1", ["player_a", "player_b"]),
            "sonos_a": _record("player_a", "sonos"),
            "sonos_a_airplay": _record("player_a", "airplay", role="audio"),
            "hass_a": _record("player_a", "hass_players", role="control"),
            "squeezelite_b": _record("player_b", "squeezelite"),
            "sonos_c": _record("player_c", "sonos"),
        },
        crossfade_default=False,
    )
    await _cache_queue(
        mass, "syncgroup_1", _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE)
    )
    for player_id in ("player_a", "player_b", "player_c"):
        await _cache_queue(mass, player_id, _queue_state())

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_a") == CONTINUOUS
    assert _method(mass, "sonos_a_airplay") == CONTINUOUS
    assert _method(mass, "squeezelite_b") == CONTINUOUS
    # a protocol that only controls a member, the group itself and a player outside it stay
    assert _method(mass, "hass_a") is None
    assert _method(mass, "syncgroup_1") is None
    assert _method(mass, "sonos_c") is None


async def test_crossfade_of_a_sync_group_keeps_the_continuous_stream_on_the_three_kinds(
    mass: MusicAssistant,
) -> None:
    """With crossfade on a sync group's queue, its Cast, Roku and Raumfeld members get it."""
    members = ["player_cast", "player_roku", "player_raumfeld", "player_sonos"]
    _prepare(
        mass,
        {
            "syncgroup_1": _group("syncgroup_1", members),
            "cast_1": _record("player_cast", "chromecast"),
            "roku_1": _record("player_roku", "roku_media_assistant--abc"),
            "raumfeld_1": _record("player_raumfeld", "raumfeld"),
            "sonos_1": _record("player_sonos", "sonos"),
        },
        crossfade_default=False,
    )
    await _cache_queue(mass, "syncgroup_1", _queue_state(crossfade_override=True))
    # their own queues have crossfade off, so only the group's queue counts
    for player_id in members:
        await _cache_queue(mass, player_id, _queue_state(crossfade_override=False))

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") == CONTINUOUS
    assert _method(mass, "roku_1") == CONTINUOUS
    assert _method(mass, "raumfeld_1") == CONTINUOUS
    assert _method(mass, "sonos_1") is None


@pytest.mark.parametrize(
    ("crossfade_default", "group_crossfade", "expected"),
    [(True, None, CONTINUOUS), (False, None, None), (True, False, None), (False, True, CONTINUOUS)],
    ids=["global default on", "global default off", "pinned off", "pinned on"],
)
async def test_crossfade_of_a_sync_group_is_its_pin_else_the_global_default(
    mass: MusicAssistant, crossfade_default: bool, group_crossfade: Any, expected: Any
) -> None:
    """A sync group's queue follows its own crossfade pin, else the global default."""
    _prepare(
        mass,
        {
            "syncgroup_1": _group("syncgroup_1", ["player_cast"]),
            "cast_1": _record("player_cast", "chromecast"),
        },
        crossfade_default=crossfade_default,
    )
    await _cache_queue(mass, "syncgroup_1", _queue_state(crossfade_override=group_crossfade))
    await _cache_queue(mass, "player_cast", _queue_state(crossfade_override=False))

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") == expected


async def test_a_sync_group_without_the_overlay_or_crossfade_changes_nothing(
    mass: MusicAssistant,
) -> None:
    """A sync group whose queue has neither on leaves its members as they are."""
    _prepare(
        mass,
        {
            "syncgroup_1": _group("syncgroup_1", ["player_cast", "player_sonos"]),
            "cast_1": _record("player_cast", "chromecast"),
            "sonos_1": _record("player_sonos", "sonos"),
        },
        crossfade_default=False,
    )
    for queue_id in ("syncgroup_1", "player_cast", "player_sonos"):
        await _cache_queue(mass, queue_id, _queue_state(overlay_source=OVERLAY_SOURCE))

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") is None
    assert _method(mass, "sonos_1") is None


@pytest.mark.parametrize(
    "group",
    [
        _record("syncgroup_1", "sync_group", role="virtual"),
        _group("syncgroup_1", "player_a"),
        _group("syncgroup_1", [None, 5, {"player_id": "player_a"}, "player_unknown"]),
        _record("syncgroup_1", "sync_group", values=["player_a"], role="virtual"),
        _group(None, ["player_a"]),
        _group(["syncgroup_1"], ["player_a"]),
    ],
    ids=[
        "no members",
        "members not a list",
        "no member that is an id of a stored player",
        "values not a mapping",
        "no player",
        "player not a string",
    ],
)
async def test_a_sync_group_whose_members_can_not_be_read_changes_nothing(
    mass: MusicAssistant, group: dict[str, Any]
) -> None:
    """A sync group without readable members leaves every player alone, and the step finishes."""
    _prepare(
        mass,
        {"syncgroup_1": group, "sonos_a": _record("player_a", "sonos")},
        crossfade_default=False,
    )
    await _cache_queue(
        mass, "syncgroup_1", _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE)
    )

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_a") is None
    assert mass.config.get(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED) is True


async def test_a_member_of_two_sync_groups_follows_either(mass: MusicAssistant) -> None:
    """A player in two sync groups keeps the continuous stream when one of them played one."""
    _prepare(
        mass,
        {
            "syncgroup_1": _group("syncgroup_1", ["player_a", "player_b"]),
            "syncgroup_2": _group("syncgroup_2", ["player_a"]),
            "sonos_a": _record("player_a", "sonos"),
            "sonos_b": _record("player_b", "sonos"),
        },
        crossfade_default=False,
    )
    await _cache_queue(mass, "syncgroup_1", _queue_state())
    await _cache_queue(
        mass, "syncgroup_2", _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE)
    )

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_a") == CONTINUOUS
    assert _method(mass, "sonos_b") is None


async def test_a_universal_group_leaves_its_members_alone(mass: MusicAssistant) -> None:
    """A universal group always plays a continuous stream of its own, so its members keep theirs."""
    _prepare(
        mass,
        {
            "ugp_1": _group("ugp_1", ["player_a"], provider="universal_group"),
            "sonos_a": _record("player_a", "sonos"),
        },
        crossfade_default=True,
    )
    await _cache_queue(
        mass, "ugp_1", _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE)
    )
    await _cache_queue(mass, "player_a", _queue_state(crossfade_override=False))

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_a") is None
    assert _method(mass, "ugp_1") is None


@pytest.mark.parametrize(
    "stored", [PlaybackMethod.PLAYER_QUEUE.value, PlaybackMethod.TRACK_BY_TRACK.value]
)
async def test_another_stored_method_is_replaced(mass: MusicAssistant, stored: str) -> None:
    """A player that played a continuous stream whatever its setting said keeps playing one."""
    _prepare(
        mass,
        {"raumfeld_1": _record("player_a", "raumfeld", values={CONF_PLAYBACK_METHOD: stored})},
        crossfade_default=True,
    )

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "raumfeld_1") == CONTINUOUS


async def test_the_step_runs_once(mass: MusicAssistant) -> None:
    """Once the marker is claimed, a later start changes nothing, also for new crossfade users."""
    _prepare(mass, {"cast_1": _record("player_a", "chromecast")}, crossfade_default=False)
    await migrate_crossfade_overlay_playback_method(mass)
    assert _method(mass, "cast_1") is None

    mass.config.set(f"{CONF_CORE}/player_queues/values/crossfade_enabled", True)
    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") is None


async def test_a_second_run_finds_nothing_to_change(
    mass: MusicAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Run again without its marker, the step stores nothing new."""
    _prepare(mass, {"cast_1": _record("player_a", "chromecast")}, crossfade_default=True)
    await migrate_crossfade_overlay_playback_method(mass)
    record_after_first_run = mass.config.get_protocol_record("cast_1")
    mass.config.remove(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED)
    caplog.clear()

    await migrate_crossfade_overlay_playback_method(mass)

    assert mass.config.get_protocol_record("cast_1") == record_after_first_run
    assert "Stored the continuous stream" not in caplog.text


@pytest.mark.parametrize(
    "protocols",
    [
        "not a mapping",
        {"cast_1": "not a mapping"},
        {"cast_1": {"provider": "chromecast"}},
        {"cast_1": _record(["player_a"], "chromecast")},
        {"cast_1": {"player_id": "player_a"}},
    ],
    ids=["protocols", "record", "no player", "player not a string", "no provider"],
)
async def test_broken_protocol_records_are_skipped(mass: MusicAssistant, protocols: Any) -> None:
    """A record that can not be read is left as it is, and the marker is claimed."""
    _prepare(mass, {}, crossfade_default=True)
    mass.config.set(CONF_PLAYER_PROTOCOLS, protocols)

    await migrate_crossfade_overlay_playback_method(mass)

    assert mass.config.get(CONF_PLAYER_PROTOCOLS) == protocols
    assert mass.config.get(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED) is True


@pytest.mark.parametrize("values", ["not a mapping", ["a", "list"]])
async def test_broken_values_are_replaced(mass: MusicAssistant, values: Any) -> None:
    """Values that can not be read hold nothing, so the playback method replaces them."""
    _prepare(
        mass, {"cast_1": _record("player_a", "chromecast", values=values)}, crossfade_default=True
    )

    await migrate_crossfade_overlay_playback_method(mass)

    record = mass.config.get_protocol_record("cast_1")
    assert record is not None
    assert record["values"] == {CONF_PLAYBACK_METHOD: CONTINUOUS}


@pytest.mark.parametrize(
    "state",
    [
        "not a mapping",
        {"queue": "not a mapping", "crossfade_override": None},
        {"crossfade_override": "yes"},
        {},
    ],
    ids=["state", "queue", "pin not a bool", "empty"],
)
async def test_a_broken_cached_queue_follows_the_global_default(
    mass: MusicAssistant, state: Any
) -> None:
    """A cached queue that can not be read is taken as one that follows the global default."""
    _prepare(mass, {"cast_1": _record("player_a", "chromecast")}, crossfade_default=True)
    await _cache_queue(mass, "player_a", state)

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") == CONTINUOUS


async def test_a_queue_cached_before_its_fields_were_nested(mass: MusicAssistant) -> None:
    """A queue cached with its wire fields at the top level is read as well."""
    _prepare(mass, {"sonos_1": _record("player_a", "sonos")}, crossfade_default=False)
    await _cache_queue(
        mass, "player_a", {"overlay_enabled": True, "overlay_source": OVERLAY_SOURCE}
    )

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_1") == CONTINUOUS


async def test_a_failure_leaves_the_marker_for_a_retry(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step that fails never stops the start, and runs again at the next one."""
    _prepare(mass, {"cast_1": _record("player_a", "chromecast")}, crossfade_default=True)
    monkeypatch.setattr(mass.cache, "get_all", AsyncMock(side_effect=RuntimeError("broken")))

    await migrate_crossfade_overlay_playback_method(mass)

    assert mass.config.get(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED) is None
    assert _method(mass, "cast_1") is None

    monkeypatch.undo()
    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "cast_1") == CONTINUOUS
    assert mass.config.get(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED) is True


@pytest.mark.parametrize(
    ("crossfade_default", "crossfade_override", "expected"),
    [
        (True, None, CONTINUOUS),
        (False, None, None),
        (True, False, None),
        (False, True, CONTINUOUS),
    ],
    ids=["global default on", "global default off", "pinned off", "pinned on"],
)
async def test_a_bluesound_player_with_crossfade_keeps_the_continuous_stream(
    mass: MusicAssistant, crossfade_default: bool, crossfade_override: Any, expected: Any
) -> None:
    """A Bluesound player keeps the continuous stream where its queue has crossfade on."""
    _prepare(
        mass,
        {
            "blu_1": _record("player_blu", "bluesound--abc", values={"volume": 30}),
            "sonos_1": _record("player_sonos", "sonos"),
        },
        crossfade_default=crossfade_default,
    )
    for player_id in ("player_blu", "player_sonos"):
        await _cache_queue(mass, player_id, _queue_state(crossfade_override=crossfade_override))

    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == expected
    assert mass.config.get_protocol_value("blu_1", "volume") == 30
    assert _method(mass, "sonos_1") is None
    assert mass.config.get(CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED) is True


@pytest.mark.parametrize(
    ("queue_state", "expected"),
    [
        (_queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE), CONTINUOUS),
        (_queue_state(overlay_enabled=False, overlay_source=OVERLAY_SOURCE), None),
        (_queue_state(), None),
    ],
    ids=["overlay on", "overlay off", "no overlay"],
)
async def test_a_bluesound_player_with_the_overlay_keeps_the_continuous_stream(
    mass: MusicAssistant, queue_state: dict[str, Any], expected: Any
) -> None:
    """A Bluesound player keeps the continuous stream where its queue has the overlay on."""
    _prepare(mass, {"blu_1": _record("player_blu", "bluesound")}, crossfade_default=False)
    await _cache_queue(mass, "player_blu", queue_state)

    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == expected


async def test_the_overlay_of_a_sync_group_keeps_the_continuous_stream_on_bluesound(
    mass: MusicAssistant,
) -> None:
    """A Bluesound member of a sync group with the overlay on keeps the continuous stream."""
    _prepare(
        mass,
        {
            "blu_1": _record("player_blu", "bluesound"),
            "group_1": _group("syncgroup_z", ["player_blu"]),
        },
        crossfade_default=False,
    )
    await _cache_queue(
        mass, "syncgroup_z", _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE)
    )

    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == CONTINUOUS


async def test_a_bluesound_player_without_a_cached_queue_follows_the_global_default(
    mass: MusicAssistant,
) -> None:
    """A Bluesound player whose queue is not cached follows the global crossfade setting."""
    _prepare(mass, {"blu_1": _record("player_offline", "bluesound")}, crossfade_default=True)

    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == CONTINUOUS


async def test_crossfade_of_a_sync_group_keeps_the_continuous_stream_on_bluesound(
    mass: MusicAssistant,
) -> None:
    """A Bluesound member of a sync group with crossfade on keeps the continuous stream."""
    _prepare(
        mass,
        {
            "blu_1": _record("player_blu", "bluesound"),
            "group_1": _group("syncgroup_z", ["player_blu"]),
        },
        crossfade_default=False,
    )
    await _cache_queue(mass, "syncgroup_z", _queue_state(crossfade_override=True))

    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == CONTINUOUS


@pytest.mark.parametrize(
    "stored", [PlaybackMethod.TRACK_BY_TRACK.value, CONTINUOUS, "something else"]
)
async def test_a_stored_bluesound_method_is_left_alone(mass: MusicAssistant, stored: str) -> None:
    """A Bluesound player with a stored playback method keeps it."""
    _prepare(
        mass,
        {"blu_1": _record("player_blu", "bluesound", values={CONF_PLAYBACK_METHOD: stored})},
        crossfade_default=True,
    )

    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == stored


@pytest.mark.parametrize(
    "protocols",
    [
        "not a mapping",
        {"blu_1": "not a mapping"},
        {"blu_1": {"provider": "bluesound"}},
        {"blu_1": _record(["player_a"], "bluesound")},
    ],
    ids=["protocols", "record", "no player", "player not a string"],
)
async def test_broken_bluesound_records_are_skipped(mass: MusicAssistant, protocols: Any) -> None:
    """A record that can not be read is left as it is, and the marker is claimed."""
    _prepare(mass, {}, crossfade_default=True)
    mass.config.set(CONF_PLAYER_PROTOCOLS, protocols)

    await migrate_bluesound_playback_method(mass)

    assert mass.config.get(CONF_PLAYER_PROTOCOLS) == protocols
    assert mass.config.get(CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED) is True


async def test_broken_bluesound_values_are_replaced(mass: MusicAssistant) -> None:
    """Values that can not be read hold nothing, so the playback method replaces them."""
    _prepare(
        mass,
        {"blu_1": _record("player_blu", "bluesound", values="not a mapping")},
        crossfade_default=True,
    )

    await migrate_bluesound_playback_method(mass)

    record = mass.config.get_protocol_record("blu_1")
    assert record is not None
    assert record["values"] == {CONF_PLAYBACK_METHOD: CONTINUOUS}


async def test_the_bluesound_step_runs_once_and_changes_nothing_a_second_time(
    mass: MusicAssistant,
) -> None:
    """Run again, with or without its marker, the step stores nothing new."""
    _prepare(mass, {"blu_1": _record("player_blu", "bluesound")}, crossfade_default=True)
    await migrate_bluesound_playback_method(mass)
    record_after_first_run = mass.config.get_protocol_record("blu_1")

    mass.config.set(f"{CONF_CORE}/player_queues/values/crossfade_enabled", False)
    await migrate_bluesound_playback_method(mass)
    mass.config.remove(CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED)
    await migrate_bluesound_playback_method(mass)

    assert mass.config.get_protocol_record("blu_1") == record_after_first_run
    assert _method(mass, "blu_1") == CONTINUOUS


async def test_a_bluesound_failure_leaves_the_marker_for_a_retry(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step that fails never stops the start, and runs again at the next one."""
    _prepare(mass, {"blu_1": _record("player_blu", "bluesound")}, crossfade_default=True)
    monkeypatch.setattr(mass.cache, "get_all", AsyncMock(side_effect=RuntimeError("broken")))

    await migrate_bluesound_playback_method(mass)

    assert mass.config.get(CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED) is None
    assert _method(mass, "blu_1") is None

    monkeypatch.undo()
    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == CONTINUOUS


async def test_the_queue_under_the_queue_id_of_a_player_and_its_group_counts(
    mass: MusicAssistant,
) -> None:
    """A queue saved under its own id counts, before what an older server saved for the player."""
    _prepare(
        mass,
        {
            "syncgroup_1": _group("syncgroup_1", ["player_a"]),
            "sonos_a": _record("player_a", "sonos"),
            "cast_b": _record("player_b", "chromecast"),
            "cast_c": _record("player_c", "chromecast"),
        },
        crossfade_default=False,
    )
    for player_id, queue_id in (
        ("syncgroup_1", "mq_000000000000000a"),
        ("player_b", "mq_000000000000000b"),
        ("player_c", "mq_000000000000000c"),
    ):
        mass.player_queues._bind_queue_id(player_id, queue_id)
    await _cache_queue(
        mass,
        "mq_000000000000000a",
        _queue_state(overlay_enabled=True, overlay_source=OVERLAY_SOURCE),
    )
    await _cache_queue(mass, "mq_000000000000000b", _queue_state(crossfade_override=True))
    # under its player id: what an older server saved, which the queue under its id overrules
    await _cache_queue(mass, "mq_000000000000000c", _queue_state(crossfade_override=False))
    await _cache_queue(mass, "player_c", _queue_state(crossfade_override=True))

    await migrate_crossfade_overlay_playback_method(mass)

    assert _method(mass, "sonos_a") == CONTINUOUS
    assert _method(mass, "cast_b") == CONTINUOUS
    assert _method(mass, "cast_c") is None


async def test_a_bluesound_player_with_crossfade_under_its_queue_id_keeps_the_stream(
    mass: MusicAssistant,
) -> None:
    """The queue of a Bluesound player saved under its own id counts for the step."""
    _prepare(mass, {"blu_1": _record("player_blu", "bluesound")}, crossfade_default=False)
    mass.player_queues._bind_queue_id("player_blu", "mq_000000000000000a")
    await _cache_queue(mass, "mq_000000000000000a", _queue_state(crossfade_override=True))

    await migrate_bluesound_playback_method(mass)

    assert _method(mass, "blu_1") == CONTINUOUS
