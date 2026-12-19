"""Personal waves keep the dashboard titles and start their exact station."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import ProviderFeature
from music_assistant_models.media_items import BrowseFolder

from music_assistant.providers.yandex_music.browse import _BrowseRouter
from music_assistant.providers.yandex_music.provider import YandexMusicProvider

INSTANCE = "yandex_music_instance"


def _provider() -> Mock:
    """Build a provider stub for the personal-waves browse path."""
    provider = Mock(spec=YandexMusicProvider)
    provider.instance_id = INSTANCE
    provider.supported_features = {ProviderFeature.BROWSE}
    provider.mass = Mock()
    provider.mass.metadata = Mock()
    provider.mass.metadata.locale = "en_US"
    provider.client = Mock()
    provider.client.get_wave_stations = AsyncMock(
        return_value=[("genre:rock", "genre", "Rock", None)]
    )
    provider._get_dashboard_stations_cached = AsyncMock()
    provider._browse_waves = YandexMusicProvider._browse_waves.__get__(provider)
    provider._browse_my_waves_stations = YandexMusicProvider._browse_my_waves_stations.__get__(
        provider
    )
    provider._browse_router = _BrowseRouter(provider)
    return provider


@pytest.mark.asyncio
async def test_personal_cards_keep_dashboard_titles() -> None:
    """The dashboard title wins over the generic rotor station name."""
    provider = _provider()
    provider._get_dashboard_stations_cached.return_value = [
        ("genre:rock", "Personal Rock", None),
    ]

    items = await YandexMusicProvider.browse(provider, f"{INSTANCE}://my_waves_hub/personal")

    assert len(items) == 1
    assert isinstance(items[0], BrowseFolder)
    assert items[0].name == "Personal Rock"
    assert items[0].item_id == "genre:rock"
    assert items[0].path == f"{INSTANCE}://my_waves_hub/personal/genre:rock"
    assert items[0].is_playable is True


@pytest.mark.asyncio
async def test_personal_card_starts_its_exact_station() -> None:
    """A personal card must start its own station, never the ordinary My Wave."""
    provider = _provider()
    provider._get_dashboard_stations_cached.return_value = [
        ("genre:rock", "Personal Rock", None),
    ]
    provider._browse_wave_station = AsyncMock(return_value=[])

    await YandexMusicProvider.browse(provider, f"{INSTANCE}://my_waves_hub/personal/genre:rock")

    provider._browse_wave_station.assert_awaited_once()
    assert provider._browse_wave_station.await_args.args[0] == "genre:rock"
