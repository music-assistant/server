"""
One-shot step that keeps the continuous stream for the users of crossfade and the audio overlay.

A player that takes its next track ahead of time but does not play gapless switched to one
continuous stream by itself while its queue had crossfade on, and every player did while its
queue had the audio overlay on. Both now follow the playback method of the player. This stores
the continuous stream as the playback method of those players once, so they keep playing as
they did. A player that is offline at the upgrade is covered as well: only stored data is read.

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
    CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED,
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
        changed = 0
        for protocol_id, record in list(protocols.items() if isinstance(protocols, dict) else []):
            if not isinstance(record, dict) or not isinstance(
                player_id := record.get("player_id"), str
            ):
                continue
            if not _plays_continuous_stream(record, queue_states.get(player_id), crossfade_default):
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


def _plays_continuous_stream(
    record: dict[str, Any], queue_state: Any, crossfade_default: bool
) -> bool:
    """
    Return whether a stored protocol played the queue of its player as one continuous stream.

    :param record: The stored record of the protocol.
    :param queue_state: The cached state of the queue of its player, if there is one.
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
    override = state.get("crossfade_override")
    crossfade = override if isinstance(override, bool) else crossfade_default
    domain = str(record.get("provider")).split("--", maxsplit=1)[0]
    return crossfade and domain in NON_GAPLESS_PROVIDER_DOMAINS
