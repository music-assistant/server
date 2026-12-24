"""
What a player reads from its protocols, and how it tells a change.

Stateless functions of the Player model (models/player.py), which derives its state with them.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import PlaybackState

from music_assistant.models.player_state import ProtocolSnapshot, reconcile_position_anchor

if TYPE_CHECKING:
    from music_assistant_models.player import Player as PlayerState
    from music_assistant_models.player import PlayerMedia

    from music_assistant.models.player_protocol import PlayerProtocol

_TECHNICAL_NAME_PREFIXES = ("ap_", "cc_", "dlna_", "sq_", "sendspin_", "universal_")


def anchor_moved(
    prev_anchor: tuple[Any, Any] | None,
    new_anchor: tuple[Any, Any] | None,
    prev_playing: bool,
    new_playing: bool,
) -> bool:
    """Return whether a position anchor pair moved significantly since its predecessor."""
    if prev_anchor is None or new_anchor is None:
        return prev_anchor != new_anchor
    prev_position, prev_timestamp = prev_anchor
    new_position, new_timestamp = new_anchor
    if (
        not isinstance(prev_position, int | float)
        or not isinstance(prev_timestamp, int | float)
        or not isinstance(new_position, int | float)
        or not isinstance(new_timestamp, int | float)
    ):
        # incomplete anchor data can not extrapolate: any change counts as moved
        return prev_anchor != new_anchor
    _, _, jumped = reconcile_position_anchor(
        prev_position,
        prev_timestamp,
        new_position,
        new_timestamp,
        prev_playing,
        new_playing,
        time.time(),
    )
    return jumped


def freeze(value: Any) -> Any:
    """Return an immutable snapshot of a (serializable) attribute value."""
    if isinstance(value, dict):
        return tuple(sorted((key, freeze(subvalue)) for key, subvalue in value.items()))
    if isinstance(value, set | frozenset):
        return frozenset(freeze(item) for item in value)
    if isinstance(value, list | tuple):
        return tuple(freeze(item) for item in value)
    return value


def media_fingerprint(fingerprint: dict[str, Any], prefix: str, media: PlayerMedia) -> None:
    """Add the leaf values of a PlayerMedia to a state fingerprint."""
    fingerprint[f"{prefix}.uri"] = media.uri
    fingerprint[f"{prefix}.media_type"] = media.media_type
    fingerprint[f"{prefix}.title"] = media.title
    fingerprint[f"{prefix}.artist"] = media.artist
    fingerprint[f"{prefix}.album"] = media.album
    fingerprint[f"{prefix}.album_artist"] = media.album_artist
    fingerprint[f"{prefix}.image_url"] = media.image_url
    fingerprint[f"{prefix}.duration"] = media.duration
    fingerprint[f"{prefix}.source_id"] = media.source_id
    fingerprint[f"{prefix}.queue_item_id"] = media.queue_item_id
    fingerprint[f"{prefix}.queue_session_id"] = media.queue_session_id
    fingerprint[f"{prefix}.elapsed_time"] = media.elapsed_time
    fingerprint[f"{prefix}.elapsed_time_last_updated"] = media.elapsed_time_last_updated
    # the palette object is carried/reused as-is until the image changes,
    # so object identity suffices to detect a (re)resolved palette
    fingerprint[f"{prefix}.palette"] = id(media.palette) if media.palette is not None else None
    fingerprint[f"{prefix}.custom_data"] = (
        freeze(media.custom_data) if media.custom_data is not None else None
    )


def state_fingerprint(state: PlayerState) -> dict[str, Any]:
    """
    Collect a flat fingerprint of all event-relevant leaf values of a PlayerState.

    Used to detect changes between state calculations without deepcopying the
    previous state graph or recursively diffing dataclasses: the fingerprint
    holds only immutable snapshots, so it stays valid even for values the state
    references live (extra_attributes, device_info).
    """
    fingerprint: dict[str, Any] = {
        "player_id": state.player_id,
        "provider": state.provider,
        "type": state.type,
        "channel_layout": state.channel_layout,
        "name": state.name,
        "available": state.available,
        "playback_state": state.playback_state,
        # NOTE: the player's own elapsed_time/elapsed_time_last_updated are
        # deliberately absent: current_media holds the final calculated position
        # and is the only position that is event-relevant
        "powered": state.powered,
        "volume_level": state.volume_level,
        "volume_muted": state.volume_muted,
        "group_members": tuple(state.group_members),
        "static_group_members": tuple(state.static_group_members),
        "can_group_with": frozenset(state.can_group_with),
        "synced_to": state.synced_to,
        "active_sound_mode": state.active_sound_mode,
        "active_source": state.active_source,
        "active_source_audio": (
            freeze(state.active_source_audio.to_dict())
            if state.active_source_audio is not None
            else None
        ),
        "active_group": state.active_group,
        "enabled": state.enabled,
        "hide_in_ui": state.hide_in_ui,
        "legacy_ids": tuple(state.legacy_ids),
        "last_seen": state.last_seen,
        "unavailable_since": state.unavailable_since,
        "private": state.private,
        "expose_to_ha": state.expose_to_ha,
        "icon": state.icon,
        "group_volume": state.group_volume,
        "group_volume_muted": state.group_volume_muted,
        "power_control": state.power_control,
        "volume_control": state.volume_control,
        "mute_control": state.mute_control,
        "active_output_protocol": state.active_output_protocol,
        "needs_setup": state.needs_setup,
        "setup_reason": state.setup_reason,
        "has_setup_flow": state.has_setup_flow,
        "sleep_timer_expires_at": state.sleep_timer_expires_at,
        "sleep_timer_mode": state.sleep_timer_mode,
        "supported_features": frozenset(state.supported_features),
        "sound_mode_list": tuple((m.id, m.name, m.passive) for m in state.sound_mode_list),
        "options": tuple((o.key, o.value, o.read_only) for o in state.options),
        "source_list": tuple(
            (
                s.id,
                s.name,
                s.passive,
                s.can_play_pause,
                s.can_seek,
                s.can_next_previous,
                s.can_shuffle,
                s.can_repeat,
                s.shuffle_enabled,
                s.repeat_mode,
            )
            for s in state.source_list
        ),
        "output_protocols": tuple(
            (
                o.output_protocol_id,
                o.name,
                o.protocol_domain,
                o.is_native,
                o.priority,
                o.available,
                o.derived_from,
            )
            for o in state.output_protocols
        ),
        # never changed in place: a change comes as a new list of new objects
        "protocols": tuple(state.protocols),
        "device_info.model": state.device_info.model,
        "device_info.manufacturer": state.device_info.manufacturer,
        "device_info.software_version": state.device_info.software_version,
        "device_info.model_id": state.device_info.model_id,
        "device_info.manufacturer_id": state.device_info.manufacturer_id,
        "device_info.identifiers": tuple(sorted(state.device_info.identifiers.items())),
        "current_media": state.current_media is not None,
    }
    for key, value in state.extra_attributes.items():
        if key in ("seq_no", "last_poll"):
            # noisy bookkeeping values, not relevant for the state
            continue
        fingerprint[f"extra_attributes.{key}"] = freeze(value)
    if state.current_media is not None:
        media_fingerprint(fingerprint, "current_media", state.current_media)
    return fingerprint


def is_user_friendly_name(name: str | None) -> bool:
    """Return whether a name looks like a real user-friendly name, not a technical id."""
    if not name or len(name) < 2:
        return False
    name_lower = name.lower().replace(":", "").replace("-", "").replace("_", "")
    # Filter out names that look like MAC addresses (12 hex chars)
    if len(name_lower) == 12 and all(c in "0123456789abcdef" for c in name_lower):
        return False
    # Filter out names that look like UUIDs
    if len(name_lower) >= 32 and all(c in "0123456789abcdef" for c in name_lower[:32]):
        return False
    # Filter out names that start with common player ID prefixes
    return not name.lower().startswith(_TECHNICAL_NAME_PREFIXES)


def protocol_snapshot(
    player_id: str, protocol: PlayerProtocol, synced_to: str | None
) -> ProtocolSnapshot:
    """
    Return what a protocol reports for its player.

    :param player_id: Id of the player the protocol is attached to.
    :param protocol: The protocol.
    :param synced_to: Id of the protocol it reports to be synced to.
    """
    active_source = protocol.active_source
    return ProtocolSnapshot(
        protocol_id=protocol.protocol_id,
        role=protocol.role,
        available=protocol.available,
        available_for_playback=protocol.available_for_playback,
        needs_setup=protocol.needs_setup,
        setup_reason=protocol.setup_reason,
        supported_features=protocol.supported_features,
        playback_state=protocol.playback_state,
        elapsed_time=protocol.elapsed_time,
        elapsed_time_last_updated=protocol.elapsed_time_last_updated,
        # a protocol that plays the queue of its player reports itself as the source
        active_source=player_id if active_source == protocol.protocol_id else active_source,
        source_list=protocol.source_list,
        current_media=protocol.current_media,
        group_members=protocol.group_members,
        synced_to=synced_to,
    )


def absent_protocol_snapshot(player_id: str, setup_reason: str | None) -> ProtocolSnapshot:
    """
    Return what stands in for the own protocol of a player that has none attached.

    :param player_id: Id of the player.
    :param setup_reason: Why the player has no protocol at all, when that is known.
    """
    return ProtocolSnapshot(
        protocol_id=player_id,
        role=None,
        available=False,
        available_for_playback=False,
        needs_setup=False,
        setup_reason=setup_reason,
        supported_features=set(),
        playback_state=PlaybackState.IDLE,
        elapsed_time=None,
        elapsed_time_last_updated=None,
        active_source=None,
        source_list=[],
        current_media=None,
        group_members=[],
        synced_to=None,
    )


def protocol_inputs(protocol: PlayerProtocol, probe_synced_to: bool) -> tuple[Any, ...]:
    """
    Return the values a protocol reports that the state of its player is derived from.

    The playback position anchors are deliberately excluded: they are tracked
    separately with jump detection.

    :param protocol: The protocol.
    :param probe_synced_to: Read which protocol it reports to be synced to.
    """
    current_media = protocol.current_media
    device_info = protocol.device_info
    return (
        protocol.type,
        protocol.channel_layout,
        protocol.private,
        protocol.available,
        protocol.enabled,
        protocol.name,
        protocol.needs_setup,
        protocol.setup_reason,
        protocol.playback_state,
        protocol.powered,
        protocol.volume_level,
        protocol.volume_muted,
        protocol.active_source,
        protocol.active_sound_mode,
        protocol.is_active_session,
        protocol.synced_to if probe_synced_to else None,
        frozenset(protocol.supported_features),
        tuple(protocol.group_members),
        tuple(protocol.static_group_members),
        frozenset(protocol.can_group_with),
        (
            device_info.model,
            device_info.manufacturer,
            device_info.software_version,
            device_info.model_id,
            device_info.manufacturer_id,
            tuple(sorted(device_info.identifiers.items())),
        ),
        tuple(
            (
                s.id,
                s.name,
                s.passive,
                s.can_play_pause,
                s.can_seek,
                s.can_next_previous,
                s.can_shuffle,
                s.can_repeat,
                s.shuffle_enabled,
                s.repeat_mode,
            )
            for s in protocol.source_list
        ),
        # the reported lists themselves: their properties build a new list on each update
        tuple((m.id, m.name, m.passive) for m in protocol._attr_sound_mode_list),
        tuple((o.key, o.value, o.read_only) for o in protocol._attr_options),
        (
            (
                current_media.uri,
                current_media.media_type,
                current_media.title,
                current_media.artist,
                current_media.album,
                current_media.album_artist,
                current_media.image_url,
                current_media.duration,
                current_media.source_id,
                current_media.queue_item_id,
            )
            if current_media is not None
            else None
        ),
        tuple(
            sorted(
                (key, freeze(value))
                for key, value in protocol.extra_attributes.items()
                if key not in ("seq_no", "last_poll")
            )
        ),
    )


def quieter_level(level: int | None, other: int | None) -> int | None:
    """Return the lower of two volume levels, either of which may be unknown."""
    known = [value for value in (level, other) if value is not None]
    return min(known) if known else None


def quieter_mute(muted: bool | None, other: bool | None) -> bool | None:
    """Return muted when either of two mute states is, either of which may be unknown."""
    if True in (muted, other):
        return True
    return muted if muted is not None else other


def position_anchor(
    protocol: PlayerProtocol,
) -> tuple[tuple[Any, Any], tuple[Any, Any] | None, bool]:
    """Return the playback position anchors a protocol reports, and whether it plays."""
    media = protocol.current_media
    return (
        (protocol.elapsed_time, protocol.elapsed_time_last_updated),
        (media.elapsed_time, media.elapsed_time_last_updated) if media is not None else None,
        protocol.playback_state == PlaybackState.PLAYING,
    )
