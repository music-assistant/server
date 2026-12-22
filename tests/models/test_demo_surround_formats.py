"""The first demo player lists the surround layouts a provider can offer."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from music_assistant_models.enums import ContentType

from music_assistant.providers._demo_player_provider.player import DemoPlayer


def _demo(protocol_id: str) -> Any:
    """Return a demo protocol whose formats follow the sample rates setting."""
    protocol: Any = object.__new__(DemoPlayer)
    protocol._cache = {}
    protocol._protocol_id = protocol_id
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda _key, default=None: default)
    protocol._config = config
    return protocol


def test_the_first_demo_player_lists_surround_on_lossless_codecs() -> None:
    """
    demo_0 offers stereo, quad, 5.1 and 7.1 in WAV and FLAC.

    Four channels sit between stereo and 5.1. MP3 stays stereo. demo_1, the
    next player, stays stereo on every codec.
    """
    surround = _demo("demo_0")
    by_codec = {playable.codec: playable.channels for playable in surround.playable_formats}
    assert by_codec[ContentType.WAV] == (2, 4, 6, 8)
    assert by_codec[ContentType.FLAC] == (2, 4, 6, 8)
    assert by_codec[ContentType.MP3] == (2,)

    stereo = _demo("demo_1")
    assert all(playable.channels == (2,) for playable in stereo.playable_formats)
