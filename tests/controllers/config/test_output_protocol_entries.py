"""Unit tests for the output protocol config entries a player renders."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, PlayerFeature, ProtocolRole
from music_assistant_models.player import OutputProtocol

from music_assistant import constants as _constants
from music_assistant.constants import (
    CONF_ENABLED,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYER_PROTOCOLS,
    CONF_PREFERRED_OUTPUT_PROTOCOL,
    CONF_PROTOCOL_EXPERIMENTAL_NOTE,
    CONF_PROTOCOL_KEY_SPLITTER,
)
from music_assistant.mass import MusicAssistant
from tests.common import use_player_registry

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueOption

# the common strings live next to the constants module, so this path holds from anywhere
_STRINGS_PATH = Path(_constants.__file__).resolve().parent / "strings.json"

_AIRPLAY_ID = "airplay_aabbccddeeff"
_DLNA_ID = "dlna_aabbccddeeff"
_DLNA_PREFIX = f"{_DLNA_ID}{CONF_PROTOCOL_KEY_SPLITTER}"
# a player that was first seen after the split, and the id of its own protocol
_PLAYER_ID = "pl0123456789ab"
_OWN_ID = "soundtouch_aabbccddeeff"


def _make_output_protocol(
    output_protocol_id: str, domain: str, priority: int, *, available: bool
) -> OutputProtocol:
    """Return an output protocol entry for an audio protocol of a player."""
    return OutputProtocol(
        output_protocol_id=output_protocol_id,
        name=domain.title(),
        protocol_domain=domain,
        priority=priority,
        available=available,
    )


def _make_protocol(*, available: bool, needs_setup: bool) -> MagicMock:
    """Return a protocol mock in the given availability/setup state."""
    protocol = MagicMock()
    protocol.available = available
    protocol.needs_setup = needs_setup
    protocol.available_for_playback = available and not needs_setup
    return protocol


def _make_player(
    protocols: list[OutputProtocol], attached: dict[str, MagicMock] | None = None
) -> MagicMock:
    """
    Return a mock player without an own protocol that lists the given outputs.

    :param protocols: The outputs the player lists.
    :param attached: The attached audio protocols of the player, by their id.
    """
    player = MagicMock()
    player.output_protocols = protocols
    player.own_protocol = None
    player.attached_protocols = attached or {}
    return player


def _make_provider_manifest(domain: str) -> MagicMock:
    """Return a provider manifest mock named after its domain."""
    manifest = MagicMock()
    manifest.name = domain.title()
    return manifest


async def _preferred_output_entry(
    mass: MusicAssistant,
    protocols: list[OutputProtocol],
    protocol_player: MagicMock | None = None,
) -> ConfigEntry:
    """Build the preferred-output-protocol entry for a player with the given outputs."""
    player = _make_player(protocols, {_AIRPLAY_ID: protocol_player} if protocol_player else None)
    use_player_registry(mass)
    # the entries name each protocol after its provider, which mass_minimal does not load
    with patch.object(mass, "get_provider_manifest", side_effect=_make_provider_manifest):
        entries = await mass.config._create_output_protocol_config_entries(player)
    return next(entry for entry in entries if entry.key == CONF_PREFERRED_OUTPUT_PROTOCOL)


async def _protocol_block_entries(
    mass: MusicAssistant, protocol_entries: list[ConfigEntry]
) -> dict[str, ConfigEntry]:
    """
    Build the config block a player renders for a single (non-native) output protocol.

    :param mass: the MusicAssistant instance to build the entries with.
    :param protocol_entries: the config entries the protocol reports.
    """
    protocol = _make_protocol(available=True, needs_setup=False)
    protocol.translation_owner = "dlna"
    player = _make_player(
        [_make_output_protocol(_DLNA_ID, "dlna", 50, available=True)], {_DLNA_ID: protocol}
    )
    use_player_registry(mass)
    with (
        patch.object(mass, "get_provider_manifest", side_effect=_make_provider_manifest),
        # the block is only built for a protocol whose provider is loaded
        patch.object(mass, "get_provider", return_value=MagicMock()),
        patch.object(mass.config, "_get_protocol_config_entries", return_value=protocol_entries),
    ):
        entries = await mass.config._create_output_protocol_config_entries(player)
    return {entry.key: entry for entry in entries}


async def _control_only_player_entries(
    mass: MusicAssistant,
    own_entries: list[ConfigEntry],
    protocol_entries: list[ConfigEntry],
) -> dict[str, ConfigEntry]:
    """
    Build the full config surface of a control-only player, the way the api renders it.

    :param mass: the MusicAssistant instance to build the entries with.
    :param own_entries: the config entries its control-only protocol reports.
    :param protocol_entries: the config entries its DLNA protocol reports.
    """
    # no native output: this player only controls, playback goes through its DLNA protocol
    player, _ = attach_on_config(
        mass,
        "soundtouch",
        _OWN_ID,
        "Kitchen",
        player_id=_PLAYER_ID,
        features={PlayerFeature.VOLUME_SET, PlayerFeature.POWER},
    )
    attach_on_config(
        mass,
        "dlna",
        _DLNA_ID,
        "Kitchen",
        role=ProtocolRole.AUDIO,
        player=player,
        features={PlayerFeature.VOLUME_SET, PlayerFeature.PLAY_MEDIA},
    )
    entries_by_protocol = {_OWN_ID: own_entries, _DLNA_ID: protocol_entries}
    with patch.object(
        mass.config,
        "_get_protocol_config_entries",
        side_effect=lambda protocol: entries_by_protocol[protocol.protocol_id],
    ):
        entries = await mass.config.get_player_config_entries(_PLAYER_ID)
    return {entry.key: entry for entry in entries}


def _option(entry: ConfigEntry, value: str) -> ConfigValueOption:
    """Return the entry's option for the given value."""
    return next(option for option in entry.options if option.value == value)


def _assert_disabled_with_reason(option: ConfigValueOption, reason: str) -> None:
    """Assert the option is disabled for the given reason, and that the reason has a string."""
    assert option.disabled is True
    assert option.translation_key == reason
    # the reason is only rendered when it is authored, so guard against drift
    strings = json.loads(_STRINGS_PATH.read_text(encoding="utf-8"))
    assert reason in strings["config_entries"][CONF_PREFERRED_OUTPUT_PROTOCOL]["disabled_reasons"]


async def test_output_that_needs_setup_is_offered_disabled(mass_minimal: MusicAssistant) -> None:
    """An output awaiting setup stays listed, disabled, and says why."""
    entry = await _preferred_output_entry(
        mass_minimal,
        [
            _make_output_protocol(_AIRPLAY_ID, "airplay", 10, available=False),
            _make_output_protocol(_DLNA_ID, "dlna", 50, available=True),
        ],
        _make_protocol(available=True, needs_setup=True),
    )
    _assert_disabled_with_reason(_option(entry, _AIRPLAY_ID), "needs_setup")
    assert _option(entry, _DLNA_ID).disabled is False


async def test_offline_output_reports_unavailable(mass_minimal: MusicAssistant) -> None:
    """An output that is not attached reads as unavailable rather than needing setup."""
    entry = await _preferred_output_entry(
        mass_minimal,
        [_make_output_protocol(_AIRPLAY_ID, "airplay", 10, available=False)],
        None,
    )
    _assert_disabled_with_reason(_option(entry, _AIRPLAY_ID), "unavailable")


async def test_output_turned_off_reports_turned_off(mass_minimal: MusicAssistant) -> None:
    """An output the user turned off says so, so the enable toggle below makes sense."""
    mass_minimal.config.set(f"{CONF_PLAYER_PROTOCOLS}/{_AIRPLAY_ID}/{CONF_ENABLED}", False)
    entry = await _preferred_output_entry(
        mass_minimal,
        [_make_output_protocol(_AIRPLAY_ID, "airplay", 10, available=False)],
        _make_protocol(available=True, needs_setup=True),
    )
    _assert_disabled_with_reason(_option(entry, _AIRPLAY_ID), "turned_off")


async def test_default_is_never_a_disabled_option(mass_minimal: MusicAssistant) -> None:
    """A native output that can not be used must not become the entry's default."""
    entry = await _preferred_output_entry(
        mass_minimal,
        [
            OutputProtocol(
                output_protocol_id="native",
                name="Sonos",
                protocol_domain="sonos",
                priority=0,
                available=False,
                is_native=True,
            ),
            _make_output_protocol(_DLNA_ID, "dlna", 50, available=True),
        ],
    )
    assert entry.default_value == "auto"
    assert _option(entry, entry.default_value).disabled is False


async def test_protocol_entry_keeps_dependency_on_its_own_sibling(
    mass_minimal: MusicAssistant,
) -> None:
    """An entry gated on a sibling stays gated on it after being copied into the block."""
    entries = await _protocol_block_entries(
        mass_minimal,
        [
            ConfigEntry(key="display", type=ConfigEntryType.BOOLEAN, default_value=False),
            ConfigEntry(
                key="visualization",
                type=ConfigEntryType.STRING,
                default_value="none",
                depends_on="display",
                depends_on_value=True,
            ),
        ],
    )
    visualization = entries[f"{_DLNA_PREFIX}visualization"]
    assert visualization.depends_on == f"{_DLNA_PREFIX}display"
    # an entry pointing at a key that is not in the block reads as unmet, so it would hide
    assert visualization.depends_on in entries
    assert visualization.depends_on_value is True


async def test_protocol_entry_without_dependency_follows_the_protocol_toggle(
    mass_minimal: MusicAssistant,
) -> None:
    """An entry with no dependency of its own is gated on the protocol's enable toggle."""
    entries = await _protocol_block_entries(
        mass_minimal,
        [ConfigEntry(key="buffer_depth", type=ConfigEntryType.INTEGER, default_value=5)],
    )
    enabled_key = f"{_DLNA_PREFIX}{CONF_ENABLED}"
    assert entries[f"{_DLNA_PREFIX}buffer_depth"].depends_on == enabled_key
    assert enabled_key in entries


async def test_unresolvable_dependency_drops_its_value_condition(
    mass_minimal: MusicAssistant,
) -> None:
    """An entry whose dependency is absent falls back without carrying its condition over."""
    entries = await _protocol_block_entries(
        mass_minimal,
        [
            ConfigEntry(
                key="enable_icy_metadata",
                type=ConfigEntryType.STRING,
                default_value="disabled",
                depends_on=CONF_PLAYBACK_METHOD,
                depends_on_value="continuous",
            )
        ],
    )
    entry = entries[f"{_DLNA_PREFIX}enable_icy_metadata"]
    assert entry.depends_on == f"{_DLNA_PREFIX}{CONF_ENABLED}"
    # the condition was written for the playback method; against the toggle it never holds
    assert entry.depends_on_value is None


async def test_protocol_entry_keeps_inverted_dependency_on_its_own_sibling(
    mass_minimal: MusicAssistant,
) -> None:
    """An entry that holds unless a sibling has a value keeps that condition in a block."""
    inverted = ConfigEntry(
        key="only_without_a_continuous_stream",
        type=ConfigEntryType.BOOLEAN,
        default_value=True,
        depends_on=CONF_PLAYBACK_METHOD,
        depends_on_value_not="continuous",
    )
    entries = await _protocol_block_entries(
        mass_minimal,
        [
            ConfigEntry(
                key=CONF_PLAYBACK_METHOD, type=ConfigEntryType.STRING, default_value="player_queue"
            ),
            inverted,
        ],
    )
    entry = entries[f"{_DLNA_PREFIX}only_without_a_continuous_stream"]
    assert entry.depends_on == f"{_DLNA_PREFIX}{CONF_PLAYBACK_METHOD}"
    assert entry.depends_on in entries
    assert entry.depends_on_value_not == "continuous"
    # shared entry constants are reused across players, so the block must not mutate them
    assert (inverted.key, inverted.depends_on) == (
        "only_without_a_continuous_stream",
        CONF_PLAYBACK_METHOD,
    )


async def test_protocol_dependency_never_binds_to_the_players_own_setting(
    mass_minimal: MusicAssistant,
) -> None:
    """A copied entry follows the protocol's own setting, not the player's same-named one."""
    entries = await _control_only_player_entries(
        mass_minimal,
        [
            ConfigEntry(
                key=CONF_PLAYBACK_METHOD, type=ConfigEntryType.STRING, default_value="continuous"
            )
        ],
        [
            ConfigEntry(
                key=CONF_PLAYBACK_METHOD, type=ConfigEntryType.STRING, default_value="player_queue"
            ),
            ConfigEntry(
                key="enable_icy_metadata",
                type=ConfigEntryType.STRING,
                default_value="disabled",
                depends_on=CONF_PLAYBACK_METHOD,
                depends_on_value="continuous",
            ),
        ],
    )
    icy_metadata = entries[f"{_DLNA_PREFIX}enable_icy_metadata"]
    assert icy_metadata.depends_on == f"{_DLNA_PREFIX}{CONF_PLAYBACK_METHOD}"
    assert icy_metadata.depends_on_value == "continuous"
    # both settings are rendered side by side on this player, so a bare key would have
    # gated the protocol's entry on the player's own playback method instead of the protocol's
    assert entries[f"{_DLNA_PREFIX}{CONF_PLAYBACK_METHOD}"].default_value == "player_queue"
    assert entries[CONF_PLAYBACK_METHOD].default_value == "continuous"


async def _preferred_entry_with_default_domain(
    mass: MusicAssistant,
    protocols: list[OutputProtocol],
    default_domain: str | None,
) -> ConfigEntry:
    """Build the preferred-output entry for a player that declares a default protocol domain."""
    player = _make_player(protocols)
    player.default_output_protocol_domain = default_domain
    use_player_registry(mass)
    with patch.object(mass, "get_provider_manifest", side_effect=_make_provider_manifest):
        entries = await mass.config._create_output_protocol_config_entries(player)
    return next(entry for entry in entries if entry.key == CONF_PREFERRED_OUTPUT_PROTOCOL)


async def test_default_domain_available_stays_auto(
    mass_minimal: MusicAssistant,
) -> None:
    """A no-native player defaults to auto even when its default-domain output is available."""
    entry = await _preferred_entry_with_default_domain(
        mass_minimal,
        [
            _make_output_protocol(_DLNA_ID, "dlna", 50, available=True),
            _make_output_protocol(_AIRPLAY_ID, "airplay", 10, available=True),
        ],
        default_domain="dlna",
    )
    # The stored default must not depend on which audio protocols happen to be available;
    # runtime selection applies the default domain, but the persisted entry stays "auto".
    assert entry.default_value == "auto"
    # auto and both protocols remain selectable so the user can still override
    assert {option.value for option in entry.options} >= {"auto", _DLNA_ID, _AIRPLAY_ID}


async def test_default_domain_unavailable_stays_auto(mass_minimal: MusicAssistant) -> None:
    """A no-native player defaults to auto even when its default-domain output is unavailable."""
    entry = await _preferred_entry_with_default_domain(
        mass_minimal,
        [
            _make_output_protocol(_DLNA_ID, "dlna", 50, available=False),
            _make_output_protocol(_AIRPLAY_ID, "airplay", 10, available=True),
        ],
        default_domain="dlna",
    )
    assert entry.default_value == "auto"


async def test_default_domain_absent_stays_auto(mass_minimal: MusicAssistant) -> None:
    """A player whose default domain is not among its outputs falls back to auto."""
    entry = await _preferred_entry_with_default_domain(
        mass_minimal,
        [_make_output_protocol(_AIRPLAY_ID, "airplay", 10, available=True)],
        default_domain="dlna",
    )
    assert entry.default_value == "auto"


async def test_no_default_domain_stays_auto(mass_minimal: MusicAssistant) -> None:
    """Without a declared default domain, a player with no native output defaults to auto."""
    entry = await _preferred_entry_with_default_domain(
        mass_minimal,
        [_make_output_protocol(_DLNA_ID, "dlna", 50, available=True)],
        default_domain=None,
    )
    assert entry.default_value == "auto"


async def test_available_native_ignores_default_domain(mass_minimal: MusicAssistant) -> None:
    """An available native output still wins over a declared default protocol domain."""
    native = OutputProtocol(
        output_protocol_id="native_x",
        name="Native",
        protocol_domain="soundtouch",
        is_native=True,
        priority=1,
        available=True,
    )
    entry = await _preferred_entry_with_default_domain(
        mass_minimal,
        [native, _make_output_protocol(_DLNA_ID, "dlna", 50, available=True)],
        default_domain="dlna",
    )
    assert entry.default_value == "native"


async def test_experimental_output_defaults_to_off_with_a_warning(
    mass_minimal: MusicAssistant,
) -> None:
    """An output its provider flagged as experimental is opt-in and says why."""
    mass_minimal.config.set(
        f"{CONF_PLAYER_PROTOCOLS}/{_DLNA_ID}/values/{CONF_PROTOCOL_EXPERIMENTAL_NOTE}",
        "sendspin_cast_experimental",
    )
    entries = await _protocol_block_entries(mass_minimal, [])
    enabled = entries[f"{_DLNA_PREFIX}{CONF_ENABLED}"]
    assert enabled.default_value is False
    assert enabled.translation_key == "protocol_enable_experimental"
    # the label is only rendered when it is authored, so guard against drift
    strings = json.loads(_STRINGS_PATH.read_text(encoding="utf-8"))
    assert "protocol_enable_experimental" in strings["config_entries"]
    warning = entries[f"{_DLNA_PREFIX}sendspin_cast_experimental"]
    assert warning.type is ConfigEntryType.ALERT
    # the note is owned by the protocol's provider, not by the player rendering it
    assert warning.translation_owner == "provider.dlna"
    assert warning.translation_key == "sendspin_cast_experimental"
    # the warning explains why the toggle is off, so it must not be hidden behind it
    assert warning.depends_on is None


async def test_warning_of_a_switched_off_output_still_resolves(
    mass_minimal: MusicAssistant,
) -> None:
    """A note on an output that is not attached resolves against the provider of its config."""
    use_player_registry(mass_minimal)
    mass_minimal.config.set(
        f"{CONF_PLAYER_PROTOCOLS}/{_DLNA_ID}",
        {"protocol_id": _DLNA_ID, "provider": "sendspin--abc123", "enabled": False},
    )
    mass_minimal.config.set(
        f"{CONF_PLAYER_PROTOCOLS}/{_DLNA_ID}/values/{CONF_PROTOCOL_EXPERIMENTAL_NOTE}",
        "sendspin_cast_experimental",
    )
    # the config parse stamps every entry with the player's own owner, so an output with
    # no attached protocol to ask must fall back to the provider in its stored config
    assert mass_minimal.config._stored_protocol_translation_owner(_DLNA_ID) == "provider.sendspin"


async def test_note_of_an_unknown_output_has_no_owner(mass_minimal: MusicAssistant) -> None:
    """An output without a stored config resolves to no owner rather than a wrong one."""
    use_player_registry(mass_minimal)
    assert mass_minimal.config._stored_protocol_translation_owner("nope_1234") is None


async def test_plain_output_keeps_its_default_and_label(mass_minimal: MusicAssistant) -> None:
    """An output without the flag is unchanged: on by default, no warning."""
    entries = await _protocol_block_entries(mass_minimal, [])
    enabled = entries[f"{_DLNA_PREFIX}{CONF_ENABLED}"]
    assert enabled.default_value is True
    assert enabled.translation_key == "protocol_enable"
    assert not [key for key in entries if "experimental" in key]
