"""Tests for the playback quality of Snapcast players."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType

from music_assistant.constants import CONF_PLAYBACK_QUALITY, PlaybackQuality
from music_assistant.providers.snapcast.constants import DEFAULT_SNAPCAST_FORMAT
from music_assistant.providers.snapcast.player import SnapCastPlayer
from music_assistant.providers.snapcast.provider import SnapCastProvider

if TYPE_CHECKING:
    from tests.scenarios.harness import Scenario


@pytest.mark.parametrize(
    ("server_codec", "quality"),
    [
        ("flac", PlaybackQuality.LOSSLESS_COMPRESSED),
        ("pcm", PlaybackQuality.LOSSLESS_UNCOMPRESSED),
        ("ogg", PlaybackQuality.COMPRESSED),
        ("opus", PlaybackQuality.COMPRESSED),
    ],
)
def test_the_only_level_is_the_one_of_the_codec_of_the_builtin_server(
    server_codec: str, quality: PlaybackQuality
) -> None:
    """The player offers the level of the Snapserver codec, and that level is its default."""
    player = _player(server_codec)

    assert list(player.playback_quality_codecs) == [quality]
    assert player.default_playback_quality is quality


@pytest.mark.parametrize("stored", [None, "compressed", "lossless_compressed"])
def test_a_stored_level_changes_nothing_about_the_codec_of_the_player(stored: str | None) -> None:
    """The player stays in the codec of the Snapserver, whatever level was stored."""
    assert _player("opus", stored).output_codec == ContentType.OPUS


async def test_the_settings_list_the_other_levels_as_unavailable(scenario: Scenario) -> None:
    """The setting of a Snapcast player offers the level of the Snapserver, the others disabled."""
    provider = await scenario.add_provider("snapcast")
    provider.stream_audio_format = DEFAULT_SNAPCAST_FORMAT  # type: ignore[attr-defined]
    provider.transport_codec = "flac"  # type: ignore[attr-defined]
    snap_client = MagicMock(identifier="amp", friendly_name="Amp", connected=True, group=None)
    snap_client._client = {"host": {"ip": "192.168.1.30", "mac": "b8:27:eb:11:22:33"}}
    protocol = SnapCastPlayer(provider, "ma_amp", snap_client)  # type: ignore[arg-type]
    protocol.setup()
    await scenario.mass.players.register(protocol)
    await scenario.settle()

    entries = await scenario.mass.config._get_protocol_config_entries(protocol)
    entry = next(entry for entry in entries if entry.key == CONF_PLAYBACK_QUALITY)

    assert entry.default_value == PlaybackQuality.LOSSLESS_COMPRESSED.value
    assert {option.value: option.disabled for option in entry.options} == {
        PlaybackQuality.LOSSLESS_UNCOMPRESSED.value: True,
        PlaybackQuality.LOSSLESS_COMPRESSED.value: False,
        PlaybackQuality.COMPRESSED.value: True,
    }


def test_an_external_server_gives_no_playback_quality_setting() -> None:
    """Music Assistant does not know the codec of an external Snapserver: no levels."""
    player = _player(None)

    assert player.playback_quality_codecs == {}
    assert player.default_playback_quality is PlaybackQuality.LOSSLESS_COMPRESSED


@pytest.mark.parametrize(("builtin", "expected"), [(True, "opus"), (False, None)])
def test_the_provider_reports_the_codec_of_its_builtin_server_only(
    builtin: bool, expected: str | None
) -> None:
    """The codec is the setting of the built-in Snapserver, and unknown for an external one."""
    provider = SnapCastProvider.__new__(SnapCastProvider)
    provider._use_builtin_server = builtin
    if builtin:
        provider._snapcast_server_transport_codec = "opus"

    assert provider.transport_codec == expected


def _player(server_codec: str | None, stored: str | None = None) -> SnapCastPlayer:
    """Return a player of a provider whose built-in Snapserver uses the given codec."""
    player = SnapCastPlayer.__new__(SnapCastPlayer)
    player._provider = MagicMock(transport_codec=server_codec)
    config = MagicMock()
    config.get_value = MagicMock(
        side_effect=lambda key, default=None: stored if key == CONF_PLAYBACK_QUALITY else default
    )
    player._config = config
    return player
