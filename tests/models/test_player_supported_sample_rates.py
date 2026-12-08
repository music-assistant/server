"""Tests for ``PlayerProtocol.get_supported_sample_rates`` and ``declares_supported_sample_rates``."""

from __future__ import annotations

from unittest.mock import MagicMock

from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER
from music_assistant_models.enums import ContentType

from music_assistant.constants import CONF_SAMPLE_RATES
from music_assistant.models.player_protocol import PlayableFormat, PlayerProtocol


class _DeclaringPlayer(PlayerProtocol):
    """A player whose playable formats hold the sample rates it plays."""

    formats: list[PlayableFormat]

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the formats of the test."""
        return self.formats

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the formats are what the player plays."""
        return True


def test_get_supported_sample_rates_uses_the_declared_formats() -> None:
    """``get_supported_sample_rates`` returns the pairs of the declared formats."""
    player = _bare_player(
        _DeclaringPlayer,
        formats=[PlayableFormat(ContentType.FLAC, (96000, 192000), (24,))],
        config_value=[f"44100{MULTI_VALUE_SPLITTER}16"],
    )
    assert player.get_supported_sample_rates() == [(96000, 24), (192000, 24)]


def test_get_supported_sample_rates_of_a_player_that_declares_no_formats() -> None:
    """A player that declares its sample rates but has no formats plays 44.1 kHz/16 bit."""
    player = _bare_player(_DeclaringPlayer, formats=[])
    assert player.get_supported_sample_rates() == [(44100, 16)]


def test_get_supported_sample_rates_falls_back_to_config() -> None:
    """A player that does not declare its rates plays the user's CONF_SAMPLE_RATES selection."""
    conf = [
        f"44100{MULTI_VALUE_SPLITTER}16",
        f"48000{MULTI_VALUE_SPLITTER}24",
    ]
    player = _bare_player(PlayerProtocol, config_value=conf)
    assert player.get_supported_sample_rates() == [(44100, 16), (48000, 24)]


def test_get_supported_sample_rates_falls_back_to_default_when_no_config() -> None:
    """Without any config value, the safe default [(44100, 16)] is returned."""
    player = _bare_player(PlayerProtocol, config_value=None)
    assert player.get_supported_sample_rates() == [(44100, 16)]


def test_declares_supported_sample_rates_false_for_default_player() -> None:
    """A player that does not override the property follows the sample rates setting."""
    player = _bare_player(PlayerProtocol)
    assert player.declares_supported_sample_rates is False


def test_declares_supported_sample_rates_true_when_property_overridden() -> None:
    """A subclass that overrides the property declares its rates."""
    player = _bare_player(_DeclaringPlayer, formats=[])
    assert player.declares_supported_sample_rates is True


def _bare_player(
    cls: type[PlayerProtocol],
    *,
    formats: list[PlayableFormat] | None = None,
    config_value: list[str] | None = None,
) -> PlayerProtocol:
    """Construct a protocol instance without invoking the real __init__."""
    # the protocol's __init__ depends on a full provider/mass wiring;
    # for these unit tests we only need the attributes that get_supported_sample_rates reads
    player = object.__new__(cls)
    player._cache = {}
    if isinstance(player, _DeclaringPlayer):
        player.formats = formats or []
    config = MagicMock()
    config.get_value = MagicMock(
        side_effect=lambda key, default=None: config_value if key == CONF_SAMPLE_RATES else default
    )
    player._config = config
    return player
