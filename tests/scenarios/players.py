"""The devices and stored player configs that scenarios share with other tests."""

from __future__ import annotations

from typing import Any

from music_assistant_models.enums import IdentifierType

DEN = {IdentifierType.MAC_ADDRESS: "00:11:22:33:44:55", IdentifierType.IP_ADDRESS: "192.168.1.30"}
# what Sendspin reports for a browser or app session today
WEB_PLAYER: dict[str, Any] = {"hidden_by_default": True, "private": True}
# the stored config of a web player as written before the split, where every player was stored
PRE_SPLIT_WEB_PLAYER: dict[str, Any] = {
    "player_id": "sendspin_web_3f2a",
    "provider": "sendspin",
    "player_type": "player",
    "enabled": True,
    "default_name": "Web Browser",
    "values": {"sendspin_static_delay": 120},
}
# the stored config of a protocol-only player as written before the split: a universal player
# config and the configs of its protocols pointing at it
PRE_SPLIT_DEN_TV: dict[str, dict[str, Any]] = {
    "upf3eba71c": {
        "player_id": "upf3eba71c",
        "provider": "universal_player",
        "player_type": "player",
        "enabled": True,
        "name": "Den TV",
        "default_name": "Den",
        "values": {
            "linked_protocol_ids": ["airplay_den", "cast_den"],
            "created_at": 1794243987775090000,
            "device_identifiers": {
                "mac_address": "00:11:22:33:44:55",
                "ip_address": "192.168.1.30",
            },
            "device_info": {"model": "Fake airplay", "manufacturer": "Fake"},
        },
    },
    "airplay_den": {
        "player_id": "airplay_den",
        "provider": "airplay",
        "player_type": "protocol",
        "enabled": True,
        "default_name": "Den",
        "values": {"protocol_parent_id": "upf3eba71c"},
    },
    "cast_den": {
        "player_id": "cast_den",
        "provider": "chromecast",
        "player_type": "protocol",
        "enabled": True,
        "default_name": "Den",
        "values": {"protocol_parent_id": "upf3eba71c"},
    },
}
