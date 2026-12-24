"""Tests for the voice command that starts the skill on an Echo, per Alexa language."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.config_entries import PlayerConfig
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.alexa import AlexaPlayer
from tests.common import MockProvider

PLAYER_ID = "Kitchen Echo"


@pytest.fixture
def make_player() -> Iterator[Any]:
    """Return a factory for an AlexaPlayer set to an Alexa language, with its Alexa API mock."""
    patches: list[Any] = []

    def _make(language: str) -> tuple[AlexaPlayer, MagicMock]:
        provider = cast("Any", MockProvider("alexa", instance_id="alexa--1"))
        provider.mass.config.get_base_protocol_config.return_value = PlayerConfig(
            values={}, provider="alexa--1", player_id=PLAYER_ID, default_name=PLAYER_ID
        )
        provider.mass.streams.resolve_stream_url = AsyncMock(return_value="http://ma/flow/1.mp3")
        provider.config = MagicMock()
        provider.config.get_value.return_value = language
        player = AlexaPlayer(provider, PLAYER_ID, MagicMock())
        alexa_api = MagicMock(run_custom=AsyncMock())
        for item in (
            patch.object(player, "update_state"),
            patch.object(AlexaPlayer, "api", new_callable=PropertyMock, return_value=alexa_api),
            patch(
                "music_assistant.providers.alexa.api_request",
                AsyncMock(return_value='{"status": "ok"}'),
            ),
        ):
            item.start()
            patches.append(item)
        return player, alexa_api

    yield _make
    for item in reversed(patches):
        item.stop()


async def test_french_asks_the_skill_to_start(make_player: Any) -> None:
    """In French the command names an action, so Alexa opens the skill instead of a music service."""
    player, alexa_api = make_player("fr-FR")
    await player.play_media(PlayerMedia(uri="x", title="t"))
    alexa_api.run_custom.assert_awaited_once_with("demande à music assistant de démarrer")


async def test_spanish_opens_the_skill(make_player: Any) -> None:
    """In Spanish the command opens the skill, as Alexa refuses the typed request to play audio."""
    player, alexa_api = make_player("es-ES")
    await player.play_media(PlayerMedia(uri="x", title="t"))
    alexa_api.run_custom.assert_awaited_once_with("abre music assistant")


async def test_english_command_is_unchanged(make_player: Any) -> None:
    """Other languages keep their command."""
    player, alexa_api = make_player("en-US")
    await player.play_media(PlayerMedia(uri="x", title="t"))
    alexa_api.run_custom.assert_awaited_once_with("ask music assistant to play audio")
