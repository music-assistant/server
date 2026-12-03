"""Tests for the playback method entry the config controller gives a protocol."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import PlayerFeature, PlayerType
from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.constants import (
    CONF_ENABLE_ICY_METADATA,
    CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    PlaybackMethod,
)
from music_assistant.providers.sync_group.constants import SGP_PREFIX
from music_assistant.providers.universal_group.constants import UGP_PREFIX
from scripts.build_translations import build_translations_source
from tests.common import MockProtocol

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.mass import MusicAssistant

# PLAY_MEDIA is required for the audio/protocol config entries to be emitted.
QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
NO_QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA}


class _TrackByTrackProtocol(MockProtocol):
    """A protocol that plays each track on its own without being handed the next one."""

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return track by track and the continuous stream."""
        return {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return track by track."""
        return PlaybackMethod.TRACK_BY_TRACK


async def _protocol_entries(
    mass: MusicAssistant,
    features: set[PlayerFeature],
    *,
    domain: str = "dlna",
    protocol_id: str = "proto_1",
    player_type: PlayerType = PlayerType.PLAYER,
    protocol_class: type[MockProtocol] = MockProtocol,
) -> list[ConfigEntry]:
    """
    Return the config entries of a new protocol.

    :param mass: A server with a real config controller.
    :param features: The features the protocol reports.
    :param domain: The domain of the protocol's provider.
    :param protocol_id: The id of the protocol.
    :param player_type: The type of player the protocol reports.
    :param protocol_class: The class of the protocol.
    """
    _, protocol = attach_on_config(
        mass,
        domain,
        protocol_id,
        features=set(features),
        player_type=player_type,
        protocol_class=protocol_class,
    )
    return await mass.config._get_protocol_config_entries(protocol)


def _entry(entries: list[ConfigEntry], key: str) -> ConfigEntry | None:
    """Return the entry with the given key, if there is one."""
    return next((entry for entry in entries if entry.key == key), None)


@pytest.mark.parametrize(
    ("features", "protocol_class", "options", "default"),
    [
        (
            QUEUE_FEATURES,
            MockProtocol,
            [("track_by_track", True), ("player_queue", False), ("continuous", False)],
            "player_queue",
        ),
        (
            NO_QUEUE_FEATURES,
            MockProtocol,
            [("track_by_track", True), ("player_queue", True), ("continuous", False)],
            "continuous",
        ),
        (
            NO_QUEUE_FEATURES,
            _TrackByTrackProtocol,
            [("track_by_track", False), ("player_queue", True), ("continuous", False)],
            "track_by_track",
        ),
    ],
    ids=["takes_a_next_track", "takes_no_next_track", "plays_track_by_track"],
)
async def test_entry_lists_every_method_with_the_protocol_default(
    mass_minimal: MusicAssistant,
    features: set[PlayerFeature],
    protocol_class: type[MockProtocol],
    options: list[tuple[str, bool]],
    default: str,
) -> None:
    """Every method is listed, the ones the protocol cannot do disabled."""
    entry = _entry(
        await _protocol_entries(mass_minimal, features, protocol_class=protocol_class),
        CONF_PLAYBACK_METHOD,
    )

    assert entry is not None
    assert [(option.value, option.disabled) for option in entry.options] == options
    assert entry.default_value == default
    assert entry.advanced is False
    assert entry.hidden is False
    assert entry.requires_reload is True
    assert entry.category == "protocol_generic"


@pytest.mark.parametrize("domain", ["airplay", "snapcast", "sendspin"])
async def test_entry_is_offered_to_a_non_http_protocol(
    mass_minimal: MusicAssistant, domain: str
) -> None:
    """The entry does not depend on the protocol streaming over HTTP."""
    entry = _entry(
        await _protocol_entries(mass_minimal, NO_QUEUE_FEATURES, domain=domain),
        CONF_PLAYBACK_METHOD,
    )

    assert entry is not None
    assert entry.default_value == "continuous"


@pytest.mark.parametrize(
    ("domain", "protocol_id"),
    [("sync_group", f"{SGP_PREFIX}abc"), ("universal_group", f"{UGP_PREFIX}abc")],
)
async def test_no_entry_for_a_sync_group_or_universal_group(
    mass_minimal: MusicAssistant, domain: str, protocol_id: str
) -> None:
    """A group of Music Assistant has no playback method or crossfade setting of its own."""
    entries = await _protocol_entries(
        mass_minimal,
        {*QUEUE_FEATURES, PlayerFeature.GAPLESS_PLAYBACK},
        domain=domain,
        protocol_id=protocol_id,
        player_type=PlayerType.GROUP,
    )

    assert _entry(entries, CONF_PLAYBACK_METHOD) is None
    assert _entry(entries, CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES.key) is None


async def test_no_entry_for_a_protocol_that_plays_no_media(mass_minimal: MusicAssistant) -> None:
    """A protocol that only controls its device has no playback method."""
    entries = await _protocol_entries(mass_minimal, {PlayerFeature.VOLUME_SET})

    assert _entry(entries, CONF_PLAYBACK_METHOD) is None


async def test_entry_sits_right_under_the_playback_quality(mass_minimal: MusicAssistant) -> None:
    """Outside the advanced settings, the playback method follows the playback quality."""
    entries = await _protocol_entries(mass_minimal, QUEUE_FEATURES)

    keys = [entry.key for entry in entries if not entry.advanced]
    assert keys[:2] == [CONF_PLAYBACK_QUALITY, CONF_PLAYBACK_METHOD]


@pytest.mark.parametrize("features", [QUEUE_FEATURES, NO_QUEUE_FEATURES])
async def test_continuous_stream_entries_depend_on_the_playback_method(
    mass_minimal: MusicAssistant, features: set[PlayerFeature]
) -> None:
    """The settings of a continuous stream apply to that method, also where it is the only one."""
    entries = await _protocol_entries(
        mass_minimal, {*features, PlayerFeature.GAPLESS_PLAYBACK}, domain="dlna"
    )
    continuous = PlaybackMethod.CONTINUOUS.value

    icy_metadata = _entry(entries, CONF_ENABLE_ICY_METADATA)
    assert icy_metadata is not None
    assert (icy_metadata.depends_on, icy_metadata.depends_on_value) == (
        CONF_PLAYBACK_METHOD,
        continuous,
    )
    crossfade = _entry(entries, CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES.key)
    assert crossfade is not None
    assert (crossfade.depends_on, crossfade.depends_on_value_not) == (
        CONF_PLAYBACK_METHOD,
        continuous,
    )
    assert _entry(entries, "flow_mode") is None
    # a continuous stream keeps the sample rate of its first track, without a setting
    assert _entry(entries, "flow_mode_sample_rate") is None


@pytest.mark.parametrize(
    ("owner", "reasons"),
    [
        (
            "provider.dlna",
            {
                "track_by_track": "Not available for this kind of player.",
                "player_queue": "This player cannot be handed its next track.",
            },
        ),
        # the Sendspin provider switch is what takes the next track away
        (
            "provider.sendspin",
            {
                "track_by_track": "Not available for this kind of player.",
                "player_queue": 'Only available with "Allow legacy clients" switched off in '
                "the Sendspin settings.",
            },
        ),
    ],
)
async def test_disabled_methods_explain_why(
    mass_minimal: MusicAssistant, owner: str, reasons: dict[str, str]
) -> None:
    """A method the protocol cannot do comes with the reason, the provider's own where it has one."""
    mass_minimal.translations._source = build_translations_source()
    entry = _entry(await _protocol_entries(mass_minimal, NO_QUEUE_FEATURES), CONF_PLAYBACK_METHOD)
    assert entry is not None

    token = TRANSLATION_RESOLVER.set(
        partial(mass_minimal.translations.get_translation, locale="en")
    )
    try:
        serialized = replace(entry, translation_owner=owner).to_dict()
    finally:
        TRANSLATION_RESOLVER.reset(token)

    assert serialized["label"] == "Playback method"
    assert {option["value"]: option.get("disabled_reason") for option in serialized["options"]} == {
        **reasons,
        "continuous": None,
    }
    assert [option["title"] for option in serialized["options"]] == [
        "Track by track, started by Music Assistant",
        "Track by track, queued on the player",
        "Continuous stream",
    ]
