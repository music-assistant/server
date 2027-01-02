"""Tests for the take-over setting of a music source that plays on one player at a time."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from music_assistant_models.enums import ProviderType

from music_assistant.constants import CONF_TAKE_OVER_PLAYBACK, DEFAULT_PROVIDER_CONFIG_ENTRIES
from music_assistant.controllers.config import ConfigController
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.provider import Provider


class _LimitedProvider(MusicProvider):
    """Music provider whose stream limit a test sets."""

    limit: int | None = 1

    @property
    def max_concurrent_streams(self) -> int | None:
        """Return the stream limit the test set."""
        return self.limit


def _provider(provider_cls: type[Provider], limit: int | None = None) -> Provider:
    """Build a bare provider of the given class and stream limit, without library features."""
    provider = provider_cls.__new__(provider_cls)
    provider.manifest = SimpleNamespace(  # type: ignore[assignment]
        type=ProviderType.MUSIC if issubclass(provider_cls, MusicProvider) else ProviderType.PLAYER,
        domain="spotify",
    )
    provider._supported_features = set()
    if isinstance(provider, _LimitedProvider):
        provider.limit = limit
    return provider


@pytest.mark.parametrize(
    ("provider_cls", "limit", "shown"),
    [
        (_LimitedProvider, 1, True),
        (_LimitedProvider, 3, False),
        (_LimitedProvider, None, False),
        (Provider, None, False),
    ],
    ids=["one-stream", "three-streams", "no-limit", "not-a-music-source"],
)
def test_only_a_music_source_with_one_stream_shows_the_take_over_setting(
    provider_cls: type[Provider], limit: int | None, shown: bool
) -> None:
    """The setting comes right after the server defaults, so it opens the provider's form."""
    controller = ConfigController.__new__(ConfigController)

    entries = controller._wrap_provider_config_entries(_provider(provider_cls, limit), ())

    keys = [entry.key for entry in entries]
    assert (CONF_TAKE_OVER_PLAYBACK in keys) is shown
    if shown:
        assert keys.index(CONF_TAKE_OVER_PLAYBACK) == len(DEFAULT_PROVIDER_CONFIG_ENTRIES)
        entry = entries[keys.index(CONF_TAKE_OVER_PLAYBACK)]
        assert entry.default_value is False
        assert entry.category == "generic"
