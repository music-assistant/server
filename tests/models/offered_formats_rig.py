"""The protocol builder and sample rate options that tests of offered formats share."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER

from music_assistant.constants import CONF_ENTRY_SAMPLE_RATES, CONF_SAMPLE_RATES

if TYPE_CHECKING:
    from music_assistant.models.player_protocol import PlayerProtocol

# every pair the sample rates setting offers
EVERY_OPTION = [
    (int(rate), int(depth))
    for rate, depth in (
        str(option.value).split(MULTI_VALUE_SPLITTER, 1)
        for option in CONF_ENTRY_SAMPLE_RATES.options
    )
]


def protocol_with_config(
    protocol_class: type[PlayerProtocol],
    state: dict[str, Any],
    selection: list[tuple[int, int]] | None = None,
    values: dict[str, Any] | None = None,
) -> Any:
    """
    Return a protocol of the given class with the given state and stored settings.

    :param protocol_class: The protocol class to create.
    :param state: Attributes the formats of the protocol depend on.
    :param selection: The pairs stored in the sample rates setting.
    :param values: Other stored settings.
    """
    # the protocol's __init__ depends on a full provider/mass wiring; the formats only read
    # the config and the given state
    protocol = object.__new__(protocol_class)
    protocol._cache = {}
    for name, value in state.items():
        setattr(protocol, name, value)
    store_protocol_config(protocol, selection, values)
    return protocol


def store_protocol_config(
    protocol: PlayerProtocol,
    selection: list[tuple[int, int]] | None,
    values: dict[str, Any] | None = None,
) -> None:
    """
    Give a protocol a config with the given sample rates selection and other settings.

    :param protocol: The protocol.
    :param selection: The pairs stored in the sample rates setting.
    :param values: Other stored settings.
    """
    stored: dict[str, Any] = {**(values or {})}
    if selection is not None:
        stored[CONF_SAMPLE_RATES] = [
            f"{sample_rate}{MULTI_VALUE_SPLITTER}{bit_depth}"
            for sample_rate, bit_depth in selection
        ]
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda key, default=None: stored.get(key, default))
    protocol._config = config
    protocol._cache = {}
