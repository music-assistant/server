"""The live source handling of the players controller, for tests of a calibration session."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import AudioSource, ProviderMapping

from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession
from music_assistant.helpers.uri import parse_uri

CALIBRATION_TRACK_ID = "__calibration__"


def make_calibration_track(provider_instance_id: str = "sendspin") -> AudioSource:
    """
    Return an AudioSource that stands in for the calibration track.

    :param provider_instance_id: Instance id of the provider that offers it.
    """
    return AudioSource(
        item_id=CALIBRATION_TRACK_ID,
        provider=provider_instance_id,
        name="Calibration",
        provider_mappings={
            ProviderMapping(
                item_id=CALIBRATION_TRACK_ID,
                provider_domain="sendspin",
                provider_instance=provider_instance_id,
            )
        },
    )


def stub_live_sources(mass: MagicMock) -> dict[str, AudioSourceSession]:
    """
    Let a stub MusicAssistant hold a live source on a player the way the players controller does.

    A live source is selected on a player by its uri and held there as an audio source
    session, until it is deselected. Nothing of it goes through a queue, so the queue
    controller of the stub is taken away.

    :param mass: The stub MusicAssistant to set up.
    :return: The audio source session per player id, as the stub keeps them.
    """
    sessions: dict[str, AudioSourceSession] = {}

    async def _select_source(player_id: str, source_uri: str) -> None:
        media_type, provider_instance_id, item_id = await parse_uri(source_uri)
        assert media_type == MediaType.AUDIO_SOURCE
        source = make_calibration_track(provider_instance_id)
        assert source.item_id == item_id
        sessions[player_id] = AudioSourceSession(
            player_id=player_id, source=source, provider_instance_id=provider_instance_id
        )

    async def _deselect_source(player_id: str) -> None:
        sessions.pop(player_id, None)

    mass.players.select_source = AsyncMock(side_effect=_select_source)
    mass.players.deselect_source = AsyncMock(side_effect=_deselect_source)
    mass.players.audio_sources.get = MagicMock(side_effect=sessions.get)
    del mass.player_queues
    return sessions
