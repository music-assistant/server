"""
One-shot step that keeps the continuous stream for the users of crossfade and the audio overlay.

A player that takes its next track ahead of time but does not play gapless switched to one
continuous stream by itself while its queue had crossfade on, and every player did while its
queue had the audio overlay on. The same held for a sync group, whose leader plays the group's
queue. Both now follow the playback method of the player. This stores the continuous stream as
the playback method of those players once, so they keep playing as they did: for the queue of a
player itself, and for the queue of every sync group that lists the player as a member. A player
that is offline at the upgrade is covered as well: only stored data is read.

A Bluesound player played one continuous stream only, and now plays track by track by default,
which has no crossfade or audio overlay. A second step stores the continuous stream for a
Bluesound player whose queue (or the queue of a sync group it is a member of) has crossfade or the
audio overlay on, unless a playback method is stored for it already.

Unlike the `settings.json` migrations in `migrations.py`, it needs the cached queues, so it runs
from `MusicAssistant.start()` once the cache is set up - and before the providers load, so every
player starts with the playback method stored here.

TODO: remove after 2.13 release
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import ProtocolRole

from music_assistant.constants import (
    CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED,
    CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED,
    CONF_GROUP_MEMBERS,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYER_PROTOCOLS,
    PlaybackMethod,
)
from music_assistant.controllers.player_queues.constants import (
    CACHE_CATEGORY_PLAYER_QUEUE_STATE,
    CONF_CROSSFADE_ENABLED,
    DEFAULT_CROSSFADE_ENABLED,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)

# the domain the queue controller stores its config and cached queues under
PLAYER_QUEUES_DOMAIN = "player_queues"

# the kinds of player that take their next track ahead of time but do not play gapless
NON_GAPLESS_PROVIDER_DOMAINS = frozenset({"chromecast", "roku_media_assistant", "raumfeld"})

SYNC_GROUP_DOMAIN = "sync_group"

BLUESOUND_DOMAIN = "bluesound"


async def migrate_crossfade_overlay_playback_method(mass: MusicAssistant) -> None:
    """
    Store the continuous stream for the players that play one for crossfade or the audio overlay.

    Runs at most once per install and never raises: an install where it fails is retried on
    the next startup.

    :param mass: The MusicAssistant instance, with its cache set up.
    """
    if mass.config.get(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED, False):
        return
    try:
        queue_states = await mass.cache.get_all(
            provider=PLAYER_QUEUES_DOMAIN, category=CACHE_CATEGORY_PLAYER_QUEUE_STATE
        )
        crossfade_default = (
            mass.config.get_raw_core_config_value(
                PLAYER_QUEUES_DOMAIN, CONF_CROSSFADE_ENABLED, DEFAULT_CROSSFADE_ENABLED
            )
            is True
        )
        protocols = mass.config.get(CONF_PLAYER_PROTOCOLS, {})
        protocols = protocols if isinstance(protocols, dict) else {}
        groups_by_member = _sync_groups_by_member(protocols)
        changed = 0
        for protocol_id, record in list(protocols.items()):
            if not isinstance(record, dict) or not isinstance(
                player_id := record.get("player_id"), str
            ):
                continue
            states = [
                _queue_state(mass, queue_states, owner_id)
                for owner_id in (player_id, *groups_by_member.get(player_id, ()))
            ]
            if not any(
                _plays_continuous_stream(record, state, crossfade_default) for state in states
            ):
                continue
            values = record.get("values")
            values = dict(values) if isinstance(values, dict) else {}
            if values.get(CONF_PLAYBACK_METHOD) == PlaybackMethod.CONTINUOUS.value:
                continue
            values[CONF_PLAYBACK_METHOD] = PlaybackMethod.CONTINUOUS.value
            mass.config.set(f"{CONF_PLAYER_PROTOCOLS}/{protocol_id}/values", values)
            changed += 1
        if changed:
            LOGGER.info(
                "Stored the continuous stream as playback method of %s player output(s) that "
                "played one for crossfade or the audio overlay",
                changed,
            )
        await mass.config.async_save()
    except Exception:
        # an escape here would abort the boot. The flag stays unset, so the next startup
        # retries the (idempotent) step
        LOGGER.exception("Unable to keep the continuous stream for crossfade and the audio overlay")
        return
    mass.config.set(CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED, True, immediate=True)


async def migrate_bluesound_playback_method(mass: MusicAssistant) -> None:
    """
    Store the continuous stream for the Bluesound players whose queue has crossfade or the overlay on.

    Runs at most once per install and never raises: an install where it fails is retried on
    the next startup.

    :param mass: The MusicAssistant instance, with its cache set up.
    """
    if mass.config.get(CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED, False):
        return
    try:
        queue_states = await mass.cache.get_all(
            provider=PLAYER_QUEUES_DOMAIN, category=CACHE_CATEGORY_PLAYER_QUEUE_STATE
        )
        crossfade_default = (
            mass.config.get_raw_core_config_value(
                PLAYER_QUEUES_DOMAIN, CONF_CROSSFADE_ENABLED, DEFAULT_CROSSFADE_ENABLED
            )
            is True
        )
        protocols = mass.config.get(CONF_PLAYER_PROTOCOLS, {})
        protocols = protocols if isinstance(protocols, dict) else {}
        groups_by_member = _sync_groups_by_member(protocols)
        changed = 0
        for protocol_id, record in list(protocols.items()):
            if (
                not isinstance(record, dict)
                or _provider_domain(record) != BLUESOUND_DOMAIN
                or not isinstance(player_id := record.get("player_id"), str)
            ):
                continue
            values = record.get("values")
            values = dict(values) if isinstance(values, dict) else {}
            if CONF_PLAYBACK_METHOD in values:
                continue
            states = [
                _queue_state(mass, queue_states, owner_id)
                for owner_id in (player_id, *groups_by_member.get(player_id, ()))
            ]
            if not any(
                _plays_continuous_stream(record, state, crossfade_default)
                or _crossfade_on(state, crossfade_default)
                for state in states
            ):
                continue
            values[CONF_PLAYBACK_METHOD] = PlaybackMethod.CONTINUOUS.value
            mass.config.set(f"{CONF_PLAYER_PROTOCOLS}/{protocol_id}/values", values)
            changed += 1
        if changed:
            LOGGER.info(
                "Stored the continuous stream as playback method of %s Bluesound player(s) "
                "with crossfade or the audio overlay on",
                changed,
            )
        await mass.config.async_save()
    except Exception:
        # an escape here would abort the boot. The flag stays unset, so the next startup
        # retries the (idempotent) step
        LOGGER.exception("Unable to keep the continuous stream for Bluesound players")
        return
    mass.config.set(CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED, True, immediate=True)


def _queue_state(mass: MusicAssistant, queue_states: dict[str, Any], player_id: str) -> Any:
    """
    Return the cached state of the queue of a player, if there is one.

    It is stored under the id of the queue, or under the player id by a version from before
    the queue had an id of its own.

    :param mass: The MusicAssistant instance, with its queues controller set up.
    :param queue_states: The cached queue states, by the key they are stored under.
    :param player_id: The id of the player.
    """
    return queue_states.get(mass.player_queues.queue_id_for(player_id)) or queue_states.get(
        player_id
    )


def _plays_continuous_stream(
    record: dict[str, Any], queue_state: Any, crossfade_default: bool
) -> bool:
    """
    Return whether a stored protocol played a queue as one continuous stream.

    :param record: The stored record of the protocol.
    :param queue_state: The cached state of a queue its player plays, if there is one: that of
        the player itself, or of a sync group the player is a member of.
    :param crossfade_default: Whether crossfade is on for a queue that does not pin it.
    """
    if record.get("role") in (ProtocolRole.CONTROL, ProtocolRole.VIRTUAL):
        # a protocol that only controls its device, and a group that plays with the method of
        # its leader or members, have no playback method of their own
        return False
    state = queue_state if isinstance(queue_state, dict) else {}
    # the wire fields of the queue sit at the top level of a state cached before they were nested
    queue = state.get("queue", state)
    queue = queue if isinstance(queue, dict) else {}
    if queue.get("overlay_enabled") is True and isinstance(queue.get("overlay_source"), dict):
        return True
    return (
        _crossfade_on(state, crossfade_default)
        and _provider_domain(record) in NON_GAPLESS_PROVIDER_DOMAINS
    )


def _crossfade_on(queue_state: Any, crossfade_default: bool) -> bool:
    """
    Return whether crossfade is on for a queue.

    :param queue_state: The cached state of the queue, if there is one.
    :param crossfade_default: Whether crossfade is on for a queue that does not pin it.
    """
    state = queue_state if isinstance(queue_state, dict) else {}
    override = state.get("crossfade_override")
    return override if isinstance(override, bool) else crossfade_default


def _sync_groups_by_member(protocols: dict[str, Any]) -> dict[str, list[str]]:
    """
    Return the player ids of the stored sync groups, by the player id of each configured member.

    :param protocols: The stored protocol records, by protocol id.
    """
    groups: dict[str, list[str]] = {}
    for record in protocols.values():
        if not isinstance(record, dict) or _provider_domain(record) != SYNC_GROUP_DOMAIN:
            continue
        values = record.get("values")
        members = values.get(CONF_GROUP_MEMBERS) if isinstance(values, dict) else None
        if not isinstance(group_id := record.get("player_id"), str) or not isinstance(
            members, list
        ):
            continue
        for member_id in members:
            if isinstance(member_id, str):
                groups.setdefault(member_id, []).append(group_id)
    return groups


def _provider_domain(record: dict[str, Any]) -> str:
    """Return the domain of the provider of a stored protocol, from its instance id."""
    return str(record.get("provider")).split("--", maxsplit=1)[0]
