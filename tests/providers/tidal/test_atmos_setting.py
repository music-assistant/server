"""Test a change of the Dolby Atmos setting of Tidal on a running server."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from music_assistant.controllers.music.constants import CACHE_CATEGORY_LISTINGS
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    PROVIDER_LOUDNESS_DOMAIN,
)
from music_assistant.controllers.streams.constants import AA_TABLE_ANALYSIS
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.providers.tidal.api_client import TidalAPIClient
from music_assistant.providers.tidal.auth_manager import TidalAuthManager
from music_assistant.providers.tidal.constants import CONF_DOLBY_ATMOS, CONF_DOLBY_ATMOS_APPLIED
from music_assistant.providers.tidal.provider import TidalProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.mass import MusicAssistant


@pytest.fixture
def no_throttling() -> None:
    """Keep the real sleep, which a running server waits on; no request gets to the throttler."""


@pytest.mark.parametrize("with_disabling", [False, True])
async def test_dolby_atmos_change_applies_to_what_is_stored(
    mass: MusicAssistant, with_disabling: bool
) -> None:
    """Turning Dolby Atmos on drops what depends on it, also in a save that disables Tidal."""
    api_get = AsyncMock(return_value={"userId": "12345", "sessionId": "session_123"})
    with (
        patch.object(TidalAuthManager, "initialize", AsyncMock(return_value=True)),
        patch.object(TidalAuthManager, "update_user_info", AsyncMock()),
        patch.object(TidalAPIClient, "get", api_get),
        patch.object(TidalAPIClient, "_request", AsyncMock(side_effect=AssertionError)),
        patch.object(mass.music, "schedule_provider_sync", AsyncMock()),
    ):
        config = await mass.config._create_provider_instance(
            "tidal",
            {},
            setup_data=mass.config._encrypt_values(
                {"auth_token": "access", "refresh_token": "refresh"}
            ),
        )
        instance_id = config.instance_id
        first = mass.get_provider(instance_id)
        assert isinstance(first, TidalProvider)
        assert first.dolby_atmos_enabled is False
        artist = "library://artist/1"
        await mass.cache.set("get_album.1", "value", provider=instance_id)
        await mass.cache.set(
            "artist_albums", "value", category=CACHE_CATEGORY_LISTINGS, provider=artist
        )
        analysis = mass.streams.audio_analysis
        await analysis.set_track_loudness("1", instance_id, -9.0)
        await analysis.set_audio_analysis(
            "1", instance_id, LOUDNESS_ANALYSIS_DOMAIN, AudioAnalysisData(loudness_integrated=-17.0)
        )

        async def _loudness_domains() -> set[str]:
            rows = await analysis.database.get_rows(AA_TABLE_ANALYSIS, {"item_id": "1"})
            return {row["aa_provider_domain"] for row in rows}

        assert await _loudness_domains() == {PROVIDER_LOUDNESS_DOMAIN, LOUDNESS_ANALYSIS_DOMAIN}

        async def _save(values: dict[str, ConfigValueType]) -> None:
            await mass.config.save_provider_config("tidal", values, instance_id)

        if with_disabling:
            # a disabled provider has no options to change, so both change in one save
            await _save({"enabled": False, CONF_DOLBY_ATMOS: True})
            assert mass.get_provider(instance_id) is None
            await _save({"enabled": True})
        else:
            await _save({CONF_DOLBY_ATMOS: True})
            # what runs until the reload goes on storing what the old setting gives
            assert first.dolby_atmos_enabled is False
            async with asyncio.timeout(10):
                while mass.get_provider(instance_id) in (first, None):
                    await asyncio.sleep(0.05)

        restarted = mass.get_provider(instance_id)
        assert isinstance(restarted, TidalProvider)
        assert restarted.dolby_atmos_enabled is True
        assert await mass.cache.get("get_album.1", provider=instance_id) is None
        kept = await mass.cache.get(
            "artist_albums", category=CACHE_CATEGORY_LISTINGS, provider=artist
        )
        assert kept is None
        # Tidal supplies its loudness again, what the server measured stays
        assert await _loudness_domains() == {LOUDNESS_ANALYSIS_DOMAIN}
        assert restarted.get_setup_value(CONF_DOLBY_ATMOS_APPLIED) is True
        await mass.unload_provider(instance_id)
