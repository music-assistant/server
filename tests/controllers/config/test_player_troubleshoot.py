"""Tests for the part of the troubleshooter for a player (config/players/troubleshoot)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator
from functools import partial
from types import MethodType
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    FlowStepType,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.constants import (
    CONF_ENTRY_SYNC_ADJUST,
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    CONF_PREFERRED_OUTPUT_PROTOCOL,
    CONF_PROTOCOL_KEY_SPLITTER,
    CONF_PUBLISH_IP,
    CONF_RADIO_PLAYBACK_QUALITY,
    CONF_SYNC_ADJUST,
    CONF_VALUE_AUTO,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.controllers.config.troubleshoot import player as player_troubleshoot
from music_assistant.controllers.config.troubleshoot.ai import (
    CONF_AI_ACTION,
    CONF_DESCRIPTION,
)
from music_assistant.controllers.config.troubleshoot.helpers import (
    CONF_GROUP_LEADER_NOTE,
    CONF_GUIDANCE_ACTION,
    CONF_PROBLEM,
    DECLARED_FIX_STEP_ID,
    DECLARED_PROBLEM_STEP_ID,
    GUIDANCE_HELPED_STEP_ID,
    PLAYER_SAVED_STEP_ID,
    REPORT_STEP_ID,
    STREAMS_SAVED_STEP_ID,
)
from music_assistant.controllers.config.troubleshoot.player import (
    CONF_CONTINUOUS_STREAM_HINT,
    CONF_DELIVERY_ACTION,
    CONF_DELIVERY_HINT,
    CONF_DELIVERY_LEADER_NOTE,
    CONF_DELIVERY_OPTIONS,
    CONF_DROPOUTS_HINT,
    CONF_NO_SOUND_HINT,
    CONF_OUTPUT_PROTOCOL_HINT,
    CONF_PUBLISH_IP_HINT,
    CONF_VIA,
    DELIVERY_ACTION_STEP_ID,
    DELIVERY_OPTIONS_STEP_ID,
    DELIVERY_REPORT,
    DELIVERY_RESET,
    DELIVERY_RESET_STEP_ID,
    DELIVERY_TRIED_STEP_ID,
    DELIVERY_TRY,
    PUBLISH_IP_STEP_ID,
)
from music_assistant.controllers.players.controller import PlayerController
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.models.player_protocol import PlayableFormat, PlaybackQuirk
from music_assistant.models.troubleshoot import PROBLEM_OUT_OF_SYNC, TroubleshootProblem
from scripts.build_translations import build_translations_source
from tests.common import MockProtocol, use_player_registry

from .helpers import attach_on_config, use_ai_engine

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType
    from music_assistant_models.setup_flow import SetupFlowStep

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player

PLAYER_ID = "pl0123456789ab"
LEADER_ID = "pl_leader"
# a name that is personal, which a report must never hold
PLAYER_NAME = "Alice's bedroom"
QUALITY_REPLY = (
    '{"answer": "Lower the quality.", "analysis": "Wi-Fi too slow.", "settings": '
    f'[{{"key": "{CONF_PLAYBACK_QUALITY}", "value": "compressed"}}]}}'
)
HANDOVER_STEP_ID = "measure_delay"
FIX_KEY = f"troubleshoot_{PROBLEM_OUT_OF_SYNC}_fix"
# a host on two networks that publishes the one the player is not on
PLAYER_IP = "192.168.3.20"
PUBLISHED_IP = "192.168.2.56"
ROUTED_IP = "192.168.3.56"
# the networks of the addresses of this host, by the prefix of the addresses on them
NETWORKS = {PUBLISHED_IP: "192.168.2.", ROUTED_IP: "192.168.3."}
# the protocols play media and take a queue, so they get every playback setting
FEATURES = {PlayerFeature.VOLUME_SET, PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}


class _AirPlayLikeProtocol(MockProtocol):
    """A protocol that streams one lossless compressed level only."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codec of its one level."""
        return [
            PlayableFormat(ContentType.ALAC, (44100,), (16,)),
        ]


class _UncompressedAndCompressedProtocol(MockProtocol):
    """A protocol that streams WAV and MP3, without a lossless compressed level."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs of its two levels."""
        return [
            PlayableFormat(ContentType.WAV, (44100,), (16,)),
            PlayableFormat(ContentType.MP3, (44100,), (16,)),
        ]


class _BridgeProtocol(MockProtocol):
    """A bridge that rides on another protocol and takes uncompressed audio only."""

    # whether the playback quality of the protocol it rides on decides what it is sent
    follows_underlying: bool = True

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codec of its one level."""
        return [PlayableFormat(ContentType.PCM, (44100,), (16,))]

    @property
    def playback_quality_protocol_id(self) -> str:
        """Return the id of the protocol it rides on when it follows that one, else its own."""
        if self.follows_underlying and self.underlying_protocol_id is not None:
            return self.underlying_protocol_id
        return super().playback_quality_protocol_id


class _OwnQualityBridgeProtocol(_BridgeProtocol):
    """A bridge that rides on another protocol, with playback quality levels of its own."""

    follows_underlying = False

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs of its two levels."""
        return [
            PlayableFormat(ContentType.FLAC, (44100,), (16,)),
            PlayableFormat(ContentType.OPUS, (44100,), (16,)),
        ]


class _OneStreamProtocol(MockProtocol):
    """A protocol that gets a queue as one stream pushed to it, so leaves track by track out."""

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the methods of the base without track by track."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}


class _UncompressedLiveProtocol(MockProtocol):
    """A protocol that plays a live source uncompressed unless the user picks otherwise."""

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the uncompressed level."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED


class _OutOfSyncProtocol(MockProtocol):
    """A protocol with a delay setting, which it offers for a player that is out of sync."""

    # the delay the problem it declares proposes, None to leave it to the user
    proposed_delay: ConfigValueType = None
    # the FINISH step the problem it declares hands over on, None for a problem without one
    handover_step_id: str | None = None

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return the delay setting."""
        return [CONF_ENTRY_SYNC_ADJUST]

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """Return the out of sync problem, with its delay setting."""
        return [
            TroubleshootProblem(
                PROBLEM_OUT_OF_SYNC,
                settings={CONF_SYNC_ADJUST: self.proposed_delay},
                handover_step_id=self.handover_step_id,
            )
        ]


class _SonosLikeProtocol(_UncompressedLiveProtocol):
    """A protocol that can not play a live source at every playback quality level."""

    @property
    def live_source_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return WAV and MP3 only."""
        return {
            PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
            PlaybackQuality.COMPRESSED: ContentType.MP3,
        }


class _FileProtocol(MockProtocol):
    """A protocol of a player that is built around files, which is its only playback quirk."""

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the one quirk."""
        return {PlaybackQuirk.FETCHES_FILES}


class _KeepsNextTrackProtocol(MockProtocol):
    """A protocol of a player that keeps its old next track, which its provider acts on."""

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the one quirk."""
        return {PlaybackQuirk.KEEPS_OLD_NEXT_TRACK}

    @property
    def applicable_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return every quirk."""
        return set(PlaybackQuirk)


class _FilePartProtocol(MockProtocol):
    """A protocol of a player that also asks for a stream as a part of a file."""

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the two quirks."""
        return {PlaybackQuirk.FETCHES_FILES, PlaybackQuirk.REQUIRES_CONTENT_RANGE}


class _PushedProtocol(MockProtocol):
    """A protocol that is fed its audio instead of fetching it over HTTP."""

    @property
    def uses_http_streaming(self) -> bool:
        """Return that it gets no HTTP stream."""
        return False


@pytest.fixture
async def mass(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicAssistant]:
    """Provide a server with a players registry that picks outputs for real, and the strings."""
    players = use_player_registry(mass_minimal)
    players.on_player_config_change = AsyncMock()
    players.on_protocol_config_change = AsyncMock()
    players.translation_owner = "core.players"
    for name in (
        "get_playback_protocol",
        "_select_best_output_protocol",
        "_get_grouped_output_protocol",
        "override_playback_quirks",
        "_restart_playback_after_config_change",
    ):
        setattr(players, name, MethodType(getattr(PlayerController, name), players))
    mass_minimal.player_queues = MagicMock()
    mass_minimal.player_queues.get.return_value = None
    mass_minimal.translations._source = build_translations_source()
    try:
        yield mass_minimal
    finally:
        for flow in list(mass_minimal.config._setup_flows.values()):
            await mass_minimal.config._abort_flow(flow, reason="aborted")
        if (sweep_handle := mass_minimal.config._flow_sweep_handle) is not None:
            sweep_handle.cancel()


def _attach_player(
    mass: MusicAssistant,
    protocol_class: type[MockProtocol] = MockProtocol,
    *,
    player_id: str = PLAYER_ID,
    protocol_id: str = "own_1",
    name: str = PLAYER_NAME,
    features: set[PlayerFeature] | None = None,
) -> tuple[Player, MockProtocol]:
    """Attach a player with a native protocol, both with a stored config."""
    player, protocol = attach_on_config(
        mass,
        "test_players",
        protocol_id,
        name,
        player_id=player_id,
        features=set(FEATURES if features is None else features),
        protocol_class=protocol_class,
    )
    mass.config.create_player_record(
        player_id, provider="test_players", player_type=PlayerType.PLAYER, default_name=None
    )
    mass.config.create_protocol_record(
        protocol_id,
        provider="test_players",
        player_id=player_id,
        role=ProtocolRole.NATIVE,
        default_name=None,
    )
    player.refresh_state(signal_event=False)
    return player, protocol


def _attach_dlna(mass: MusicAssistant, player: Player) -> MockProtocol:
    """Attach a DLNA output to a player, with a stored config."""
    _, protocol = attach_on_config(
        mass,
        "dlna",
        "dlna_1",
        PLAYER_NAME,
        role=ProtocolRole.AUDIO,
        player=player,
        features=set(FEATURES),
    )
    mass.config.create_protocol_record(
        "dlna_1", provider="dlna", player_id=PLAYER_ID, role=ProtocolRole.AUDIO, default_name=None
    )
    player.refresh_state(signal_event=False)
    return protocol


async def _attach_bridge(
    mass: MusicAssistant,
    player: Player,
    underlying_protocol_id: str | None,
    protocol_class: type[_BridgeProtocol] = _BridgeProtocol,
    protocol_id: str = "bridge_1",
) -> MockProtocol:
    """Attach a bridge that rides on a protocol of a player, which plays through it."""
    _, bridge = attach_on_config(
        mass,
        "sendspin",
        protocol_id,
        PLAYER_NAME,
        role=ProtocolRole.AUDIO,
        player=player,
        features=set(FEATURES),
        protocol_class=protocol_class,
    )
    bridge._attr_underlying_protocol_id = underlying_protocol_id
    mass.config.create_protocol_record(
        protocol_id,
        provider="sendspin",
        player_id=player.player_id,
        role=ProtocolRole.AUDIO,
        default_name=None,
    )
    player.refresh_state(signal_event=False)
    await mass.config.save_player_config(
        player.player_id, {CONF_PREFERRED_OUTPUT_PROTOCOL: protocol_id}
    )
    return bridge


async def _attach_bridged_group(
    mass: MusicAssistant,
    underlying_protocol_id: str | None = "own_1",
    protocol_class: type[_BridgeProtocol] = _BridgeProtocol,
) -> None:
    """Attach the player synced to a leader on a bridge that follows its underlying quality."""
    leader, _ = _attach_player(
        mass, player_id=LEADER_ID, protocol_id="leader_1", name="Living room"
    )
    player, _ = _attach_player(mass)
    leader_bridge = await _attach_bridge(mass, leader, "leader_1", protocol_id="bridge_leader")
    await _attach_bridge(mass, player, underlying_protocol_id, protocol_class)
    leader_bridge._attr_group_members = ["bridge_leader", "bridge_1"]
    leader.refresh_state(signal_event=False)
    player.refresh_state(signal_event=False)
    assert player.synced_to == LEADER_ID


async def _value(mass: MusicAssistant, player_id: str, key: str) -> ConfigValueType:
    """Return a value of the config of a player."""
    return (await mass.config.get_player_config(player_id)).values[key].value


async def _pick(mass: MusicAssistant, problem: str, player_id: str = PLAYER_ID) -> SetupFlowStep:
    """Start the troubleshooter of the player and pick a problem."""
    step = await mass.config.troubleshoot_player(player_id)
    assert step.type == FlowStepType.FORM
    assert step.step_id == "problem"
    return await mass.config.submit_setup_flow(step.flow_id, {CONF_PROBLEM: problem})


async def _pick_delivery(
    mass: MusicAssistant, action: str, player_id: str = PLAYER_ID
) -> SetupFlowStep:
    """Start the troubleshooter for a problem that is not listed, and pick how to go on."""
    step = await _pick(mass, "not_listed", player_id)
    assert step.step_id == DELIVERY_ACTION_STEP_ID
    return await mass.config.submit_setup_flow(step.flow_id, {CONF_DELIVERY_ACTION: action})


async def _try_quirks(
    mass: MusicAssistant, quirks: list[str], player_id: str = PLAYER_ID
) -> SetupFlowStep:
    """Try playback quirks on the player through the troubleshooter."""
    step = await _pick_delivery(mass, DELIVERY_TRY, player_id)
    assert step.step_id == DELIVERY_OPTIONS_STEP_ID
    return await mass.config.submit_setup_flow(step.flow_id, {CONF_DELIVERY_OPTIONS: quirks})


def _attach_synced_player(
    mass: MusicAssistant, protocol_class: type[MockProtocol] = MockProtocol
) -> tuple[MockProtocol, MockProtocol]:
    """Attach the player synced to a leader that plays files; return both their protocols."""
    _, leader_protocol = _attach_player(
        mass, _FileProtocol, player_id=LEADER_ID, protocol_id="leader_1", name="Living room"
    )
    _, protocol = _attach_player(mass, protocol_class)
    _set_synced(mass, leader_protocol, synced=True)
    return protocol, leader_protocol


def _set_synced(mass: MusicAssistant, leader_protocol: MockProtocol, *, synced: bool) -> None:
    """Sync the player to the leader, or take it out of the group."""
    leader_protocol._attr_group_members = ["leader_1", "own_1"] if synced else []
    leader, player = mass.players.get_player(LEADER_ID), mass.players.get_player(PLAYER_ID)
    assert leader is not None
    assert player is not None
    leader.refresh_state(signal_event=False)
    player.refresh_state(signal_event=False)
    assert player.synced_to == (LEADER_ID if synced else None)


async def _delivery_actions(mass: MusicAssistant, player_id: str = PLAYER_ID) -> list[object]:
    """Return how the troubleshooter of the player lets the user go on without a listed problem."""
    step = await _pick(mass, "not_listed", player_id)
    assert step.step_id == DELIVERY_ACTION_STEP_ID
    entry = next(entry for entry in step.entries if entry.key == CONF_DELIVERY_ACTION)
    return [option.value for option in entry.options]


def _delivery_lines(details: str) -> list[str]:
    """Return the lines of a report about the delivery options that are tried."""
    return [line for line in details.splitlines() if line.startswith("Delivery options")]


def _setting_entries(step: SetupFlowStep) -> dict[str, ConfigValueType]:
    """Return the settings a form step offers, by key, with the values they are set to."""
    return {entry.key: entry.value for entry in step.entries if entry.type != ConfigEntryType.LABEL}


def _attach_player_on_network(
    mass: MusicAssistant,
    protocol_class: type[MockProtocol] = MockProtocol,
    player_ip: str | None = PLAYER_IP,
) -> Player:
    """Attach a player with a native protocol that knows the address of the device."""
    player, protocol = _attach_player(mass, protocol_class)
    protocol._attr_device_info.ip_address = player_ip
    player.refresh_state(signal_event=False)
    return player


def _use_streams(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    routed_ip: str = ROUTED_IP,
    candidates: tuple[str, ...] = (PUBLISHED_IP, ROUTED_IP),
    networks: dict[str, str] | None = None,
) -> MagicMock:
    """Give the server a stream server that publishes an address the player is not routed to."""
    streams = MagicMock()
    streams.domain = "streams"
    streams.publish_ip = PUBLISHED_IP
    streams.get_source_ip = AsyncMock(return_value=routed_ip)
    streams.get_config_entries = AsyncMock(
        return_value=(
            ConfigEntry(
                key=CONF_PUBLISH_IP,
                type=ConfigEntryType.STRING,
                default_value=CONF_VALUE_AUTO,
                required=False,
                requires_reload=True,
            ),
        )
    )
    streams.update_config = AsyncMock()
    mass.streams = streams
    monkeypatch.setattr(
        player_troubleshoot, "get_publish_ip_candidates", AsyncMock(return_value=candidates)
    )
    networks = NETWORKS if networks is None else networks
    monkeypatch.setattr(
        player_troubleshoot,
        "is_on_local_subnet",
        AsyncMock(side_effect=lambda local, target: target.startswith(networks.get(local, "-"))),
    )
    return streams


@pytest.mark.parametrize(
    ("protocol_class", "features", "problems"),
    [
        (
            MockProtocol,
            FEATURES,
            ["no_sound", "dropouts", "pause_between_tracks", "not_updating", "not_listed"],
        ),
        # a player that takes no queue plays track by track or a continuous stream
        (
            MockProtocol,
            {PlayerFeature.VOLUME_SET, PlayerFeature.PLAY_MEDIA},
            ["no_sound", "dropouts", "pause_between_tracks", "not_updating", "not_listed"],
        ),
        # a player that gets one stream offers the continuous stream only
        (
            _OneStreamProtocol,
            {PlayerFeature.VOLUME_SET, PlayerFeature.PLAY_MEDIA},
            ["no_sound", "dropouts", "not_updating", "not_listed"],
        ),
    ],
)
async def test_problems_offered_per_player(
    mass: MusicAssistant,
    protocol_class: type[MockProtocol],
    features: set[PlayerFeature],
    problems: list[str],
) -> None:
    """The first step asks for the problem, offering the ones that apply to the player."""
    _, protocol = _attach_player(mass, protocol_class, features=features)

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    assert step.type == FlowStepType.FORM
    assert step.step_id == "problem"
    assert step.translation_owner == "core.config"
    via, entry = step.entries
    # which protocol it is about, without making the user pick one
    assert via.key == CONF_VIA
    assert via.type == ConfigEntryType.LABEL
    assert via.translation_params == [protocol.provider.manifest.name]
    assert entry.key == CONF_PROBLEM
    assert entry.required
    # the only field, with its options shown: picking one submits the step
    assert entry.expanded_options
    assert [option.value for option in entry.options] == problems
    # the protocol labels the problems, its strings falling back to the common ones
    assert entry.translation_owner == protocol.translation_owner


@pytest.mark.parametrize(
    ("protocol_class", "stored", "next_level"),
    [
        # uncompressed, the default
        (MockProtocol, None, "lossless_compressed"),
        (MockProtocol, "lossless_compressed", "compressed"),
        # without a lossless compressed level the player goes from uncompressed to compressed
        (_UncompressedAndCompressedProtocol, None, "compressed"),
    ],
)
async def test_no_sound_proposes_the_next_level_and_saves_it(
    mass: MusicAssistant,
    protocol_class: type[MockProtocol],
    stored: str | None,
    next_level: str,
) -> None:
    """The player is offered the next playback quality level down, which is saved on submit."""
    _attach_player(mass, protocol_class)
    if stored is not None:
        await mass.config.save_player_config(PLAYER_ID, {CONF_PLAYBACK_QUALITY: stored})
    on_player_config_change = cast("AsyncMock", mass.players.on_player_config_change)
    on_player_config_change.reset_mock()

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    problems = next(entry for entry in step.entries if entry.key == CONF_PROBLEM)
    assert problems.options[0].value == "no_sound"
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PROBLEM: "no_sound"})

    assert step.type == FlowStepType.FORM
    assert step.step_id == "no_sound"
    assert step.entries[0].key == CONF_NO_SOUND_HINT
    # radio and live sources follow the playback quality, so they need no change
    assert _setting_entries(step) == {CONF_PLAYBACK_QUALITY: next_level}
    finish = await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert finish.type == FlowStepType.FINISH
    assert finish.step_id == PLAYER_SAVED_STEP_ID
    assert finish.result == {"player_id": PLAYER_ID}
    assert await _value(mass, PLAYER_ID, CONF_PLAYBACK_QUALITY) == next_level
    on_player_config_change.assert_awaited_once()


@pytest.mark.parametrize(
    ("protocol_class", "values", "changes"),
    [
        # radio and live sources on the level in effect are set to follow the playback quality
        (
            MockProtocol,
            {
                CONF_RADIO_PLAYBACK_QUALITY: "lossless_uncompressed",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "lossless_uncompressed",
            },
            {
                CONF_PLAYBACK_QUALITY: "lossless_compressed",
                CONF_RADIO_PLAYBACK_QUALITY: "follow_station",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "same_as_playback_quality",
            },
        ),
        # and so are those on a higher level
        (
            MockProtocol,
            {
                CONF_PLAYBACK_QUALITY: "lossless_compressed",
                CONF_RADIO_PLAYBACK_QUALITY: "lossless_uncompressed",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "lossless_uncompressed",
            },
            {
                CONF_PLAYBACK_QUALITY: "compressed",
                CONF_RADIO_PLAYBACK_QUALITY: "follow_station",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "same_as_playback_quality",
            },
        ),
        # those on a lower level are left alone
        (
            MockProtocol,
            {
                CONF_RADIO_PLAYBACK_QUALITY: "lossless_compressed",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "compressed",
            },
            {CONF_PLAYBACK_QUALITY: "lossless_compressed"},
        ),
        # a live source that can not follow takes the next level when it can play it
        (
            _SonosLikeProtocol,
            {CONF_PLAYBACK_QUALITY: "lossless_compressed"},
            {
                CONF_PLAYBACK_QUALITY: "compressed",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "compressed",
            },
        ),
        # and keeps its level when it can not
        (_SonosLikeProtocol, {}, {CONF_PLAYBACK_QUALITY: "lossless_compressed"}),
    ],
)
async def test_no_sound_also_proposes_radio_and_live_sources_on_a_higher_level(
    mass: MusicAssistant,
    protocol_class: type[MockProtocol],
    values: dict[str, ConfigValueType],
    changes: dict[str, ConfigValueType],
) -> None:
    """Radio and live sources on the level in effect or higher are set to follow the next one."""
    _attach_player(mass, protocol_class)
    if values:
        await mass.config.save_player_config(PLAYER_ID, values)

    step = await _pick(mass, "no_sound")

    assert _setting_entries(step) == changes


@pytest.mark.parametrize("already_compressed", [False, True])
async def test_no_sound_without_a_lower_level_is_not_offered(
    mass: MusicAssistant, already_compressed: bool
) -> None:
    """A player that plays compressed already, or has one level only, is not offered the card."""
    if already_compressed:
        _attach_player(mass)
        await mass.config.save_player_config(PLAYER_ID, {CONF_PLAYBACK_QUALITY: "compressed"})
    else:
        # like AirPlay, which plays lossless compressed only
        _attach_player(mass, _AirPlayLikeProtocol)

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    problems = next(entry for entry in step.entries if entry.key == CONF_PROBLEM)
    assert problems.options[0].value == "dropouts"
    assert "no_sound" not in [option.value for option in problems.options]


async def test_dropouts_proposes_compressed_and_saves_it(mass: MusicAssistant) -> None:
    """The player is offered the compressed playback quality, which is saved on submit."""
    _attach_player(mass)

    step = await _pick(mass, "dropouts")

    assert step.type == FlowStepType.FORM
    assert step.step_id == "dropouts"
    assert step.entries[0].key == CONF_DROPOUTS_HINT
    # radio and live sources follow the playback quality, so they need no change
    assert _setting_entries(step) == {CONF_PLAYBACK_QUALITY: "compressed"}
    finish = await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert finish.type == FlowStepType.FINISH
    assert finish.step_id == PLAYER_SAVED_STEP_ID
    assert finish.result == {"player_id": PLAYER_ID}
    assert await _value(mass, PLAYER_ID, CONF_PLAYBACK_QUALITY) == "compressed"
    cast("AsyncMock", mass.players.on_player_config_change).assert_awaited_once()


@pytest.mark.parametrize(
    ("protocol_class", "live_value"),
    [
        # can follow the playback quality
        (_UncompressedLiveProtocol, "same_as_playback_quality"),
        # can not follow it, but has a compressed level of its own
        (_SonosLikeProtocol, "compressed"),
    ],
)
async def test_dropouts_also_proposes_radio_and_live_sources_on_a_lossless_level(
    mass: MusicAssistant, protocol_class: type[MockProtocol], live_value: str
) -> None:
    """Radio and live sources on a lossless level of their own are set to play compressed too."""
    _attach_player(mass, protocol_class)
    await mass.config.save_player_config(
        PLAYER_ID, {CONF_RADIO_PLAYBACK_QUALITY: "lossless_uncompressed"}
    )

    step = await _pick(mass, "dropouts")

    assert _setting_entries(step) == {
        CONF_PLAYBACK_QUALITY: "compressed",
        CONF_RADIO_PLAYBACK_QUALITY: "follow_station",
        CONF_LIVE_SOURCE_PLAYBACK_QUALITY: live_value,
    }
    # the real entries of the settings, without their advanced marking, and required: a
    # cleared one would be reset to its default
    assert not any(entry.advanced for entry in step.entries)
    assert all(entry.required for entry in step.entries if entry.type != ConfigEntryType.LABEL)


async def test_dropouts_with_compressed_quality_proposes_live_sources(mass: MusicAssistant) -> None:
    """A player that plays compressed already is offered its live sources on a lossless level."""
    _attach_player(mass, _SonosLikeProtocol)
    await mass.config.save_player_config(PLAYER_ID, {CONF_PLAYBACK_QUALITY: "compressed"})

    step = await _pick(mass, "dropouts")

    assert step.type == FlowStepType.FORM
    assert _setting_entries(step) == {CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "compressed"}
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert await _value(mass, PLAYER_ID, CONF_LIVE_SOURCE_PLAYBACK_QUALITY) == "compressed"


async def test_dropouts_sets_the_protocol_the_player_plays_through(mass: MusicAssistant) -> None:
    """The settings offered and saved are those of the output the player prefers."""
    player, _ = _attach_player(mass)
    attach_on_config(
        mass,
        "dlna",
        "dlna_1",
        PLAYER_NAME,
        role=ProtocolRole.AUDIO,
        player=player,
        features=set(FEATURES),
    )
    mass.config.create_protocol_record(
        "dlna_1", provider="dlna", player_id=PLAYER_ID, role=ProtocolRole.AUDIO, default_name=None
    )
    player.refresh_state(signal_event=False)
    await mass.config.save_player_config(PLAYER_ID, {CONF_PREFERRED_OUTPUT_PROTOCOL: "dlna_1"})
    key = f"dlna_1{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_QUALITY}"

    step = await _pick(mass, "dropouts")

    assert _setting_entries(step) == {key: "compressed"}
    # the entry depends on the switch of its protocol in the settings, which is not on the form
    assert all(entry.depends_on is None for entry in step.entries)
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert await _value(mass, PLAYER_ID, key) == "compressed"
    assert await _value(mass, PLAYER_ID, CONF_PLAYBACK_QUALITY) == "lossless_uncompressed"


@pytest.mark.parametrize(
    ("rides_on", "prefix"), [("own_1", ""), ("dlna_1", f"dlna_1{CONF_PROTOCOL_KEY_SPLITTER}")]
)
@pytest.mark.parametrize(
    ("problem", "level"), [("no_sound", "lossless_compressed"), ("dropouts", "compressed")]
)
async def test_a_bridge_gets_the_quality_of_the_protocol_it_rides_on(
    mass: MusicAssistant, rides_on: str, prefix: str, problem: str, level: str
) -> None:
    """The level offered for a player that plays through a bridge is saved where the bridge reads it."""
    player, _ = _attach_player(mass)
    _attach_dlna(mass, player)
    await _attach_bridge(mass, player, rides_on)
    key = f"{prefix}{CONF_PLAYBACK_QUALITY}"

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    via, problems = step.entries
    assert via.translation_params == ["Mock Sendspin"]
    assert problem in [option.value for option in problems.options]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PROBLEM: problem})
    assert step.type == FlowStepType.FORM
    assert _setting_entries(step) == {key: level}
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    values = (await mass.config.get_player_config(PLAYER_ID)).values
    assert [
        entry.key
        for entry in values.values()
        if entry.key.endswith(CONF_PLAYBACK_QUALITY) and entry.value == level
    ] == [key]


async def test_a_bridge_keeps_its_own_playback_method(mass: MusicAssistant) -> None:
    """Only the quality is that of the protocol it rides on."""
    player, _ = _attach_player(mass)
    await _attach_bridge(mass, player, "own_1")

    step = await _pick(mass, "pause_between_tracks")

    key = f"bridge_1{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_METHOD}"
    assert _setting_entries(step) == {key: "continuous"}


async def test_a_bridge_with_a_quality_of_its_own_is_offered_that(mass: MusicAssistant) -> None:
    """The protocol it rides on is left alone when that does not decide what it is sent."""
    player, _ = _attach_player(mass)
    await _attach_bridge(mass, player, "own_1", _OwnQualityBridgeProtocol)

    step = await _pick(mass, "no_sound")

    key = f"bridge_1{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_QUALITY}"
    assert _setting_entries(step) == {key: "compressed"}


@pytest.mark.parametrize(
    ("rides_on", "protocol_class", "key", "problem", "level"),
    [
        ("own_1", _BridgeProtocol, CONF_PLAYBACK_QUALITY, "no_sound", "lossless_compressed"),
        ("own_1", _BridgeProtocol, CONF_PLAYBACK_QUALITY, "dropouts", "compressed"),
        # no bridge, but a client with a quality of its own
        (
            None,
            _OwnQualityBridgeProtocol,
            f"bridge_1{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_QUALITY}",
            "dropouts",
            "compressed",
        ),
    ],
)
async def test_a_bridged_leader_keeps_its_own_quality(
    mass: MusicAssistant,
    rides_on: str | None,
    protocol_class: type[_BridgeProtocol],
    key: str,
    problem: str,
    level: str,
) -> None:
    """Each speaker of the group is sent its own quality, so only that of the player changes."""
    await _attach_bridged_group(mass, rides_on, protocol_class)

    step = await _pick(mass, problem)
    assert _setting_entries(step) == {key: level}
    noted = CONF_GROUP_LEADER_NOTE in [entry.key for entry in step.entries]
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert await _value(mass, PLAYER_ID, key) == level
    assert await _value(mass, LEADER_ID, CONF_PLAYBACK_QUALITY) == "lossless_uncompressed"
    assert not noted


async def test_a_bridged_member_leaves_the_quality_of_another_leader_alone(
    mass: MusicAssistant,
) -> None:
    """The quality of a leader that follows no other protocol does not reach the bridge."""
    player, _ = _attach_player(mass)
    await _attach_bridge(mass, player, "own_1")
    leader, _ = _attach_player(
        mass, player_id=LEADER_ID, protocol_id="leader_1", name="Living room"
    )
    leader_client = await _attach_bridge(
        mass, leader, None, _OwnQualityBridgeProtocol, protocol_id="client_leader"
    )
    leader_client._attr_group_members = ["client_leader", "bridge_1"]
    leader.refresh_state(signal_event=False)
    player.refresh_state(signal_event=False)
    assert player.synced_to == LEADER_ID

    values = await player_troubleshoot.get_group_leader_values(
        mass, player, {CONF_PLAYBACK_QUALITY: "compressed"}
    )

    assert values is None


async def test_a_bridged_leader_gets_the_playback_method_of_its_member(
    mass: MusicAssistant,
) -> None:
    """The playback method of the group is that of its leader, on a bridge too."""
    await _attach_bridged_group(mass)

    step = await _pick(mass, "pause_between_tracks")
    assert CONF_GROUP_LEADER_NOTE in [entry.key for entry in step.entries]
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    key = f"bridge_leader{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_METHOD}"
    assert await _value(mass, LEADER_ID, key) == "continuous"


@pytest.mark.parametrize("already_compressed", [False, True])
async def test_dropouts_without_a_lighter_level_reports(
    mass: MusicAssistant, already_compressed: bool
) -> None:
    """A player that plays compressed already, or has no such level, can go on to the report."""
    if already_compressed:
        _attach_player(mass)
        await mass.config.save_player_config(PLAYER_ID, {CONF_PLAYBACK_QUALITY: "compressed"})
    else:
        # like AirPlay, which plays lossless compressed only
        _attach_player(mass, _AirPlayLikeProtocol)
    on_player_config_change = cast("AsyncMock", mass.players.on_player_config_change)
    on_player_config_change.reset_mock()

    step = await _pick(mass, "dropouts")

    assert step.step_id == "wifi_checklist"
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_GUIDANCE_ACTION: "report"})

    assert step.type == FlowStepType.FINISH
    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["player_id"] == PLAYER_ID
    assert step.result["problem"] == "dropouts"
    assert step.result["summary"] == "Playback stutters, drops out or stops after a few seconds"
    quality = "High quality, compressed" if already_compressed else "Lossless, compressed"
    assert f"Playback quality: {quality}" in step.result["details"]
    on_player_config_change.assert_not_awaited()


@pytest.mark.parametrize(
    ("problem", "step_id", "title"),
    [
        ("dropouts", "wifi_checklist", "Check the Wi-Fi of the player"),
        ("not_updating", "reach_music_assistant", "Let the player reach Music Assistant"),
    ],
)
async def test_guidance_that_helps_finishes_without_a_change(
    mass: MusicAssistant, problem: str, step_id: str, title: str
) -> None:
    """A problem no setting fixes shows what the user can do, and closes when that helps."""
    _attach_player(mass)
    await mass.config.save_player_config(PLAYER_ID, {CONF_PLAYBACK_QUALITY: "compressed"})
    on_player_config_change = cast("AsyncMock", mass.players.on_player_config_change)
    on_player_config_change.reset_mock()

    step = await _pick(mass, problem)

    assert step.type == FlowStepType.FORM
    assert step.step_id == step_id
    (action,) = step.entries
    assert action.key == CONF_GUIDANCE_ACTION
    # the only field, with its options shown: picking one submits the step
    assert action.required
    assert action.expanded_options
    assert [option.value for option in action.options] == ["done", "report"]
    finish = await mass.config.submit_setup_flow(step.flow_id, {CONF_GUIDANCE_ACTION: "done"})

    assert finish.type == FlowStepType.FINISH
    assert finish.step_id == GUIDANCE_HELPED_STEP_ID
    assert finish.result == {}
    on_player_config_change.assert_not_awaited()
    # the texts of the steps resolve under the config controller
    token = TRANSLATION_RESOLVER.set(partial(mass.translations.get_translation, locale="en"))
    try:
        assert step.to_dict()["title"] == title
        assert step.to_dict()["description"]
        assert finish.to_dict()["title"] == "Glad it helps"
    finally:
        TRANSLATION_RESOLVER.reset(token)


async def test_not_updating_reports_the_player(mass: MusicAssistant) -> None:
    """Volume or track info that does not follow the player can go on to the report."""
    _attach_player(mass)

    step = await _pick(mass, "not_updating")

    assert step.step_id == "reach_music_assistant"
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_GUIDANCE_ACTION: "report"})

    assert step.type == FlowStepType.FINISH
    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["player_id"] == PLAYER_ID
    assert step.result["problem"] == "not_updating"
    assert step.result["summary"] == "Volume, track info or controls do not follow the player"


@pytest.mark.parametrize(
    ("problem", "level"),
    [("dropouts", "compressed"), ("no_sound", "lossless_compressed")],
)
async def test_grouped_player_also_updates_its_leader(
    mass: MusicAssistant, problem: str, level: str
) -> None:
    """A player synced to a leader gets the change saved on the leader too, which says so."""
    leader, leader_protocol = _attach_player(
        mass, player_id=LEADER_ID, protocol_id="leader_1", name="Living room"
    )
    player, _ = _attach_player(mass)
    leader_protocol._attr_group_members = ["leader_1", "own_1"]
    leader.refresh_state(signal_event=False)
    player.refresh_state(signal_event=False)
    assert player.synced_to == LEADER_ID

    step = await _pick(mass, problem)

    note = next(entry for entry in step.entries if entry.key == CONF_GROUP_LEADER_NOTE)
    assert note.translation_params == ["Living room"]
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert await _value(mass, PLAYER_ID, CONF_PLAYBACK_QUALITY) == level
    assert await _value(mass, LEADER_ID, CONF_PLAYBACK_QUALITY) == level


@pytest.mark.parametrize(
    ("problem", "protocol_class"),
    [("no_sound", MockProtocol), ("dropouts", MockProtocol), ("no_sound", _AirPlayLikeProtocol)],
)
async def test_unreachable_published_address_is_offered_first_and_saved(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
    protocol_class: type[MockProtocol],
) -> None:
    """A player on another network than the published address is offered its own address."""
    _attach_player_on_network(mass, protocol_class)
    streams = _use_streams(mass, monkeypatch)

    step = await _pick(mass, problem)

    # offered before any playback quality, which can not help while the address is wrong
    assert step.type == FlowStepType.FORM
    assert step.step_id == PUBLISH_IP_STEP_ID
    hint = step.entries[0]
    assert hint.key == CONF_PUBLISH_IP_HINT
    assert hint.translation_params == [PUBLISHED_IP, ROUTED_IP]
    assert _setting_entries(step) == {CONF_PUBLISH_IP: ROUTED_IP}
    finish = await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert finish.type == FlowStepType.FINISH
    assert finish.step_id == STREAMS_SAVED_STEP_ID
    assert finish.result == {"player_id": PLAYER_ID}
    assert mass.config.get_raw_core_config_value("streams", CONF_PUBLISH_IP) == ROUTED_IP
    streams.update_config.assert_awaited_once()
    cast("AsyncMock", mass.players.on_player_config_change).assert_not_awaited()


@pytest.mark.parametrize(
    ("player_ip", "routed_ip", "candidates", "networks", "role"),
    [
        # the address of the player is not known
        (None, ROUTED_IP, (PUBLISHED_IP, ROUTED_IP), NETWORKS, UserRole.ADMIN),
        # the player reaches the published address already
        (PLAYER_IP, PUBLISHED_IP, (PUBLISHED_IP, ROUTED_IP), NETWORKS, UserRole.ADMIN),
        # the player reaches this host on an address no device on the network may use
        (PLAYER_IP, ROUTED_IP, (PUBLISHED_IP,), NETWORKS, UserRole.ADMIN),
        # an address of the other IP family
        ("fd00::20", "fd00::56", (PUBLISHED_IP, "fd00::56"), NETWORKS, UserRole.ADMIN),
        # the player is on another network, like a container on a bridged network
        (PLAYER_IP, ROUTED_IP, (PUBLISHED_IP, ROUTED_IP), {}, UserRole.ADMIN),
        # both addresses of this host are on the network of the player
        (
            PLAYER_IP,
            ROUTED_IP,
            (PUBLISHED_IP, ROUTED_IP),
            {PUBLISHED_IP: "192.168.3.", ROUTED_IP: "192.168.3."},
            UserRole.ADMIN,
        ),
        # the caller may not change the settings of Music Assistant itself
        (PLAYER_IP, ROUTED_IP, (PUBLISHED_IP, ROUTED_IP), NETWORKS, UserRole.SERVICE),
    ],
)
async def test_published_address_is_not_offered_without_a_better_one(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    player_ip: str | None,
    routed_ip: str,
    candidates: tuple[str, ...],
    networks: dict[str, str],
    role: UserRole,
) -> None:
    """The playback quality is offered as usual when no other address can be proposed."""
    _attach_player_on_network(mass, player_ip=player_ip)
    _use_streams(mass, monkeypatch, routed_ip=routed_ip, candidates=candidates, networks=networks)
    set_current_user(User(user_id="caller", username="caller", role=role))

    step = await _pick(mass, "dropouts")

    assert step.step_id == "dropouts"
    assert _setting_entries(step) == {CONF_PLAYBACK_QUALITY: "compressed"}


async def test_published_address_is_not_offered_when_other_players_rely_on_it(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another player on the network of the published address keeps that address."""
    _attach_player_on_network(mass)
    other, protocol = _attach_player(
        mass, player_id="pl_other", protocol_id="own_2", name="Other player"
    )
    protocol._attr_device_info.ip_address = "192.168.2.30"
    other.refresh_state(signal_event=False)
    _use_streams(mass, monkeypatch)

    step = await _pick(mass, "dropouts")

    assert step.step_id == "dropouts"
    assert _setting_entries(step) == {CONF_PLAYBACK_QUALITY: "compressed"}


async def test_pause_between_tracks_proposes_the_continuous_stream(mass: MusicAssistant) -> None:
    """A pause between tracks is offered the continuous stream, which is saved on submit."""
    _attach_player(mass)

    step = await _pick(mass, "pause_between_tracks")

    assert step.type == FlowStepType.FORM
    assert step.step_id == "pause_between_tracks"
    assert step.entries[0].key == CONF_CONTINUOUS_STREAM_HINT
    assert _setting_entries(step) == {CONF_PLAYBACK_METHOD: "continuous"}
    finish = await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert finish.step_id == PLAYER_SAVED_STEP_ID
    assert await _value(mass, PLAYER_ID, CONF_PLAYBACK_METHOD) == "continuous"


async def test_pause_between_tracks_on_a_continuous_stream_reports(mass: MusicAssistant) -> None:
    """A player that plays a continuous stream already goes to the report."""
    _attach_player(mass)
    await mass.config.save_player_config(PLAYER_ID, {CONF_PLAYBACK_METHOD: "continuous"})

    step = await _pick(mass, "pause_between_tracks")

    assert step.type == FlowStepType.FINISH
    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["problem"] == "pause_between_tracks"
    assert step.result["summary"] == "A pause or stop between tracks"
    assert "Playback method: Continuous stream" in step.result["details"]


async def test_output_protocol_proposes_the_next_protocol_and_saves_it(
    mass: MusicAssistant,
) -> None:
    """A player with another output is offered to play through it, and then through the first."""
    player, _ = _attach_player(mass)
    _attach_dlna(mass, player)

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    problems = next(entry for entry in step.entries if entry.key == CONF_PROBLEM)
    assert [option.value for option in problems.options] == [
        "no_sound",
        "dropouts",
        "pause_between_tracks",
        "output_protocol",
        "not_updating",
        "not_listed",
    ]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PROBLEM: "output_protocol"})

    assert step.type == FlowStepType.FORM
    assert step.step_id == "output_protocol"
    assert step.entries[0].key == CONF_OUTPUT_PROTOCOL_HINT
    # the user can pick any of the outputs, starting from the next one
    assert _setting_entries(step) == {CONF_PREFERRED_OUTPUT_PROTOCOL: "dlna_1"}
    output = next(entry for entry in step.entries if entry.key == CONF_PREFERRED_OUTPUT_PROTOCOL)
    assert [option.value for option in output.options] == ["native", "dlna_1"]
    finish = await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert finish.type == FlowStepType.FINISH
    assert finish.step_id == PLAYER_SAVED_STEP_ID
    assert await _value(mass, PLAYER_ID, CONF_PREFERRED_OUTPUT_PROTOCOL) == "dlna_1"
    # playing through DLNA now, it offers the native protocol
    step = await _pick(mass, "output_protocol")

    assert _setting_entries(step) == {CONF_PREFERRED_OUTPUT_PROTOCOL: "native"}


@pytest.mark.parametrize("other_output", [False, True])
async def test_output_protocol_without_another_protocol_is_not_offered(
    mass: MusicAssistant, other_output: bool
) -> None:
    """A player without another output it can play through now is not offered the card."""
    player, _ = _attach_player(mass)
    if other_output:
        dlna = _attach_dlna(mass, player)
        dlna._attr_available = False
        player.refresh_state(signal_event=False)

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    problems = next(entry for entry in step.entries if entry.key == CONF_PROBLEM)
    assert "output_protocol" not in [option.value for option in problems.options]


async def test_output_protocol_leaves_the_group_leader_alone(mass: MusicAssistant) -> None:
    """The output is the choice of the player itself, so a group leader keeps its own."""
    leader, leader_protocol = _attach_player(
        mass, player_id=LEADER_ID, protocol_id="leader_1", name="Living room"
    )
    player, _ = _attach_player(mass)
    _attach_dlna(mass, player)
    leader_protocol._attr_group_members = ["leader_1", "own_1"]
    leader.refresh_state(signal_event=False)
    player.refresh_state(signal_event=False)
    assert player.synced_to == LEADER_ID

    step = await _pick(mass, "output_protocol")

    assert CONF_GROUP_LEADER_NOTE not in [entry.key for entry in step.entries]
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert await _value(mass, PLAYER_ID, CONF_PREFERRED_OUTPUT_PROTOCOL) == "dlna_1"
    assert await _value(mass, LEADER_ID, CONF_PREFERRED_OUTPUT_PROTOCOL) == "native"


async def test_not_listed_reports_the_player_without_its_name(mass: MusicAssistant) -> None:
    """A problem that is not listed goes to the report, whose details never name the player."""
    _, protocol = _attach_player(mass)

    step = await _pick_delivery(mass, DELIVERY_REPORT)

    assert step.type == FlowStepType.FINISH
    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert set(step.result) == {
        "player_id",
        "domain",
        "instance_id",
        "problem",
        "summary",
        "details",
        "description",
        "ai_analysis",
    }
    assert step.result["player_id"] == PLAYER_ID
    assert step.result["domain"] == "test_players"
    assert step.result["instance_id"] == ""
    assert step.result["problem"] == ""
    assert step.result["summary"] == ""
    details = step.result["details"]
    assert details.splitlines() == [
        "Device: Test Manufacturer Test Model",
        f"Plays through: {protocol.provider.manifest.name}",
        "Playback quality: Lossless, uncompressed",
        "Playback quality for radio: Follow the station",
        "Playback quality for live sources: Same as playback quality",
        "Playback method: Track by track, queued on the player",
    ]
    assert PLAYER_NAME not in details
    cast("AsyncMock", mass.players.on_player_config_change).assert_not_awaited()
    # the texts of the step resolve under the config controller
    token = TRANSLATION_RESOLVER.set(partial(mass.translations.get_translation, locale="en"))
    try:
        assert step.to_dict()["title"] == "Report the problem"
    finally:
        TRANSLATION_RESOLVER.reset(token)


async def test_not_listed_asks_first_whether_to_report_or_to_try(mass: MusicAssistant) -> None:
    """A player that fetches its audio can try other delivery options; reporting comes first."""
    _attach_player(mass)

    step = await _pick(mass, "not_listed")

    assert step.type == FlowStepType.FORM
    assert step.step_id == DELIVERY_ACTION_STEP_ID
    (entry,) = step.entries
    # a client submits such a step on the pick itself
    assert entry.required
    assert entry.expanded_options
    assert [option.value for option in entry.options] == [DELIVERY_REPORT, DELIVERY_TRY]


@pytest.mark.parametrize("own_protocol", ["fed its audio", "of a group"])
async def test_a_player_without_delivery_options_goes_right_to_the_report(
    mass: MusicAssistant, own_protocol: str
) -> None:
    """A player that fetches no stream by its own playback quirks is asked nothing extra."""
    protocol_class = _PushedProtocol if own_protocol == "fed its audio" else MockProtocol
    _, protocol = _attach_player(mass, protocol_class)
    if own_protocol == "of a group":
        protocol._attr_role = ProtocolRole.VIRTUAL

    step = await _pick(mass, "not_listed")

    assert step.step_id == REPORT_STEP_ID


def test_every_delivery_option_has_a_label_and_a_description() -> None:
    """Each quirk a user can try is offered with a label and with what it does."""
    strings = build_translations_source()
    entry = f"core.config.config_entries.{CONF_DELIVERY_OPTIONS}"

    for quirk in PlaybackQuirk:
        assert strings[f"{entry}.options.{quirk.value}"]
        description = strings[f"{entry}.option_descriptions.{quirk.value}"]
        assert description.startswith(f"{quirk.value}: ")


async def test_delivery_options_are_tried_and_not_saved(mass: MusicAssistant) -> None:
    """The form shows the quirks in effect; what is submitted counts at once, for this run only."""
    _, protocol = _attach_player(mass, _FileProtocol)
    config = await mass.config.get_player_config(PLAYER_ID)

    step = await _pick_delivery(mass, DELIVERY_TRY)

    assert step.type == FlowStepType.FORM
    assert step.step_id == DELIVERY_OPTIONS_STEP_ID
    assert step.last_step
    assert [entry.key for entry in step.entries] == [CONF_DELIVERY_HINT, CONF_DELIVERY_OPTIONS]
    options = step.entries[1]
    assert options.multi_value
    assert options.value == ["fetches_files"]
    assert [option.value for option in options.options] == [
        "fetches_files",
        "requires_complete_files",
        "requires_content_length",
        "requires_zero_wav_data_size",
        "requires_content_range",
    ]
    finish = await mass.config.submit_setup_flow(
        step.flow_id, {CONF_DELIVERY_OPTIONS: ["fetches_files", "requires_zero_wav_data_size"]}
    )

    assert finish.type == FlowStepType.FINISH
    assert finish.step_id == DELIVERY_TRIED_STEP_ID
    assert finish.result == {"player_id": PLAYER_ID}
    assert protocol.playback_quirks == {
        PlaybackQuirk.FETCHES_FILES,
        PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE,
    }
    assert (await mass.config.get_player_config(PLAYER_ID)).to_dict() == config.to_dict()


@pytest.mark.parametrize(
    ("protocol_class", "tried", "gets_parts"),
    [
        (_FileProtocol, ["fetches_files", "requires_content_range"], True),
        (_FilePartProtocol, ["fetches_files"], False),
    ],
    ids=["switched_on", "switched_off"],
)
async def test_a_stream_as_a_part_of_a_file_is_switched_on_and_off(
    mass: MusicAssistant, protocol_class: type[MockProtocol], tried: list[str], gets_parts: bool
) -> None:
    """A player without the option can try it, and a player that has it can try without."""
    _, protocol = _attach_player(mass, protocol_class)

    finish = await _try_quirks(mass, tried)

    assert finish.step_id == DELIVERY_TRIED_STEP_ID
    assert (PlaybackQuirk.REQUIRES_CONTENT_RANGE in protocol.playback_quirks) is gets_parts


async def test_a_player_gets_the_delivery_option_that_only_its_provider_acts_on(
    mass: MusicAssistant,
) -> None:
    """An option that does nothing for most players is offered where it does something."""
    _attach_player(mass, _KeepsNextTrackProtocol)

    step = await _pick_delivery(mass, DELIVERY_TRY)

    options = step.entries[1]
    assert options.value == ["keeps_old_next_track"]
    assert [option.value for option in options.options] == [quirk.value for quirk in PlaybackQuirk]


@pytest.mark.parametrize("emptied", [[], None])
async def test_the_only_delivery_option_of_a_player_can_be_taken_out(
    mass: MusicAssistant, emptied: list[str] | None
) -> None:
    """An emptied choice is no quirk at all, both as an empty list and as a cleared value."""
    _, protocol = _attach_player(mass, _FileProtocol)
    step = await _pick_delivery(mass, DELIVERY_TRY)
    # what a client puts back for an emptied choice
    assert step.entries[1].default_value == []

    finish = await mass.config.submit_setup_flow(step.flow_id, {CONF_DELIVERY_OPTIONS: emptied})

    assert finish.step_id == DELIVERY_TRIED_STEP_ID
    assert protocol.playback_quirks == set()


async def test_tried_delivery_options_are_shown_and_put_back(mass: MusicAssistant) -> None:
    """While options are tried the form shows them, and the user can go back to the normal ones."""
    _, protocol = _attach_player(mass, _FileProtocol)
    await _try_quirks(mass, ["requires_content_length"])

    step = await _pick(mass, "not_listed")
    assert [option.value for option in step.entries[0].options] == [
        DELIVERY_REPORT,
        DELIVERY_TRY,
        DELIVERY_RESET,
    ]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_DELIVERY_ACTION: DELIVERY_TRY})
    assert step.entries[1].value == ["requires_content_length"]
    finish = await _pick_delivery(mass, DELIVERY_RESET)

    assert finish.step_id == DELIVERY_RESET_STEP_ID
    assert protocol.playback_quirks == {PlaybackQuirk.FETCHES_FILES}
    step = await _pick(mass, "not_listed")
    assert DELIVERY_RESET not in [option.value for option in step.entries[0].options]


async def test_picking_the_normal_delivery_options_ends_the_try(mass: MusicAssistant) -> None:
    """Exactly the options a player normally has put it back to normal."""
    _, protocol = _attach_player(mass, _FileProtocol)
    await _try_quirks(mass, [])

    finish = await _try_quirks(mass, ["fetches_files"])

    assert finish.step_id == DELIVERY_RESET_STEP_ID
    assert mass.players.get_playback_quirks_override(protocol.protocol_id) is None


async def test_the_report_names_the_delivery_options_that_are_tried(mass: MusicAssistant) -> None:
    """The details tell what is switched on and off against the normal options of the player."""
    _, protocol = _attach_player(mass, _FileProtocol)
    await _try_quirks(mass, ["requires_zero_wav_data_size", "requires_content_length"])

    step = await _pick_delivery(mass, DELIVERY_REPORT)

    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["details"].splitlines()[:4] == [
        "Device: Test Manufacturer Test Model",
        f"Plays through: {protocol.provider.manifest.name}",
        "Delivery options switched on to try: requires_content_length, requires_zero_wav_data_size",
        "Delivery options switched off to try: fetches_files",
    ]
    assert PLAYER_NAME not in step.result["details"]


async def test_a_synced_player_is_pointed_to_its_leader_for_delivery_options(
    mass: MusicAssistant,
) -> None:
    """A synced player has nothing to try: the leader fetches the audio of the group."""
    _attach_synced_player(mass)

    step = await _pick(mass, "not_listed")

    assert [entry.key for entry in step.entries] == [
        CONF_DELIVERY_LEADER_NOTE,
        CONF_DELIVERY_ACTION,
    ]
    note, action = step.entries
    assert note.translation_params == ["Living room"]
    assert [option.value for option in action.options] == [DELIVERY_REPORT]


async def test_a_synced_player_stops_only_its_own_try(mass: MusicAssistant) -> None:
    """A player that joined a group during its try can end it, which leaves the leader's alone."""
    protocol, leader_protocol = _attach_synced_player(mass)
    tried = {PlaybackQuirk.REQUIRES_CONTENT_LENGTH}
    for target in (protocol, leader_protocol):
        await mass.players.override_playback_quirks(target, tried)
    assert await _delivery_actions(mass) == [DELIVERY_REPORT, DELIVERY_RESET]

    finish = await _pick_delivery(mass, DELIVERY_RESET)

    assert finish.step_id == DELIVERY_RESET_STEP_ID
    assert protocol.playback_quirks == set()
    assert leader_protocol.playback_quirks == tried


async def test_a_try_of_the_leader_leaves_its_member_alone(mass: MusicAssistant) -> None:
    """The troubleshooter of the leader changes the leader only."""
    protocol, leader_protocol = _attach_synced_player(mass)

    finish = await _try_quirks(mass, ["requires_content_length"], LEADER_ID)

    assert finish.step_id == DELIVERY_TRIED_STEP_ID
    assert leader_protocol.playback_quirks == {PlaybackQuirk.REQUIRES_CONTENT_LENGTH}
    assert mass.players.get_playback_quirks_override(protocol.protocol_id) is None


async def test_a_leader_can_stop_its_try_after_the_member_left(mass: MusicAssistant) -> None:
    """The try stays with the leader, which can end it, and nothing of it is on the member."""
    _, leader_protocol = _attach_synced_player(mass)
    await _try_quirks(mass, [], LEADER_ID)
    _set_synced(mass, leader_protocol, synced=False)

    assert await _delivery_actions(mass) == [DELIVERY_REPORT, DELIVERY_TRY]
    assert DELIVERY_RESET in await _delivery_actions(mass, LEADER_ID)
    await _pick_delivery(mass, DELIVERY_RESET, LEADER_ID)

    assert leader_protocol.playback_quirks == {PlaybackQuirk.FETCHES_FILES}


async def test_the_report_of_a_synced_player_names_what_its_leader_tries(
    mass: MusicAssistant,
) -> None:
    """What is tried on the leader is in the report of the player, without the leader's name."""
    _attach_synced_player(mass)
    await _try_quirks(mass, ["requires_content_length"], LEADER_ID)

    step = await _pick_delivery(mass, DELIVERY_REPORT)

    assert step.result is not None
    assert _delivery_lines(step.result["details"]) == [
        "Delivery options switched on to try on the group leader: requires_content_length",
        "Delivery options switched off to try on the group leader: fetches_files",
    ]
    assert "Living room" not in step.result["details"]


async def test_the_report_of_a_synced_player_does_not_repeat_what_its_leader_tries(
    mass: MusicAssistant,
) -> None:
    """The leader has no lines of its own when the same is tried on it as on the player."""
    protocol, leader_protocol = _attach_synced_player(mass, _FileProtocol)
    for target in (protocol, leader_protocol):
        await mass.players.override_playback_quirks(
            target, {PlaybackQuirk.FETCHES_FILES, PlaybackQuirk.REQUIRES_CONTENT_LENGTH}
        )

    step = await _pick_delivery(mass, DELIVERY_REPORT)

    assert step.result is not None
    assert _delivery_lines(step.result["details"]) == [
        "Delivery options switched on to try: requires_content_length"
    ]


async def test_protocol_problem_lets_the_user_set_its_delay(mass: MusicAssistant) -> None:
    """A problem the protocol declares offers its setting at the current value, which is saved."""
    _, protocol = _attach_player(mass, _OutOfSyncProtocol)

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    problems = next(entry for entry in step.entries if entry.key == CONF_PROBLEM)
    assert [option.value for option in problems.options] == [
        "no_sound",
        "dropouts",
        "pause_between_tracks",
        PROBLEM_OUT_OF_SYNC,
        "not_updating",
        "not_listed",
    ]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PROBLEM: PROBLEM_OUT_OF_SYNC})

    assert step.step_id == "change_settings"
    # the protocol explains its own setting
    assert step.entries[0].key == f"troubleshoot_{PROBLEM_OUT_OF_SYNC}"
    assert step.entries[0].translation_owner == protocol.translation_owner
    assert _setting_entries(step) == {CONF_SYNC_ADJUST: 0}
    finish = await mass.config.submit_setup_flow(step.flow_id, {CONF_SYNC_ADJUST: 40})

    assert finish.step_id == PLAYER_SAVED_STEP_ID
    assert await _value(mass, PLAYER_ID, CONF_SYNC_ADJUST) == 40


async def test_protocol_problem_with_its_value_in_effect_reports(mass: MusicAssistant) -> None:
    """A declared problem whose proposed value is in effect already goes to the report."""
    _, protocol = _attach_player(mass, _OutOfSyncProtocol)
    cast("_OutOfSyncProtocol", protocol).proposed_delay = 0

    step = await _pick(mass, PROBLEM_OUT_OF_SYNC)

    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["problem"] == PROBLEM_OUT_OF_SYNC
    # a problem the troubleshooter shares between protocols has its label in the common strings
    assert step.result["summary"] == "Out of sync with other players or the TV"
    assert "Audio synchronization delay correction: 0" in step.result["details"]


async def test_protocol_problem_with_a_handover_finishes_on_its_step(mass: MusicAssistant) -> None:
    """A declared problem with a hand-over offers it as a choice, which ends the flow unsaved."""
    _, protocol = _attach_player(mass, _OutOfSyncProtocol)
    cast("_OutOfSyncProtocol", protocol).handover_step_id = HANDOVER_STEP_ID

    step = await _pick(mass, PROBLEM_OUT_OF_SYNC)

    assert step.step_id == DECLARED_FIX_STEP_ID
    # one entry of cards, so a client goes on at a tap; the protocol labels them
    (fix,) = step.entries
    assert fix.key == FIX_KEY
    assert fix.expanded_options
    assert fix.translation_owner == protocol.translation_owner
    assert [option.value for option in fix.options] == [HANDOVER_STEP_ID, DECLARED_PROBLEM_STEP_ID]
    finish = await mass.config.submit_setup_flow(step.flow_id, {FIX_KEY: HANDOVER_STEP_ID})

    assert finish.type == FlowStepType.FINISH
    assert finish.step_id == HANDOVER_STEP_ID
    assert finish.result == {"player_id": PLAYER_ID}
    # the protocol has the texts of its own step
    assert finish.translation_owner == protocol.translation_owner
    assert await _value(mass, PLAYER_ID, CONF_SYNC_ADJUST) == 0


async def test_protocol_problem_with_a_handover_still_sets_its_delay(mass: MusicAssistant) -> None:
    """Picking the settings over the hand-over offers and saves them as without one."""
    _, protocol = _attach_player(mass, _OutOfSyncProtocol)
    cast("_OutOfSyncProtocol", protocol).handover_step_id = HANDOVER_STEP_ID

    step = await _pick(mass, PROBLEM_OUT_OF_SYNC)
    step = await mass.config.submit_setup_flow(step.flow_id, {FIX_KEY: DECLARED_PROBLEM_STEP_ID})

    assert step.step_id == DECLARED_PROBLEM_STEP_ID
    assert step.entries[0].key == f"troubleshoot_{PROBLEM_OUT_OF_SYNC}"
    assert _setting_entries(step) == {CONF_SYNC_ADJUST: 0}
    finish = await mass.config.submit_setup_flow(step.flow_id, {CONF_SYNC_ADJUST: 40})

    assert finish.step_id == PLAYER_SAVED_STEP_ID
    assert finish.translation_owner == "core.config"
    assert await _value(mass, PLAYER_ID, CONF_SYNC_ADJUST) == 40


async def test_last_used_protocol_is_troubleshot_once_idle(mass: MusicAssistant) -> None:
    """An idle player is troubleshot for the protocol it played through last, until it is gone."""
    player, _ = _attach_player(mass)
    attach_on_config(
        mass,
        "dlna",
        "dlna_1",
        PLAYER_NAME,
        role=ProtocolRole.AUDIO,
        player=player,
        features=set(FEATURES),
    )
    mass.config.create_protocol_record(
        "dlna_1", provider="dlna", player_id=PLAYER_ID, role=ProtocolRole.AUDIO, default_name=None
    )
    player.refresh_state(signal_event=False)
    player.set_active_output_protocol("dlna_1")
    player.set_active_output_protocol(None)
    key = f"dlna_1{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_QUALITY}"

    step = await _pick(mass, "dropouts")

    assert player.active_output_protocol is None
    assert _setting_entries(step) == {key: "compressed"}
    player.remove_protocol("dlna_1")
    assert player.last_output_protocol is None


async def test_describe_offers_the_suggested_player_settings(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt holds the device and settings without the name, and the suggestion is saved."""
    ai_query = use_ai_engine(mass, monkeypatch, QUALITY_REPLY)
    _, protocol = _attach_player(mass)
    try:
        raise ConnectionError("reset")  # noqa: TRY301 - an error the provider of the player logs
    except ConnectionError:
        protocol.provider.logger.exception("%s lost its connection", PLAYER_NAME)

    step = await _describe(mass)

    prompt = _sent_prompt(ai_query)
    assert "Device: Test Manufacturer Test Model" in prompt
    assert f'- key "{CONF_PLAYBACK_QUALITY}" (Playback quality): "lossless_uncompressed"' in prompt
    assert re.search(r"<player-\w{8}> lost its connection", prompt)
    assert PLAYER_NAME not in prompt
    assert step.step_id == "ai_answer"
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AI_ACTION: "apply"})

    assert step.step_id == "ai_change_settings"
    assert _setting_entries(step) == {CONF_PLAYBACK_QUALITY: "compressed"}
    step = await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))

    assert step.step_id == PLAYER_SAVED_STEP_ID
    assert await _value(mass, PLAYER_ID, CONF_PLAYBACK_QUALITY) == "compressed"


async def test_describe_reports_the_player_with_the_description(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A described problem is reported with the details of the player, never its name."""
    use_ai_engine(mass, monkeypatch, "Restart the player.")
    _attach_player(mass)
    step = await _describe(mass)

    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AI_ACTION: "report"})

    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["player_id"] == PLAYER_ID
    assert step.result["details"].startswith("Device: Test Manufacturer Test Model")
    assert step.result["description"] == "It stutters"
    assert PLAYER_NAME not in step.result["details"]


async def test_describe_names_the_settings_of_another_protocol_by_their_key(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings of the protocol the player plays through replace those of its own protocol."""
    ai_query = use_ai_engine(mass, monkeypatch, QUALITY_REPLY)
    player, _ = _attach_player(mass)
    attach_on_config(
        mass,
        "dlna",
        "dlna_1",
        PLAYER_NAME,
        role=ProtocolRole.AUDIO,
        player=player,
        features=set(FEATURES),
    )
    mass.config.create_protocol_record(
        "dlna_1", provider="dlna", player_id=PLAYER_ID, role=ProtocolRole.AUDIO, default_name=None
    )
    player.refresh_state(signal_event=False)
    player.set_active_output_protocol("dlna_1")
    key = f"dlna_1{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_QUALITY}"

    step = await _describe(mass)

    prompt = _sent_prompt(ai_query)
    assert prompt.count(f'- key "{CONF_PLAYBACK_QUALITY}"') == 1
    assert CONF_PROTOCOL_KEY_SPLITTER not in prompt
    assert "Plays through: Mock Dlna" in prompt
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AI_ACTION: "report"})

    # the analysis names the setting by its label, never by the key with the id of the device
    assert step.result is not None
    assert step.result["ai_analysis"] == (
        "Wi-Fi too slow.\n\nSuggested settings:\n- Playback quality: High quality, compressed"
    )
    assert key not in step.result["ai_analysis"]


@pytest.mark.parametrize(
    ("rides_on", "prefix"), [("own_1", ""), ("dlna_1", f"dlna_1{CONF_PROTOCOL_KEY_SPLITTER}")]
)
async def test_describe_shows_the_quality_a_bridge_follows(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, rides_on: str, prefix: str
) -> None:
    """The engine sees the quality of the protocol the bridge rides on, and its change goes there."""
    ai_query = use_ai_engine(mass, monkeypatch, QUALITY_REPLY)
    player, _ = _attach_player(mass)
    _attach_dlna(mass, player)
    await _attach_bridge(mass, player, rides_on)
    key = f"{prefix}{CONF_PLAYBACK_QUALITY}"
    # tells it apart from the quality of the bridge and of the other protocol
    await mass.config.save_player_config(PLAYER_ID, {key: "lossless_compressed"})

    step = await _describe(mass)

    prompt = _sent_prompt(ai_query)
    assert f'- key "{CONF_PLAYBACK_QUALITY}" (Playback quality): "lossless_compressed"' in prompt
    assert "Plays through: Mock Sendspin" in prompt
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AI_ACTION: "apply"})
    assert _setting_entries(step) == {key: "compressed"}
    await mass.config.submit_setup_flow(step.flow_id, _setting_entries(step))
    assert await _value(mass, PLAYER_ID, key) == "compressed"


async def test_describe_shows_the_own_quality_of_a_bridge_that_follows_none(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The protocol such a bridge rides on is left alone."""
    use_ai_engine(mass, monkeypatch, QUALITY_REPLY)
    player, _ = _attach_player(mass)
    await _attach_bridge(mass, player, "own_1", _OwnQualityBridgeProtocol)

    step = await _describe(mass)

    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AI_ACTION: "apply"})
    key = f"bridge_1{CONF_PROTOCOL_KEY_SPLITTER}{CONF_PLAYBACK_QUALITY}"
    assert _setting_entries(step) == {key: "compressed"}


async def _describe(mass: MusicAssistant) -> SetupFlowStep:
    """Start the troubleshooter of the player, describe the problem and await the answer."""
    step = await _pick(mass, "describe")
    assert step.step_id == "describe"
    flow = mass.config._setup_flows[step.flow_id]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_DESCRIPTION: "It stutters"})
    for _ in range(100):
        if step.type != FlowStepType.PROGRESS:
            break
        await asyncio.sleep(0.01)
        step = cast("SetupFlowStep", flow.session.current_step)
    return step


def _sent_prompt(ai_query: AsyncMock) -> str:
    """Return the prompt the AI engine was asked last."""
    assert ai_query.await_args is not None
    return cast("str", ai_query.await_args.args[0])
