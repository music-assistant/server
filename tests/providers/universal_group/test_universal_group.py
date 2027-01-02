"""
Tests for the Universal Group Player lifecycle.

Mirrors the structure of ``tests/providers/sync_group/test_sync_group.py`` but covers the
multicast-stream variant (Universal Group). The new lifecycle replaces the
mandatory power control with form-on-play, dissolve-on-stop, and a debounced
idle grace window; these tests pin that behavior in place.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from functools import partial
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from urllib.parse import parse_qsl

import pytest
from aiohttp import HttpVersion, HttpVersion10, HttpVersion11, web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.config_entries import ConfigEntry, PlayerConfig
from music_assistant_models.constants import (
    PLAYER_CONTROL_FAKE,
    PLAYER_CONTROL_NATIVE,
    PLAYER_CONTROL_NONE,
)
from music_assistant_models.dsp import AudioChannel, DSPConfig
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.errors import (
    AudioError,
    PlayerUnavailableError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from music_assistant_models.player_control import PlayerControl
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import (
    CONF_GROUP_MEMBERS,
    CONF_PLAY_MEDIA_OVERRIDES_GROUP,
    CONF_PLAYBACK_QUALITY,
    CONF_POWER_CONTROL,
    CONF_POWER_CONTROL_CUTS_POWER,
    PlaybackQuality,
)
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import handle_play_action
from music_assistant.controllers.player_queues.state import PlayAction, PlayerQueueData
from music_assistant.controllers.players import PlayerController
from music_assistant.controllers.players import locks as players_locks
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_processing import AudioOutputPlan
from music_assistant.controllers.streams.constants import PacingProfile
from music_assistant.helpers.audio import get_mime_type
from music_assistant.mass import MusicAssistant
from music_assistant.models.player import Player
from music_assistant.models.player_protocol import (
    Delivery,
    PlayableFormat,
    PlaybackQuirk,
    PlayerProtocol,
)
from music_assistant.providers.universal_group.constants import UGP_STREAM_CODECS
from music_assistant.providers.universal_group.player import UniversalGroupPlayer
from tests.common import (
    MockProtocol,
    MockProvider,
    UnlinkedQueueIds,
    attach_mock,
    make_player_state,
    mock_player_mass,
    record_lock_waits,
    virtual_loop_clock,
)

GROUP_PROTOCOL_ID = "ugp_test"

# the lock budget of the tests that wait for a real player lock, in seconds
LOCK_BUDGET = 0.25
# a group created after the player split: its player has an id of its own
GROUP_PLAYER_ID = "pl_ugp_test"
# the PCM a playing group shares with its members
PIVOT_FORMAT = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32)


def _noop_context() -> AsyncMock:
    """Return an async context manager that does nothing and lets exceptions through."""
    ctx = AsyncMock()
    ctx.__aenter__.return_value = None
    ctx.__aexit__.return_value = False
    return ctx


def _make_mock_mass() -> MagicMock:
    """Create a mocked MusicAssistant whose players controller looks players up for real."""
    mass = mock_player_mass()
    players = mass.players
    players._handle_cmd_stop = AsyncMock()
    players._handle_play_media = AsyncMock()
    players._handle_set_members = AsyncMock()
    players.cmd_power = AsyncMock()
    players._handle_cmd_power = AsyncMock()
    players.iter_group_members = MagicMock(return_value=[])
    players.get_player_lock = MagicMock(return_value=_noop_context())
    players.get_group_and_player_lock = MagicMock(return_value=_noop_context())
    players.wait_for_player_update = MagicMock(return_value=_noop_context())
    # the real routing: through the sync leader, or from the member's own side
    players._detach_member = partial(PlayerController._detach_member, players)
    mass.streams = MagicMock()
    mass.streams.base_url = "http://test"
    mass.streams.register_dynamic_route = MagicMock(return_value=lambda: None)
    mass.streams.get_stream = MagicMock(return_value=MagicMock())

    # mass.create_task must return a real asyncio.Task so callers that do
    # `await asyncio.wait([task])` (TaskManager.__aexit__) don't hang on a
    # MagicMock that pretends to be a task. We wrap coroutines into real
    # tasks; the underlying mocked methods (_handle_play_media, etc.)
    # resolve immediately, so the tasks complete fast.
    def _create_task(target: Any, *_args: Any, **_kwargs: Any) -> asyncio.Task[Any]:
        if asyncio.iscoroutine(target):
            return asyncio.ensure_future(target)

        # not a coroutine - return a finished task so callers can still
        # treat it as awaitable / cancellable.
        async def _noop() -> None:
            return None

        return asyncio.ensure_future(_noop())

    mass.create_task = MagicMock(side_effect=_create_task)
    return mass


def _make_ugp(
    mass: MagicMock, *, dynamic: bool = False, members: list[str] | None = None
) -> UniversalGroupPlayer:
    """
    Create a UniversalGroupPlayer, attached to a player whose id differs from the protocol id.

    :param dynamic: Whether the group allows changing its members.
    :param members: The configured members.
    """
    provider = MockProvider("universal_group", instance_id="universal_group", mass=mass)
    values: dict[str, Any] = {"group_members": list(members or []), "dynamic_members": dynamic}
    mass.config.get_base_protocol_config.return_value = MagicMock(
        default_name="Test UGP",
        get_value=lambda key, default=None: values.get(key, default),
    )
    ugp = UniversalGroupPlayer(provider, GROUP_PROTOCOL_ID)  # type: ignore[arg-type]
    player = Player(
        mass,
        GROUP_PLAYER_ID,
        PlayerConfig(
            values={},
            provider=provider.instance_id,
            player_id=GROUP_PLAYER_ID,
            default_name="Test UGP",
            player_type=PlayerType.GROUP,
        ),
    )
    mass.players._players[GROUP_PLAYER_ID] = player
    mass.players._protocols[GROUP_PROTOCOL_ID] = ugp
    player.add_protocol(ugp, ProtocolRole.VIRTUAL)
    ugp.set_player(player)
    player.set_initialized()
    ugp._cache.clear()
    return ugp


def _make_member(
    mass: MagicMock,
    player_id: str,
    *,
    powered: bool = True,
    available: bool = True,
    active_group: str | None = None,
    synced_to: str | None = None,
    playback_state: PlaybackState = PlaybackState.IDLE,
    player_type: PlayerType = PlayerType.PLAYER,
    protocol_class: type[MockProtocol] = MockProtocol,
) -> Player:
    """Create a member player with a native protocol that can power its device."""
    if not isinstance(provider := getattr(mass, "member_provider", None), MockProvider):
        provider = mass.member_provider = MockProvider("sonos", instance_id="sonos", mass=mass)
    player, protocol = attach_mock(
        provider,
        f"sonos_{player_id}",
        player_id,
        player_id=player_id,
        player_type=player_type,
        protocol_class=protocol_class,
    )
    protocol._attr_supported_features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.POWER}
    protocol._attr_available = available
    player._cache.clear()
    player._state = make_player_state(
        player_id,
        type=player_type,
        available=available,
        powered=powered,
        active_group=active_group,
        synced_to=synced_to,
        playback_state=playback_state,
        supported_features={PlayerFeature.PLAY_MEDIA},
        power_control=player._power_control,
        output_protocols=player._output_protocols,
    )
    return player


def _switched_off_member(mass: MagicMock, player_id: str) -> Player:
    """Create a member that is switched off at its power control: available, its device away."""
    member = _make_member(mass, player_id)
    assert member.own_protocol is not None
    member.own_protocol._attr_available = False
    plug = PlayerControl(
        id=f"switch.{player_id}_plug",
        provider="hass",
        name="Plug",
        supports_power=True,
        power_state=False,
    )
    on_the_plug = {CONF_POWER_CONTROL: plug.id, CONF_POWER_CONTROL_CUTS_POWER: True}
    mass.config.get_player_value.side_effect = lambda member_id, key, default=None: (
        on_the_plug.get(key, default) if member_id == player_id else default
    )
    mass.players.get_player_control.side_effect = {plug.id: plug}.get
    member._cache.clear()
    assert member.available
    assert member.offline_by_power_control
    return member


def _group_members_of(mass: MagicMock, *members: Player) -> None:
    """Let the players controller report the given members as those of the group."""
    mass.players.iter_group_members.side_effect = lambda *_args, **_kwargs: iter(members)


def _set_playback_quality(member: Player, quality: PlaybackQuality) -> None:
    """Store a playback quality on the protocol that renders the member."""
    protocol = member.resolve_output_protocol()
    assert protocol is not None
    protocol.config.values[CONF_PLAYBACK_QUALITY] = ConfigEntry(
        key=CONF_PLAYBACK_QUALITY, type=ConfigEntryType.STRING, value=quality.value
    )


def _real_output_formats(mass: MagicMock) -> None:
    """Let the streams controller work out output formats for real, every player in stereo."""
    mass.streams.audio = StreamsAudio(mass)
    mass.config.get_protocol_value.side_effect = lambda _protocol_id, _key, default=None: default


async def _serve_member(
    mass: MagicMock,
    ugp: UniversalGroupPlayer,
    url: str,
    stream_kwargs: dict[str, Any] | None = None,
) -> tuple[AudioFormat, dict[str, str]]:
    """
    Serve the stream of a playing group for the given url and return what the member gets.

    :param url: The path and query a member asks the stream for.
    :param stream_kwargs: Collects the other arguments the stream of the member is asked with.
    :return: The format the stream is encoded in and the headers of the response.
    """
    _real_output_formats(mass)
    encoded: list[AudioFormat] = []

    async def _audio(output_format: AudioFormat, **kwargs: Any) -> AsyncIterator[bytes]:
        encoded.append(output_format)
        if stream_kwargs is not None:
            stream_kwargs.update(kwargs)
        yield b"audio"

    ugp.stream = MagicMock(
        done=False,
        input_format=PIVOT_FORMAT,
        base_pcm_format=PIVOT_FORMAT,
        queue_id=None,
        session_id=None,
        get_stream=_audio,
    )
    path, _, query = url.partition("?")
    request = MagicMock(path=path, query=dict(parse_qsl(query)), method="GET")
    with (
        patch.object(
            mass.streams.audio,
            "get_player_output_plan",
            return_value=MagicMock(filter_params=[]),
        ),
        patch(
            "music_assistant.providers.universal_group.player.web.StreamResponse",
            return_value=MagicMock(prepare=AsyncMock(), write=AsyncMock()),
        ) as response,
    ):
        await ugp._serve_ugp_stream(request)
    assert len(encoded) == 1
    return encoded[0], response.call_args.kwargs["headers"]


class _LockedProtocol(MockProtocol):
    """Protocol that refuses grouping (e.g. a station that only plays its own queue)."""

    @property
    def grouping_locked(self) -> bool:
        """Return True to keep this player out of groups."""
        return True


async def test_config_members_exclude_groups_and_unknown_players() -> None:
    """Only known non-group player types should be offered as universal group members."""
    mass = _make_mock_mass()
    ugp = _make_ugp(mass)
    players = [
        _make_member(mass, "speaker"),
        _make_member(mass, "light", player_type=PlayerType.LIGHT),
        _make_member(mass, "visualizer", player_type=PlayerType.VISUALIZER),
        _make_member(mass, "display", player_type=PlayerType.DISPLAY),
        _make_member(mass, "capture-only", player_type=PlayerType.UNKNOWN),
    ]
    assert ugp.player is not None
    mass.players.all_players.return_value = [*players, ugp.player]

    entries = await ugp.get_config_entries()
    members_entry = next(entry for entry in entries if entry.key == CONF_GROUP_MEMBERS)

    assert {option.value for option in members_entry.options} == {
        "speaker",
        "light",
        "visualizer",
        "display",
    }


async def test_config_members_exclude_grouping_locked_players() -> None:
    """Grouping-locked players and source players should not be offered as new members."""
    mass = _make_mock_mass()
    ugp = _make_ugp(mass)
    players = [
        _make_member(mass, "speaker"),
        _make_member(mass, "source-only", player_type=PlayerType.SOURCE),
        _make_member(mass, "locked-station", protocol_class=_LockedProtocol),
    ]
    assert ugp.player is not None
    mass.players.all_players.return_value = [*players, ugp.player]

    entries = await ugp.get_config_entries()
    members_entry = next(entry for entry in entries if entry.key == CONF_GROUP_MEMBERS)

    assert {option.value for option in members_entry.options} == {"speaker"}


async def test_config_members_keep_saved_grouping_locked_player() -> None:
    """Already saved members stay listed so users can see their names and remove them."""
    mass = _make_mock_mass()
    ugp = _make_ugp(mass, members=["locked-station"])
    players = [
        _make_member(mass, "speaker"),
        _make_member(mass, "locked-station", protocol_class=_LockedProtocol),
    ]
    assert ugp.player is not None
    mass.players.all_players.return_value = [*players, ugp.player]

    entries = await ugp.get_config_entries()
    members_entry = next(entry for entry in entries if entry.key == CONF_GROUP_MEMBERS)

    assert {option.value for option in members_entry.options} == {"speaker", "locked-station"}


class TestStreamRoutes:
    """The stream of the group is served under the id of its protocol while it is attached."""

    async def test_routes_exist_while_attached(self) -> None:
        """Attaching registers the routes, detaching removes them, a new attach brings them back."""
        mass = _make_mock_mass()
        unregistered: list[str] = []

        def _register(path: str, _handler: Any) -> Any:
            return lambda: unregistered.append(path)

        mass.streams.register_dynamic_route = MagicMock(side_effect=_register)
        ugp = _make_ugp(mass)
        assert ugp.player is not None
        # nothing is registered before the group is attached
        mass.streams.register_dynamic_route.assert_not_called()

        await ugp.on_attach(ugp.player)
        routes = [call.args[0] for call in mass.streams.register_dynamic_route.call_args_list]
        # one route for each codec a member can ask the stream in
        assert routes == [f"/ugp/{GROUP_PROTOCOL_ID}.{codec.value}" for codec in UGP_STREAM_CODECS]

        await ugp.on_detach()
        assert sorted(unregistered) == sorted(routes)

        await ugp.on_attach(ugp.player)
        assert mass.streams.register_dynamic_route.call_count == 2 * len(UGP_STREAM_CODECS)


class TestIsActiveSession:
    """is_active_session governs whether children report active_group to this UGP."""

    def test_dormant_group_is_not_active(self) -> None:
        """A freshly-initialized UGP has no stream and no grace task."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        assert ugp.is_active_session is False

    def test_group_with_live_stream_is_active(self) -> None:
        """A UGP with a live (not-done) stream is considered active."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock()
        ugp.stream.done = False
        assert ugp.is_active_session is True

    def test_group_with_done_stream_is_not_active(self) -> None:
        """If the stream has already ended, the session is not considered active."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock()
        ugp.stream.done = True
        assert ugp.is_active_session is False

    def test_group_in_grace_window_is_active(self) -> None:
        """While the idle-grace task is pending, the group still claims captured members."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = None
        ugp._idle_grace_task = MagicMock()
        assert ugp.is_active_session is True


class TestPowerlessLifecycle:
    """Form-on-play / dissolve-on-stop without explicit power control."""

    async def test_play_media_captures_members(self) -> None:
        """play_media should set up a stream and forward to members without a power command."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1", "m2"]
        member1 = _make_member(mass, "m1")
        member2 = _make_member(mass, "m2")
        # iter_group_members must yield the captured members after _capture_members runs
        _group_members_of(mass, member1, member2)

        with patch.object(ugp, "update_state"):
            await ugp.play_media(
                MagicMock(
                    uri="track://x",
                    source_id="src",
                    queue_session_id="session-1",
                )
            )

        assert ugp.stream is not None
        assert ugp._attr_group_members == ["m1", "m2"]
        assert mass.players._handle_play_media.await_count == 2
        for call in mass.players._handle_play_media.await_args_list:
            member_id, media = call.args
            assert media.queue_session_id == "session-1"
            # the stream is served under the protocol id; the media belongs to the queue of
            # the group's player
            assert media.uri == f"http://test/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id={member_id}"
            assert media.source_id == GROUP_PLAYER_ID
        # the stream is fetched for the group protocol
        assert mass.streams.get_stream.call_args.args[2] == GROUP_PROTOCOL_ID
        # the members are those of the group's player
        assert mass.players.iter_group_members.call_args.args[0] is ugp.player
        mass.players.get_player_lock.assert_any_call("m1", PlayerLockPurpose.PLAYBACK)
        mass.players.get_player_lock.assert_any_call("m2", PlayerLockPurpose.PLAYBACK)
        # power command was NOT used to capture the members
        mass.players.cmd_power.assert_not_awaited()

    @pytest.mark.parametrize(
        ("media_type", "pacing"),
        [
            (MediaType.FLOW_STREAM, PacingProfile.BUFFERED),
            (MediaType.RADIO, PacingProfile.RADIO),
            (MediaType.AUDIO_SOURCE, PacingProfile.LOW_LATENCY),
        ],
        ids=["queue", "radio", "live-source"],
    )
    async def test_play_media_paces_the_stream_by_the_kind_of_its_source(
        self, media_type: MediaType, pacing: PacingProfile
    ) -> None:
        """The stream of the group gets the head start of what it plays."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        _group_members_of(mass, _make_member(mass, "m1"))

        with patch.object(ugp, "update_state"):
            await ugp.play_media(
                MagicMock(
                    uri="x://y",
                    source_id="src",
                    queue_session_id="session-1",
                    media_type=media_type,
                )
            )

        assert ugp.stream is not None
        assert ugp.stream.pacing is pacing

    async def test_play_media_fails_when_no_member_can_play(self) -> None:
        """A play fails while every speaker is offline or switched off, also with a light to follow."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1", "den", "lamp"]
        ugp._attr_group_members = ["m1", "den", "lamp"]
        _make_member(mass, "m1", available=False)
        _switched_off_member(mass, "den")
        _make_member(mass, "lamp", player_type=PlayerType.LIGHT)

        with pytest.raises(PlayerUnavailableError):
            await ugp.play_media(MagicMock(uri="track://x", source_id="src"))

        assert ugp.stream is None
        assert ugp._attr_group_members == ["m1", "den", "lamp"]
        assert ugp.playback_state == PlaybackState.IDLE
        mass.streams.get_stream.assert_not_called()
        mass.players._handle_play_media.assert_not_awaited()

    async def test_a_member_that_still_needs_setup_is_not_captured(self) -> None:
        """A device that answers but still has to be set up can not take the stream of the group."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1", "unpaired"]
        member = _make_member(mass, "m1")
        unpaired = _make_member(mass, "unpaired")
        assert unpaired.own_protocol is not None
        unpaired.own_protocol._attr_needs_setup = True
        unpaired.update_state(signal_event=False, force_update=True)
        _group_members_of(mass, member)

        await ugp._capture_members()

        assert ugp._attr_group_members == ["m1"]

    async def test_a_member_that_is_switched_off_is_not_captured(self) -> None:
        """A member that is still switched off at its power control is left out of the session."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1", "den"]
        member = _make_member(mass, "m1")
        _switched_off_member(mass, "den")
        _group_members_of(mass, member)

        await ugp._capture_members()

        assert ugp._attr_group_members == ["m1"]

    async def test_play_media_releases_a_member_from_another_group(self) -> None:
        """A member another dynamic group holds is taken out of it through the controller."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        member = _make_member(mass, "m1", active_group="pl_other_group")
        other_group = _make_member(mass, "pl_other_group", player_type=PlayerType.GROUP)
        other_group.state.supported_features = {PlayerFeature.SET_MEMBERS}
        other_group.state.group_members = UniqueList(["m1", "m2"])
        _group_members_of(mass, member)

        with patch.object(ugp, "update_state"):
            await ugp.play_media(MagicMock(uri="track://x", source_id="src"))

        mass.players._handle_set_members.assert_awaited_once_with(
            other_group, player_ids_to_remove=["m1"]
        )

    async def test_play_media_releases_a_member_from_its_sync_leader(self) -> None:
        """A member synced to another player leaves that player through the controller."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        member = _make_member(mass, "m1", synced_to="leader")
        leader = _make_member(mass, "leader")
        _group_members_of(mass, member)

        with patch.object(ugp, "update_state"):
            await ugp.play_media(MagicMock(uri="track://x", source_id="src"))

        mass.players._handle_set_members.assert_awaited_once_with(
            leader, player_ids_to_remove=["m1"]
        )

    async def test_stop_releases_members_when_powerless(self) -> None:
        """stop() on a powerless UGP should tear down the stream and release members."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        stream = MagicMock()
        stream.done = False
        stream.stop = AsyncMock()
        ugp.stream = stream
        ugp._attr_group_members = ["m1"]
        ugp._attr_static_group_members = ["m1"]
        _group_members_of(mass, _make_member(mass, "m1", active_group=GROUP_PLAYER_ID))
        # _attr_powered defaults to None (no power control)
        assert ugp._attr_powered is None

        with patch.object(ugp, "update_state"):
            await ugp.stop()

        stream.stop.assert_awaited()
        mass.players._handle_cmd_stop.assert_awaited_once_with("m1")
        # session is no longer active
        assert ugp.stream is None
        # mypy narrows ugp.stream to None above; the property check below is
        # technically static after that narrowing, hence the ignore.
        assert ugp.is_active_session is False  # type: ignore[unreachable]

    async def test_stop_preserves_session_when_pinned(self) -> None:
        """stop() on a UGP pinned with Fake power should NOT reset _attr_group_members."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        stream = MagicMock()
        stream.done = False
        stream.stop = AsyncMock()
        ugp.stream = stream
        ugp._attr_group_members = ["m1", "extra"]
        ugp._attr_static_group_members = ["m1"]
        ugp._attr_powered = True  # user explicitly pinned via Fake control
        _group_members_of(mass, _make_member(mass, "m1"))

        with patch.object(ugp, "update_state"):
            await ugp.stop()

        # we keep the dynamic adds because the user is pinning this group
        assert "extra" in ugp._attr_group_members

    async def test_stop_leaves_the_group_idle_while_a_member_still_reports_playing(self) -> None:
        """A member that is slow to report its stop does not keep the stopped group playing."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        stream = MagicMock()
        stream.done = False
        stream.stop = AsyncMock()
        ugp.stream = stream
        ugp._attr_playback_state = PlaybackState.PLAYING
        slow_member = _make_member(
            mass, "m1", playback_state=PlaybackState.PLAYING, active_group=GROUP_PLAYER_ID
        )
        _group_members_of(mass, slow_member)

        with patch.object(ugp, "update_state"):
            await ugp.stop()

        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp._idle_grace_task is None


class TestSetMembers:
    """Members of a dynamic group are added and removed by player id."""

    async def test_the_player_of_the_group_can_not_be_added_to_itself(self) -> None:
        """The group's own player id is refused as a member."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, dynamic=True)

        with pytest.raises(UnsupportedFeaturedException):
            await ugp.set_members(player_ids_to_add=[GROUP_PLAYER_ID])

    async def test_a_synced_member_leaves_its_leader_before_it_joins(self) -> None:
        """A player synced to another player is detached through the controller first."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, dynamic=True)
        _make_member(mass, "m1", synced_to="leader")
        leader = _make_member(mass, "leader")

        with patch.object(ugp, "update_state"):
            await ugp.set_members(player_ids_to_add=["m1"])

        assert ugp._attr_group_members == ["m1"]
        mass.players._handle_set_members.assert_awaited_once_with(
            leader, player_ids_to_remove=["m1"]
        )

    async def test_a_playing_member_is_stopped_when_removed(self) -> None:
        """A removed member that plays the group stream is stopped by player id."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, dynamic=True)
        ugp.stream = MagicMock(done=False)
        _make_member(mass, "m1", playback_state=PlaybackState.PLAYING)
        ugp._attr_group_members = ["m1"]

        with patch.object(ugp, "update_state"):
            await ugp.set_members(player_ids_to_remove=["m1"])

        assert ugp._attr_group_members == []
        mass.players._handle_cmd_stop.assert_awaited_once_with("m1")

    async def test_an_offline_member_is_removed_without_a_stop(self) -> None:
        """A removed member that can not be reached is taken off the list and not stopped."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, dynamic=True)
        _make_member(mass, "m1", available=False, playback_state=PlaybackState.PLAYING)
        ugp._attr_group_members = ["m1"]

        with patch.object(ugp, "update_state") as update_state:
            await ugp.set_members(player_ids_to_remove=["m1"])

        assert ugp._attr_group_members == []
        mass.players._handle_cmd_stop.assert_not_awaited()
        update_state.assert_called_once()


class TestIdleGraceTimer:
    """The idle-grace timer absorbs natural PLAYING→IDLE transitions for UGP."""

    def test_grace_scheduled_on_playing_to_idle(self) -> None:
        """_set_attributes schedules a grace task on transition while stream is still live."""
        mass = _make_mock_mass()
        sentinel = MagicMock()
        mass.create_task = MagicMock(return_value=sentinel)
        ugp = _make_ugp(mass)
        # simulate a live stream and a prior PLAYING state
        ugp.stream = MagicMock()
        ugp.stream.done = False
        ugp._attr_playback_state = PlaybackState.PLAYING
        # no active children → state derives IDLE
        _group_members_of(mass)

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._idle_grace_task is sentinel
        mass.create_task.assert_called_once()

    def test_grace_not_scheduled_when_pinned(self) -> None:
        """No grace task when the user has pinned the UGP with Fake power on."""
        mass = _make_mock_mass()
        mass.create_task = MagicMock()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock()
        ugp.stream.done = False
        ugp._attr_playback_state = PlaybackState.PLAYING
        ugp._attr_powered = True  # explicit pin
        _group_members_of(mass)

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._idle_grace_task is None
        mass.create_task.assert_not_called()

    def test_grace_cancelled_on_resume(self) -> None:
        """A pending grace task is cancelled when a member resumes playback."""
        mass = _make_mock_mass()
        mass.create_task = MagicMock()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock()
        ugp.stream.done = False
        prior = MagicMock()
        prior.done.return_value = False
        ugp._idle_grace_task = prior
        ugp._attr_playback_state = PlaybackState.IDLE
        playing = _make_member(
            mass, "m1", playback_state=PlaybackState.PLAYING, active_group=GROUP_PLAYER_ID
        )
        _group_members_of(mass, playing)

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        prior.cancel.assert_called_once()
        assert ugp._idle_grace_task is None

    def test_group_plays_while_another_member_plays(self) -> None:
        """An idle first member does not make the group idle while another member plays."""
        mass = _make_mock_mass()
        mass.create_task = MagicMock()
        ugp = self._playing_group_with_members(
            mass, PlaybackState.IDLE, PlaybackState.PLAYING, PlaybackState.PAUSED
        )

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_playback_state == PlaybackState.PLAYING
        assert ugp._idle_grace_task is None
        mass.create_task.assert_not_called()

    def test_group_pauses_while_a_member_is_paused(self) -> None:
        """With no member playing, a paused member keeps the group paused."""
        mass = _make_mock_mass()
        mass.create_task = MagicMock()
        ugp = self._playing_group_with_members(mass, PlaybackState.IDLE, PlaybackState.PAUSED)

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_playback_state == PlaybackState.PAUSED
        assert ugp._idle_grace_task is None
        mass.create_task.assert_not_called()

    def test_group_with_all_members_idle_is_idle(self) -> None:
        """A group whose members are all idle is idle and starts its grace."""
        mass = _make_mock_mass()
        sentinel = MagicMock()
        mass.create_task = MagicMock(return_value=sentinel)
        ugp = self._playing_group_with_members(mass, PlaybackState.IDLE, PlaybackState.IDLE)

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp._idle_grace_task is sentinel
        mass.create_task.assert_called_once()

    async def test_grace_expiry_releases_idle_group(self) -> None:
        """A group whose members are still idle when the grace expires is released."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        stream = self._idle_group_with_live_stream(ugp)
        ugp._attr_static_group_members = ["m1"]
        ugp._attr_group_members = ["m1", "m2"]
        _group_members_of(mass, _make_member(mass, "m1", active_group=GROUP_PLAYER_ID))

        await self._run_grace(ugp)

        stream.stop.assert_awaited_once()
        assert ugp.stream is None
        assert ugp._attr_group_members == ["m1"]

    async def test_grace_expiry_keeps_group_whose_member_plays_again(self) -> None:
        """A member that plays again within the grace keeps the group together."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        stream = self._idle_group_with_live_stream(ugp)
        playing = _make_member(
            mass, "m1", playback_state=PlaybackState.PLAYING, active_group=GROUP_PLAYER_ID
        )
        _group_members_of(mass, playing)

        await self._run_grace(ugp)

        stream.stop.assert_not_awaited()
        assert ugp.stream is stream
        assert ugp._attr_playback_state == PlaybackState.PLAYING

    @pytest.mark.parametrize("pinned", [False, True], ids=["released", "pinned"])
    async def test_grace_expiry_starts_no_second_grace(self, pinned: bool) -> None:
        """A group that kept playing through its grace starts no new one when it expires."""
        mass = _make_mock_mass()
        mass.create_task = MagicMock()
        ugp = _make_ugp(mass)
        stream = self._idle_group_with_live_stream(ugp)
        # the state a start keeps until a member plays
        ugp._attr_playback_state = PlaybackState.PLAYING
        ugp._attr_powered = True if pinned else None
        _group_members_of(mass, _make_member(mass, "m1", active_group=GROUP_PLAYER_ID))

        await self._run_grace(ugp)

        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp._idle_grace_task is None
        mass.create_task.assert_not_called()
        assert (ugp.stream is None) is not pinned
        assert stream.stop.await_count == (0 if pinned else 1)

    @staticmethod
    def _playing_group_with_members(
        mass: MagicMock, *playback_states: PlaybackState
    ) -> UniversalGroupPlayer:
        """
        Create a playing UGP with a live stream and active members in the given order.

        :param playback_states: The playback state of each member.
        """
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock()
        ugp.stream.done = False
        ugp._attr_playback_state = PlaybackState.PLAYING
        members = [
            _make_member(mass, f"m{index}", playback_state=state, active_group=GROUP_PLAYER_ID)
            for index, state in enumerate(playback_states, start=1)
        ]
        _group_members_of(mass, *members)
        return ugp

    @staticmethod
    def _idle_group_with_live_stream(ugp: UniversalGroupPlayer) -> MagicMock:
        """Give the group a live stream and the idle state its last poll found."""
        stream = MagicMock()
        stream.done = False
        stream.stop = AsyncMock()
        ugp.stream = stream
        ugp._attr_playback_state = PlaybackState.IDLE
        return stream

    @staticmethod
    async def _run_grace(ugp: UniversalGroupPlayer) -> None:
        """Let the idle grace of the group expire."""
        with (
            patch("music_assistant.providers.universal_group.player.IDLE_GRACE_SECONDS", 0),
            patch.object(ugp, "update_state"),
        ):
            await ugp._idle_grace_runner()


class TestFollowsItsMembers:
    """The group follows its members as soon as one of them changes."""

    def test_the_group_goes_idle_when_its_last_playing_member_stops(self) -> None:
        """The group is idle at once when its last playing member goes idle."""
        mass = _make_mock_mass()
        mass.create_task = MagicMock()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock(done=False)
        ugp._attr_playback_state = PlaybackState.PLAYING
        member = _make_member(
            mass, "m1", playback_state=PlaybackState.PLAYING, active_group=GROUP_PLAYER_ID
        )
        _group_members_of(mass, member)

        member.state.playback_state = PlaybackState.IDLE
        with patch.object(ugp, "update_state"):
            ugp.on_group_member_updated(member, {})

        assert ugp._attr_playback_state == PlaybackState.IDLE
        # the idle grace
        mass.create_task.assert_called_once()

    def test_the_group_plays_again_when_a_member_plays_again(self) -> None:
        """An idle group whose stream still runs plays at once when a member plays again."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock(done=False)
        ugp._attr_playback_state = PlaybackState.IDLE
        grace = MagicMock()
        grace.done.return_value = False
        ugp._idle_grace_task = grace
        member = _make_member(mass, "m1", active_group=GROUP_PLAYER_ID)
        _group_members_of(mass, member)

        member.state.playback_state = PlaybackState.PLAYING
        with patch.object(ugp, "update_state"):
            ugp.on_group_member_updated(member, {})

        assert ugp._attr_playback_state == PlaybackState.PLAYING
        grace.cancel.assert_called_once()
        assert ugp._idle_grace_task is None

    async def test_a_started_group_plays_until_a_member_plays(self) -> None:
        """Members that report idle before they start do not make a started group idle."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        member = _make_member(mass, "m1")
        _group_members_of(mass, member)

        with patch.object(ugp, "update_state"):
            await ugp.play_media(MagicMock(uri="track://x", source_id="src"))
            ugp.on_group_member_updated(member, {})
            await ugp.poll()

            assert ugp._attr_playback_state == PlaybackState.PLAYING
            assert ugp._idle_grace_task is not None

            member.state.playback_state = PlaybackState.PLAYING
            member.state.active_group = GROUP_PLAYER_ID
            ugp.on_group_member_updated(member, {})

        assert ugp._attr_playback_state == PlaybackState.PLAYING
        assert ugp._idle_grace_task is None

    async def test_the_grace_of_a_start_counts_from_when_the_members_have_the_stream(
        self,
    ) -> None:
        """A member that takes long to accept the stream does not run the grace down."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        member = _make_member(mass, "m1")
        _group_members_of(mass, member)
        seen_while_handing_over: list[tuple[PlaybackState, bool]] = []

        async def _slow_member(*_args: Any, **_kwargs: Any) -> None:
            ugp.on_group_member_updated(member, {})
            seen_while_handing_over.append(
                (ugp._attr_playback_state, ugp._idle_grace_task is not None)
            )

        mass.players._handle_play_media.side_effect = _slow_member

        with patch.object(ugp, "update_state"):
            await ugp.play_media(MagicMock(uri="track://x", source_id="src"))

        assert seen_while_handing_over == [(PlaybackState.PLAYING, False)]
        assert ugp._attr_playback_state == PlaybackState.PLAYING
        assert ugp._idle_grace_task is not None

    async def test_a_start_that_no_member_picks_up_is_released_after_the_grace(self) -> None:
        """A started group whose members do not play ends its stream and lets them go."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        _group_members_of(mass, _make_member(mass, "m1"))

        with (
            patch("music_assistant.providers.universal_group.player.IDLE_GRACE_SECONDS", 0),
            patch.object(ugp, "update_state"),
        ):
            await ugp.play_media(MagicMock(uri="track://x", source_id="src"))
            grace = ugp._idle_grace_task
            assert grace is not None
            await grace

        assert ugp.stream is None
        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp._idle_grace_task is None

    async def test_a_member_that_plays_on_after_a_stop_leaves_the_group_idle(self) -> None:
        """A member that still reports playing after the stop of its group does not wake it."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock(done=False, stop=AsyncMock())
        ugp._attr_playback_state = PlaybackState.PLAYING
        member = _make_member(
            mass, "m1", playback_state=PlaybackState.PLAYING, active_group=GROUP_PLAYER_ID
        )
        _group_members_of(mass, member)

        with patch.object(ugp, "update_state"):
            await ugp.stop()
            ugp.on_group_member_updated(member, {})
            await ugp.poll()

        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp._idle_grace_task is None

    async def test_a_member_that_plays_after_the_release_leaves_the_group_idle(self) -> None:
        """A member that reports playing after its group let it go does not wake the group."""
        mass = _make_mock_mass()
        mass.create_task = MagicMock()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock(done=False, stop=AsyncMock())
        member = _make_member(mass, "m1", active_group=GROUP_PLAYER_ID)
        _group_members_of(mass, member)
        await TestIdleGraceTimer._run_grace(ugp)
        assert not ugp.is_active_session

        member.state.playback_state = PlaybackState.PLAYING
        with patch.object(ugp, "update_state"):
            ugp.on_group_member_updated(member, {})
            await ugp.poll()

        assert ugp._attr_playback_state == PlaybackState.IDLE
        mass.create_task.assert_not_called()

    def test_a_finished_stream_plays_until_its_last_member_has_played_it(self) -> None:
        """The group plays while a member plays the end of its stream, and is idle after."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock(done=True)
        ugp._attr_playback_state = PlaybackState.PLAYING
        ugp._attr_group_members = ["m1", "m2"]
        # the group no longer holds the members, which still play its source
        members = [
            _make_member(mass, member_id, playback_state=PlaybackState.PLAYING)
            for member_id in ("m1", "m2")
        ]
        for member in members:
            member.state.active_source = GROUP_PLAYER_ID
        _group_members_of(mass, *members)

        with (
            patch.object(ugp, "update_state"),
            patch.object(mass.players, "trigger_player_update") as trigger_player_update,
        ):
            members[0].state.playback_state = PlaybackState.IDLE
            ugp.on_group_member_updated(members[0], {})
            state_while_one_plays_on = ugp._attr_playback_state
            stream_while_one_plays_on = ugp.stream

            members[1].state.playback_state = PlaybackState.IDLE
            ugp.on_group_member_updated(members[1], {})

        assert state_while_one_plays_on == PlaybackState.PLAYING
        assert stream_while_one_plays_on is not None
        assert ugp._attr_playback_state == PlaybackState.IDLE
        trigger_player_update.assert_any_call("m1")
        trigger_player_update.assert_any_call("m2")
        assert ugp.stream is None

    async def test_a_stop_also_stops_a_member_that_plays_the_end_of_the_stream(self) -> None:
        """A stop silences a member that still plays the end of a stream that has ended."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock(done=True)
        ugp._attr_playback_state = PlaybackState.PLAYING
        member = _make_member(mass, "m1", playback_state=PlaybackState.PLAYING)
        member.state.active_source = GROUP_PLAYER_ID
        _group_members_of(mass, member)

        with patch.object(ugp, "update_state"):
            await ugp.stop()

        mass.players._handle_cmd_stop.assert_awaited_once_with("m1")
        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp.stream is None

    @pytest.mark.parametrize(
        ("playback_state", "active_source"),
        [(PlaybackState.PLAYING, "m1"), (PlaybackState.PAUSED, GROUP_PLAYER_ID)],
        ids=["plays-other-music", "paused"],
    )
    def test_a_member_that_does_not_play_a_finished_stream_does_not_count(
        self, playback_state: PlaybackState, active_source: str
    ) -> None:
        """
        A finished stream lives on only in the members that play its end.

        :param playback_state: The playback state of the member.
        :param active_source: The source the member plays.
        """
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock(done=True)
        ugp._attr_playback_state = PlaybackState.PLAYING
        member = _make_member(mass, "m1", playback_state=playback_state)
        member.state.active_source = active_source
        _group_members_of(mass, member)

        with patch.object(ugp, "update_state"):
            ugp.on_group_member_updated(member, {})

        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp.stream is None

    @pytest.mark.parametrize("end", ["stop", "release"])
    async def test_every_member_is_refreshed_when_the_session_ends(self, end: str) -> None:
        """
        Each member stops naming the group at once, also one that was added during the session.

        :param end: How the session ends.
        """
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, dynamic=True)
        ugp.stream = MagicMock(done=False, stop=AsyncMock())
        ugp._dynamic_members = ["m1", "m2"]
        ugp._attr_group_members = ["m1", "m2"]
        members = [
            _make_member(mass, member_id, active_group=GROUP_PLAYER_ID)
            for member_id in ("m1", "m2")
        ]
        _group_members_of(mass, *members)

        with patch.object(mass.players, "trigger_player_update") as trigger_player_update:
            if end == "stop":
                with patch.object(ugp, "update_state"):
                    await ugp.stop()
            else:
                await TestIdleGraceTimer._run_grace(ugp)

        assert ugp._attr_group_members == ["m1", "m2"]
        assert {call.args[0] for call in trigger_player_update.call_args_list} == {"m1", "m2"}


class TestMemberPositionPropagation:
    """The group mirrors the playback position reported by its active members."""

    def test_position_is_adopted(self) -> None:
        """A member's position anchor becomes the group's position anchor."""
        ugp = self._ugp_with_members((42.0, 2000.0))

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_elapsed_time == 42.0
        assert ugp._attr_elapsed_time_last_updated == 2000.0

    def test_zero_position_is_adopted(self) -> None:
        """Position 0 is a real position and replaces the group's own anchor."""
        ugp = self._ugp_with_members((0.0, 2000.0))

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_elapsed_time == 0.0
        assert ugp._attr_elapsed_time_last_updated == 2000.0

    def test_position_without_timestamp_is_ignored(self) -> None:
        """A position without its timestamp is unusable, so the group keeps its anchor."""
        ugp = self._ugp_with_members((42.0, None))

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_elapsed_time == 12.0
        assert ugp._attr_elapsed_time_last_updated == 1000.0

    def test_unknown_position_is_ignored(self) -> None:
        """A member that reports no position leaves the group's own anchor in place."""
        ugp = self._ugp_with_members((None, 2000.0))

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_elapsed_time == 12.0
        assert ugp._attr_elapsed_time_last_updated == 1000.0

    def test_position_comes_from_member_that_played_longest(self) -> None:
        """A member that came back into the stream does not pull the group's position back."""
        ugp = self._ugp_with_members((2.9, 2000.0), (14.1, 2000.0))

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_elapsed_time == 14.1
        assert ugp._attr_elapsed_time_last_updated == 2000.0

    def test_position_compares_members_as_of_now(self) -> None:
        """A member that anchored the stream at 0 long ago is further than a recent report."""
        ugp = self._ugp_with_members((3.0, 2000.0), (0.0, 1000.0))

        with patch.object(ugp, "update_state"):
            ugp._set_attributes()

        assert ugp._attr_elapsed_time == 0.0
        assert ugp._attr_elapsed_time_last_updated == 1000.0

    @staticmethod
    def _ugp_with_members(*positions: tuple[float | None, float | None]) -> UniversalGroupPlayer:
        """
        Create a playing UGP holding a stale anchor, with playing members reporting positions.

        :param positions: The elapsed time and its timestamp each member reports, in order.
        """
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp.stream = MagicMock()
        ugp.stream.done = False
        ugp._attr_playback_state = PlaybackState.PLAYING
        ugp._attr_elapsed_time = 12.0
        ugp._attr_elapsed_time_last_updated = 1000.0
        members = []
        for index, (elapsed_time, last_updated) in enumerate(positions, start=1):
            member = _make_member(
                mass,
                f"m{index}",
                playback_state=PlaybackState.PLAYING,
                active_group=GROUP_PLAYER_ID,
            )
            member.state.elapsed_time = elapsed_time
            member.state.elapsed_time_last_updated = last_updated
            members.append(member)
        _group_members_of(mass, *members)
        return ugp


class TestFakePowerLifecycle:
    """When the user assigns Fake power control, power(True/False) drives form/dissolve."""

    async def test_power_on_captures_static_members(self) -> None:
        """power(True) should populate the effective group_members from the configured static set."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1", "m2"]
        _group_members_of(mass, _make_member(mass, "m1"), _make_member(mass, "m2"))

        with patch.object(ugp, "update_state"):
            await ugp.power(True)

        assert ugp._attr_group_members == ["m1", "m2"]
        assert ugp._attr_powered is True

    async def test_power_off_releases_and_resets_members(self) -> None:
        """power(False) should reset group_members to static and clear powered."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        ugp._attr_group_members = ["m1", "extra"]
        ugp._attr_powered = True
        # quietly powered-on member that should be powered off on dissolve
        member = _make_member(mass, "m1", powered=True)
        _group_members_of(mass, member)

        with patch.object(ugp, "update_state"):
            await ugp.power(False)

        assert ugp._attr_group_members == ["m1"]
        assert ugp._attr_powered is False
        mass.players._handle_cmd_power.assert_awaited_once_with("m1", False)

    async def test_power_off_of_a_member_runs_under_the_group_and_member_lock(self) -> None:
        """Each member is powered off from under the lock of its group and its own."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1"]
        ugp._attr_powered = True
        member = _make_member(mass, "m1", powered=True)
        _group_members_of(mass, member)
        events: list[str] = []

        @asynccontextmanager
        async def _lock(player_id: str) -> AsyncIterator[None]:
            events.append(f"lock:{player_id}")
            yield
            events.append(f"unlock:{player_id}")

        mass.players.get_group_and_player_lock = MagicMock(side_effect=_lock)
        mass.players._handle_cmd_power = AsyncMock(
            side_effect=lambda player_id, _powered: events.append(f"power off:{player_id}")
        )

        with (
            patch.object(ugp, "update_state"),
            patch.object(member, "refresh_state", wraps=member.refresh_state) as refresh,
        ):
            await ugp.power(False)

        assert events == ["lock:m1", "power off:m1", "unlock:m1"]
        # the member stops naming the group before it is powered off
        refresh.assert_called_once()


class TestSupportedFeaturesPower:
    """POWER feature is only advertised when the user opts in via Fake control."""

    async def test_power_not_in_features_by_default(self) -> None:
        """No power_control config → no POWER feature."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        await ugp.on_config_updated()
        assert PlayerFeature.POWER not in ugp.supported_features

    async def test_power_advertised_when_fake_control_assigned(self) -> None:
        """User assigns Fake power control to the group's player → POWER feature shows up."""
        mass = _make_mock_mass()
        stored = {(GROUP_PLAYER_ID, "power_control"): PLAYER_CONTROL_FAKE}
        mass.config.get_player_value = MagicMock(
            side_effect=lambda player_id, key, default=None: stored.get((player_id, key), default)
        )
        ugp = _make_ugp(mass)
        await ugp.on_config_updated()
        assert PlayerFeature.POWER in ugp.supported_features

    async def test_power_follows_the_player_not_the_protocol(self) -> None:
        """A power control stored under the protocol id is no power control of the group."""
        mass = _make_mock_mass()
        stored = {(GROUP_PROTOCOL_ID, "power_control"): PLAYER_CONTROL_FAKE}
        mass.config.get_player_value = MagicMock(
            side_effect=lambda player_id, key, default=None: stored.get((player_id, key), default)
        )
        ugp = _make_ugp(mass)
        await ugp.on_config_updated()
        assert PlayerFeature.POWER not in ugp.supported_features


class TestSupportedFeaturesSetMembers:
    """SET_MEMBERS tracks the dynamic-members config option."""

    def test_dynamic_group_advertises_set_members(self) -> None:
        """A dynamic group lets the user change its members."""
        ugp = _make_ugp(_make_mock_mass(), dynamic=True)
        assert PlayerFeature.SET_MEMBERS in ugp.supported_features

    def test_static_group_does_not_advertise_set_members(self) -> None:
        """A static group's members are fixed by its config."""
        ugp = _make_ugp(_make_mock_mass(), dynamic=False)
        assert PlayerFeature.SET_MEMBERS not in ugp.supported_features

    async def test_the_configured_members_are_the_static_ones(self) -> None:
        """The configured members, by player id, are the static members of the group."""
        ugp = _make_ugp(_make_mock_mass(), members=["m1", "m2"])
        await ugp.on_config_updated()
        assert ugp.static_group_members == ["m1", "m2"]
        assert ugp._attr_group_members == ["m1", "m2"]

    async def test_the_configured_members_of_a_dynamic_group_are_not_static(self) -> None:
        """The configured members of a dynamic group are its members, and each of them can leave."""
        ugp = _make_ugp(_make_mock_mass(), dynamic=True, members=["m1", "m2"])
        await ugp.on_config_updated()
        assert ugp.static_group_members == []
        assert ugp._attr_group_members == ["m1", "m2"]


class TestSupportedFeaturesFromMembers:
    """Volume and mute are inherited from the members those commands are fanned out to."""

    def test_volume_advertised_when_a_member_supports_it(self) -> None:
        """A volume-capable member gives the group a volume capability."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1")
        member.state.supported_features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.VOLUME_SET}
        ugp._attr_group_members = ["m1"]

        assert PlayerFeature.VOLUME_SET in ugp.supported_features

    def test_volume_not_advertised_without_capable_members(self) -> None:
        """An empty group has nothing to send a volume command to."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)

        assert ugp._attr_group_members == []
        assert PlayerFeature.VOLUME_SET not in ugp.supported_features

    def test_mute_not_advertised_without_capable_members(self) -> None:
        """Members that can't be muted leave the group without a mute capability."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        _make_member(mass, "m1")
        ugp._attr_group_members = ["m1"]

        assert PlayerFeature.VOLUME_MUTE not in ugp.supported_features

    def test_mute_advertised_when_a_member_supports_it(self) -> None:
        """A single mute-capable member is enough to advertise mute on the group."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        _make_member(mass, "m1")
        mute_member = _make_member(mass, "m2")
        mute_member.state.supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.VOLUME_MUTE,
        }
        ugp._attr_group_members = ["m1", "m2"]

        assert PlayerFeature.VOLUME_MUTE in ugp.supported_features

    def test_unavailable_members_do_not_contribute(self) -> None:
        """An offline member's capabilities are not advertised by the group."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1", available=False)
        member.state.supported_features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.VOLUME_MUTE}
        ugp._attr_group_members = ["m1"]

        assert PlayerFeature.VOLUME_MUTE not in ugp.supported_features

    def test_dormant_group_resolves_a_native_mute_control(self) -> None:
        """
        An idle group resolves a mute control, which is what HA gates its mute button on.

        Without an inherited VOLUME_MUTE this lands on PLAYER_CONTROL_NONE and the
        capability is dropped from the player state again.
        """
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1")
        member.state.supported_features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.VOLUME_MUTE}
        ugp._attr_static_group_members = ["m1"]
        ugp._attr_group_members = ["m1"]
        # a member update reaches the group as trigger_player_update -> update_state,
        # which is what drops the cached mute_control so it can be re-resolved
        ugp.update_state()

        assert not ugp.is_active_session
        assert ugp.player is not None
        assert ugp.player._mute_control == PLAYER_CONTROL_NATIVE

    def test_mute_control_stays_none_without_capable_members(self) -> None:
        """No member can be muted → no mute control to hand to HA."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        _make_member(mass, "m1")
        ugp._attr_group_members = ["m1"]
        ugp.update_state()

        assert ugp.player is not None
        assert ugp.player._mute_control == PLAYER_CONTROL_NONE


class TestMemberCodec:
    """A member gets the stream of the group in the codec of its own playback quality."""

    async def test_each_member_is_handed_the_stream_of_the_group(self) -> None:
        """The url each member is handed names the member and asks for MP3."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1", "m2"]
        members = [_make_member(mass, member_id) for member_id in ("m1", "m2")]
        _set_playback_quality(members[0], PlaybackQuality.LOSSLESS_UNCOMPRESSED)
        _group_members_of(mass, *members)

        with patch.object(ugp, "update_state"):
            await ugp.play_media(MagicMock(uri="track://x", source_id="src"))

        uris = {
            call.args[0]: call.args[1].uri
            for call in mass.players._handle_play_media.await_args_list
        }
        # the codec is settled once the protocol that plays the member is picked
        assert uris == {
            "m1": f"http://test/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id=m1",
            "m2": f"http://test/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id=m2",
        }

    async def test_a_member_that_joins_a_playing_group_is_handed_the_stream(self) -> None:
        """A member added while the group plays is handed the stream of the session."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, dynamic=True)
        _make_member(mass, "m1")
        ugp.stream = MagicMock(done=False, session_id="session-1")

        with patch.object(ugp, "update_state"):
            await ugp.set_members(player_ids_to_add=["m1"])

        mass.players._handle_play_media.assert_awaited_once()
        member_id, media = mass.players._handle_play_media.await_args.args
        assert member_id == "m1"
        assert media.uri == f"http://test/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id=m1"
        assert media.queue_session_id == "session-1"
        assert media.source_id == GROUP_PLAYER_ID

    @pytest.mark.parametrize(
        ("quality", "extension"),
        [
            (PlaybackQuality.LOSSLESS_UNCOMPRESSED, "wav"),
            (PlaybackQuality.LOSSLESS_COMPRESSED, "flac"),
            (PlaybackQuality.COMPRESSED, "mp3"),
        ],
    )
    def test_the_protocol_that_plays_gets_the_codec_of_its_playback_quality(
        self, quality: PlaybackQuality, extension: str
    ) -> None:
        """The url of the stream asks for the codec of the protocol that plays the member."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1")
        _set_playback_quality(member, quality)
        ugp.stream = MagicMock(done=False, session_id="session-1")
        protocol = member.resolve_output_protocol()
        assert protocol is not None

        url = ugp.get_shared_stream_url(ugp._member_media(member), protocol)

        assert url == f"http://test/ugp/{GROUP_PROTOCOL_ID}.{extension}?player_id=m1"

    def test_a_member_that_plays_through_a_linked_protocol_gets_the_codec_of_that_protocol(
        self,
    ) -> None:
        """The setting of the protocol that plays counts, not the one of the member's own."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1")
        _set_playback_quality(member, PlaybackQuality.LOSSLESS_UNCOMPRESSED)
        ugp.stream = MagicMock(done=False, session_id="session-1")
        # the member plays this start through another protocol, set to the compressed level
        linked_protocol = MagicMock(
            output_codec=ContentType.MP3,
            playable_formats=[],
            playback_quirks={PlaybackQuirk.FETCHES_FILES},
        )
        linked_protocol.deliveries_for = partial(PlayerProtocol.deliveries_for, linked_protocol)
        linked_protocol.deliverable_codec = partial(
            PlayerProtocol.deliverable_codec, linked_protocol
        )

        url = ugp.get_shared_stream_url(ugp._member_media(member), linked_protocol)

        assert url == f"http://test/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id=m1"
        own_protocol = member.resolve_output_protocol()
        assert own_protocol is not None
        assert ugp.get_shared_stream_url(ugp._member_media(member), own_protocol) == (
            f"http://test/ugp/{GROUP_PROTOCOL_ID}.wav?player_id=m1"
        )

    def test_a_protocol_that_takes_its_codec_only_as_hls_gets_the_stream_uncompressed(
        self,
    ) -> None:
        """The stream of the group is one response without a length, which HLS is not."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1")
        _set_playback_quality(member, PlaybackQuality.LOSSLESS_COMPRESSED)
        ugp.stream = MagicMock(done=False, session_id="session-1")
        protocol = member.resolve_output_protocol()
        assert protocol is not None
        playable = [
            PlayableFormat(ContentType.WAV, (44100,), (16,)),
            PlayableFormat(ContentType.FLAC, (44100,), (16,), (Delivery.HLS,)),
        ]

        with patch.object(
            type(protocol), "playable_formats", new_callable=PropertyMock, return_value=playable
        ):
            url = ugp.get_shared_stream_url(ugp._member_media(member), protocol)

        assert url == f"http://test/ugp/{GROUP_PROTOCOL_ID}.wav?player_id=m1"

    def test_a_protocol_in_a_codec_the_group_does_not_serve_gets_mp3(self) -> None:
        """A codec without a route of the group, such as ALAC, keeps the url that asks MP3."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1")
        ugp.stream = MagicMock(done=False, session_id="session-1")
        protocol = member.resolve_output_protocol()
        assert protocol is not None

        with patch.object(
            type(protocol),
            "playback_quality_codecs",
            new_callable=PropertyMock,
            return_value={PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.ALAC},
        ):
            url = ugp.get_shared_stream_url(ugp._member_media(member), protocol)

        assert url == f"http://test/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id=m1"

    def test_other_media_is_not_the_stream_of_the_group(self) -> None:
        """Media that is not the stream of this group has no url of it."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass)
        member = _make_member(mass, "m1")
        protocol = member.resolve_output_protocol()
        assert protocol is not None

        assert ugp.get_shared_stream_url(MagicMock(uri="track://x"), protocol) is None
        assert (
            ugp.get_shared_stream_url(MagicMock(uri="http://test/ugp/ugp_other.mp3"), protocol)
            is None
        )


class TestSharedStreamPlays:
    """A member that lost the stream of the group asks whether the group still plays it."""

    @staticmethod
    def _playing_group() -> tuple[UniversalGroupPlayer, PlayerMedia]:
        """Return a group that plays its stream, and the media it handed its member m1."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, dynamic=True, members=["m1"])
        member = _make_member(mass, "m1")
        ugp._attr_group_members = ["m1"]
        ugp.stream = MagicMock(done=False, session_id="session-1", stop=AsyncMock())
        return ugp, ugp._member_media(member)

    def test_the_stream_plays_while_the_group_plays_it_with_the_member(self) -> None:
        """The member is still in the group, which plays the stream of the media."""
        ugp, media = self._playing_group()

        assert ugp.plays_shared_stream(media) is True

    async def test_the_stream_does_not_play_once_the_group_stopped(self) -> None:
        """A stopped group has no stream for its members any more."""
        ugp, media = self._playing_group()

        with patch.object(ugp, "update_state"):
            await ugp.stop()

        assert ugp.plays_shared_stream(media) is False

    def test_the_stream_does_not_play_once_it_ended(self) -> None:
        """A stream that ended by itself, at the end of the queue, is over for the member too."""
        ugp, media = self._playing_group()
        cast("MagicMock", ugp.stream).done = True

        assert ugp.plays_shared_stream(media) is False

    async def test_the_stream_does_not_play_for_a_member_that_was_removed(self) -> None:
        """The group plays on without the member it was handed to."""
        ugp, media = self._playing_group()

        with patch.object(ugp, "update_state"):
            await ugp.set_members(player_ids_to_remove=["m1"])

        assert ugp.plays_shared_stream(media) is False
        assert ugp.stream is not None

    def test_the_stream_does_not_play_once_the_group_plays_another(self) -> None:
        """The group started anew: its members are handed the media of the new stream."""
        ugp, media = self._playing_group()
        cast("MagicMock", ugp.stream).session_id = "session-2"

        assert ugp.plays_shared_stream(media) is False

    def test_other_media_is_no_stream_the_group_plays(self) -> None:
        """Media that is not the stream of this group is not played by it."""
        ugp, media = self._playing_group()

        assert ugp.plays_shared_stream(replace(media, uri="track://x")) is False
        other_group = media.uri.replace(f"/ugp/{GROUP_PROTOCOL_ID}.", "/ugp/ugp_other.")
        assert ugp.plays_shared_stream(replace(media, uri=other_group)) is False


class TestTakenOverMember:
    """A member that another app took over is let go, and the group plays on without it."""

    @staticmethod
    def _playing_group(
        *states: PlaybackState, dynamic: bool = False
    ) -> tuple[MagicMock, UniversalGroupPlayer, list[Player]]:
        """
        Return a group that plays its stream to the members m1, m2, ..., as they play it.

        :param states: The playback state of each member.
        :param dynamic: Whether the group allows changing its members.
        """
        mass = _make_mock_mass()
        # the members of the group, as its player publishes them
        mass.players.iter_group_members = partial(PlayerController.iter_group_members, mass.players)
        member_ids = [f"m{index}" for index in range(1, len(states) + 1)]
        ugp = _make_ugp(mass, dynamic=dynamic, members=member_ids)
        ugp._attr_static_group_members = [] if dynamic else member_ids.copy()
        ugp._dynamic_members = member_ids.copy()
        ugp._attr_group_members = member_ids.copy()
        members = [
            _make_member(mass, member_id, playback_state=state, active_group=GROUP_PLAYER_ID)
            for member_id, state in zip(member_ids, states, strict=True)
        ]
        ugp.stream = MagicMock(done=False, session_id="session-1", stop=AsyncMock())
        ugp._attr_playback_state = PlaybackState.PLAYING
        ugp.update_state()
        return mass, ugp, members

    async def test_the_group_plays_on_without_the_member(self) -> None:
        """The member is free at once, and nothing is sent to it, also not by the group's stop."""
        mass, ugp, (taken_over, other) = self._playing_group(
            PlaybackState.PLAYING, PlaybackState.PLAYING
        )
        media = ugp._member_media(taken_over)
        taken_over.set_active_mass_source(GROUP_PLAYER_ID)

        ugp.leave_shared_stream(media)

        assert ugp.player is not None
        assert ugp.player.group_members == ["m2"]
        # the member no longer shows the group as what it plays
        assert taken_over._active_mass_source is None
        assert ugp._stream_members() == [other]
        assert ugp.plays_shared_stream(media) is False
        assert ugp._attr_playback_state == PlaybackState.PLAYING
        assert ugp._idle_grace_task is None
        # the players controller refreshes a member its group player no longer publishes
        taken_over.refresh_state()
        assert taken_over.active_group is None
        mass.players._handle_cmd_stop.assert_not_called()
        mass.players._handle_play_media.assert_not_called()

        await ugp.stop()

        mass.players._handle_cmd_stop.assert_awaited_once_with("m2")

    async def test_the_group_is_idle_once_its_only_playing_member_was_taken_over(self) -> None:
        """The group no longer plays by the member, and ends its stream after the idle grace."""
        _, ugp, (taken_over, _) = self._playing_group(PlaybackState.PLAYING, PlaybackState.IDLE)

        ugp.leave_shared_stream(ugp._member_media(taken_over))

        assert ugp._attr_playback_state == PlaybackState.IDLE
        assert ugp._idle_grace_task is not None
        ugp._cancel_idle_grace_timer()

    @pytest.mark.parametrize("media_of", ["older_session", "other_group", "stopped_group"])
    async def test_media_of_another_stream_changes_nothing(self, media_of: str) -> None:
        """
        The member is let go only for the stream the group plays now.

        :param media_of: What the media the member names belongs to.
        """
        _, ugp, (taken_over, _) = self._playing_group(PlaybackState.PLAYING, PlaybackState.IDLE)
        media = ugp._member_media(taken_over)
        if media_of == "older_session":
            media = replace(media, queue_session_id="session-0")
        elif media_of == "other_group":
            media = replace(
                media, uri=media.uri.replace(f"/ugp/{GROUP_PROTOCOL_ID}.", "/ugp/ugp_other.")
            )
        else:
            await ugp.stop()
        state_before = ugp._attr_playback_state

        ugp.leave_shared_stream(media)

        assert ugp._attr_group_members == ["m1", "m2"]
        assert ugp._attr_playback_state == state_before
        assert ugp._idle_grace_task is None

    async def test_the_next_play_takes_the_member_back(self) -> None:
        """The next play stops what the member plays meanwhile, and hands it the stream again."""
        mass, ugp, (taken_over, _) = self._playing_group(
            PlaybackState.PLAYING, PlaybackState.PLAYING
        )
        ugp.leave_shared_stream(ugp._member_media(taken_over))
        # what took the member over still plays on it
        taken_over.state.playback_state = PlaybackState.PLAYING
        taken_over.state.active_group = None
        taken_over.state.active_source = "other_app"

        await ugp.play_media(
            PlayerMedia(uri="track://x", media_type=MediaType.TRACK, source_id="src")
        )

        assert ugp._attr_group_members == ["m1", "m2"]
        mass.players._handle_cmd_stop.assert_awaited_once_with("m1")
        assert {call.args[0] for call in mass.players._handle_play_media.await_args_list} == {
            "m1",
            "m2",
        }

    async def test_the_next_play_of_a_dynamic_group_leaves_the_member_alone(self) -> None:
        """The member has left a dynamic group, which plays on without it from then on."""
        mass, ugp, (taken_over, _) = self._playing_group(
            PlaybackState.PLAYING, PlaybackState.PLAYING, dynamic=True
        )
        ugp.leave_shared_stream(ugp._member_media(taken_over))

        await ugp.play_media(
            PlayerMedia(uri="track://x", media_type=MediaType.TRACK, source_id="src")
        )

        assert ugp._attr_group_members == ["m2"]
        mass.players._handle_cmd_stop.assert_not_awaited()
        assert [call.args[0] for call in mass.players._handle_play_media.await_args_list] == ["m2"]


class TestMemberStream:
    """The stream a member fetches is processed for the protocol that renders it."""

    @pytest.mark.parametrize("codec", UGP_STREAM_CODECS, ids=lambda codec: codec.value)
    async def test_the_stream_is_served_in_the_codec_of_the_url_for_the_member(
        self, codec: ContentType
    ) -> None:
        """The url decides the codec, the member the sample rate and bit depth."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, members=["m1"])
        member = _make_member(mass, "m1")
        protocol = member.resolve_output_protocol()
        assert isinstance(protocol, MockProtocol)
        protocol.declared_sample_rates = [(48000, 24)]

        output_format, headers = await _serve_member(
            mass, ugp, f"/ugp/{GROUP_PROTOCOL_ID}.{codec.value}?player_id=m1"
        )

        assert output_format.content_type == codec
        assert output_format.sample_rate == 48000
        # a lossy codec gets no more than 16 bits
        assert output_format.bit_depth == (24 if codec.is_lossless() else 16)
        assert output_format.channels == 2
        # like the flow route, WAV carries its format in the content type
        assert headers["Content-Type"] == get_mime_type(output_format.output_format_str)
        assert headers["Content-Type"].startswith(get_mime_type(codec.value))

    @pytest.mark.parametrize("query", ["?player_id=ghost", ""], ids=["stale", "missing"])
    async def test_an_unknown_member_gets_the_codec_of_the_url_in_the_format_of_the_group(
        self, query: str
    ) -> None:
        """A member the group can not look up still gets a stream, at the rate of the group."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, members=["m1"])

        output_format, headers = await _serve_member(
            mass, ugp, f"/ugp/{GROUP_PROTOCOL_ID}.flac{query}"
        )

        assert output_format.content_type == ContentType.FLAC
        assert (output_format.sample_rate, output_format.bit_depth) == (44100, 16)
        assert headers["Content-Type"] == get_mime_type("flac")

    @pytest.mark.parametrize(
        ("codec", "head_start"),
        [(ContentType.WAV, 1.0), (ContentType.FLAC, 1.0), (ContentType.MP3, 0)],
        ids=lambda value: getattr(value, "value", str(value)),
    )
    async def test_a_member_that_asks_for_a_head_start_gets_it(
        self, codec: ContentType, head_start: float
    ) -> None:
        """A protocol that gives up on a stream without audio ahead gets silence first."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, members=["m1"])
        member = _make_member(mass, "m1")
        protocol = member.resolve_output_protocol()
        assert protocol is not None
        stream_kwargs: dict[str, Any] = {}

        with patch.object(
            type(protocol),
            "live_stream_head_start",
            lambda _self, codec: 1.0 if codec.is_lossless() else 0,
        ):
            await _serve_member(
                mass,
                ugp,
                f"/ugp/{GROUP_PROTOCOL_ID}.{codec.value}?player_id=m1",
                stream_kwargs,
            )

        assert stream_kwargs["head_start_s"] == head_start

    @pytest.mark.parametrize(
        ("query", "member_needs_it", "expected"),
        [("?player_id=m1", True, True), ("?player_id=m1", False, False), ("", True, False)],
        ids=["member that needs it", "other member", "unknown"],
    )
    async def test_the_wav_data_size_follows_the_protocol_of_the_member(
        self, query: str, member_needs_it: bool, expected: bool
    ) -> None:
        """The protocol that renders the member decides the unknown data size of its WAV."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, members=["m1"])
        member = _make_member(mass, "m1")
        protocol = member.resolve_output_protocol()
        assert protocol is not None
        stream_kwargs: dict[str, Any] = {}

        with patch.object(
            type(protocol),
            "default_playback_quirks",
            new_callable=PropertyMock,
            return_value=(
                {PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE} if member_needs_it else set()
            ),
        ):
            await _serve_member(mass, ugp, f"/ugp/{GROUP_PROTOCOL_ID}.wav{query}", stream_kwargs)

        assert stream_kwargs["zero_wav_data_size"] is expected

    @pytest.mark.parametrize("query", ["?player_id=m1", ""], ids=["member", "unknown"])
    async def test_a_member_that_asks_for_no_head_start_gets_the_stream_as_it_comes(
        self, query: str
    ) -> None:
        """Every other member gets no silence ahead of the stream of the group."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, members=["m1"])
        _make_member(mass, "m1")
        stream_kwargs: dict[str, Any] = {}

        await _serve_member(mass, ugp, f"/ugp/{GROUP_PROTOCOL_ID}.wav{query}", stream_kwargs)

        assert stream_kwargs["head_start_s"] == 0

    async def test_a_pre_split_member_gets_the_output_of_its_audio_protocol(self) -> None:
        """A member whose player id is that of its own protocol, playing over AirPlay."""
        mass = _make_mock_mass()
        ugp = _make_ugp(mass, members=["m1"])
        member, _native = attach_mock(MockProvider("sonos", mass=mass), "m1", player_id="m1")
        attach_mock(
            MockProvider("airplay", mass=mass), "ap_m1", role=ProtocolRole.AUDIO, player=member
        )
        member.set_active_output_protocol("ap_m1")
        mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
        mass.room_correction.playing_profile.return_value = None
        mass.config.get_protocol_value.side_effect = lambda protocol_id, _key, default: {
            "ap_m1": "left",
            "m1": "right",
        }.get(protocol_id, default)
        mass.config.get_dsp_irs.return_value = []
        mass.streams.audio = StreamsAudio(mass)
        plans: list[AudioOutputPlan] = []
        get_plan = mass.streams.audio.get_player_output_plan

        def _record(*args: Any, **kwargs: Any) -> AudioOutputPlan:
            plans.append(get_plan(*args, **kwargs))
            return plans[-1]

        async def _audio(*_args: Any, **_kwargs: Any) -> AsyncIterator[bytes]:
            yield b"audio"

        pcm = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32)
        ugp.stream = MagicMock(
            done=False,
            input_format=pcm,
            base_pcm_format=pcm,
            queue_id=None,
            session_id=None,
            get_stream=_audio,
        )
        request = MagicMock(
            path=f"/ugp/{GROUP_PROTOCOL_ID}.mp3",
            query={"player_id": "m1"},
            method="GET",
            version=HttpVersion11,
        )
        with (
            patch.object(mass.streams.audio, "get_player_output_plan", side_effect=_record),
            patch(
                "music_assistant.providers.universal_group.player.web.StreamResponse",
                return_value=MagicMock(prepare=AsyncMock(), write=AsyncMock()),
            ),
        ):
            await ugp._serve_ugp_stream(request)

        assert [plan.output_details.source_channel for plan in plans] == [AudioChannel.FL]


class _MemberQueue(UnlinkedQueueIds):
    """Queue controller stand-in with one queue, whose play action is the real decorated one."""

    mass: MusicAssistant
    _queue_data: dict[str, PlayerQueueData]

    def __init__(self, mass: MagicMock, queue_id: str) -> None:
        """Initialize the stand-in with the queue of one player."""
        self.mass = mass
        queue = PlayerQueue(
            queue_id=queue_id, active=True, display_name=queue_id, available=True, items=0
        )
        self._queue_data = {queue_id: PlayerQueueData(queue=queue)}
        self._play_actions: dict[asyncio.Task[Any] | None, PlayAction] = {}

    @handle_play_action
    async def play_index(self, queue_id: str) -> None:
        """Play the queue's next item on its player, the way play_index does."""
        await self.mass.players.play_media(queue_id, PlayerMedia(uri="x", source_id=queue_id))

    def signal_update(self, queue_id: str, items_changed: bool = False) -> None:
        """Ignore the queue updates."""

    def on_player_update(self, player: Player, changed_values: dict[str, tuple[Any, Any]]) -> None:
        """Ignore the player updates."""

    @contextmanager
    def _in_place_of_step(self, queue_id: str) -> Iterator[None]:
        """Hold no step to take the place of."""
        yield

    _as_play_action = PlayerQueuesController._as_play_action
    _show_play_action = PlayerQueuesController._show_play_action


async def _transfer_to_the_group(players: PlayerController, member_id: str) -> None:
    """Start the group the way a transfer of a member's queue to it does, under both locks."""
    async with players.get_playback_locks(member_id, GROUP_PLAYER_ID):
        await players.play_media(GROUP_PLAYER_ID, PlayerMedia(uri="x", source_id=GROUP_PLAYER_ID))


class TestCommandOnAMemberOfAHeldGroup:
    """A playback command addressed to a member of a group that holds it plays on every member."""

    @staticmethod
    def _held_group(
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[PlayerController, UniversalGroupPlayer, list[str]]:
        """
        Build a powered universal group holding two members, on a real players controller.

        :return: The controller, the group and the record of the members asked to play.
        """
        monkeypatch.setattr(players_locks, "PLAYER_LOCK_SLOW_THRESHOLD", 0.01)
        monkeypatch.setattr(players_locks, "PLAYER_LOCK_TIMEOUT", LOCK_BUDGET)
        mass = mock_player_mass()
        mass.config.get_raw_core_config_value.return_value = "GLOBAL"
        players = PlayerController(mass)
        mass.players = players
        mass.loop = asyncio.get_running_loop()

        def _create_task(target: Any, *_args: Any, **_kwargs: Any) -> Any:
            # the plays the group hands its members run, background work is left out
            if inspect.iscoroutine(target) and target.__qualname__.endswith(
                "_play_media_on_member"
            ):
                return asyncio.ensure_future(target)
            if asyncio.iscoroutine(target):
                target.close()
            return MagicMock()

        mass.create_task = MagicMock(side_effect=_create_task)
        mass.streams = MagicMock()
        mass.streams.base_url = "http://test"
        mass.streams.register_dynamic_route = MagicMock(return_value=lambda: None)
        mass.streams.get_stream = MagicMock(return_value=MagicMock())
        ugp = _make_ugp(mass, members=["m1", "m2"])
        provider = MockProvider("sonos", instance_id="sonos", mass=mass)
        members = [
            attach_mock(provider, f"sonos_{pid}", pid, player_id=pid)[0] for pid in ("m1", "m2")
        ]
        ugp._attr_static_group_members = ["m1", "m2"]
        ugp._attr_group_members = ["m1", "m2"]
        ugp._attr_powered = True
        assert ugp.player is not None
        for player in (ugp.player, *members):
            player.refresh_state(signal_event=False)
        assert members[0].active_group == GROUP_PLAYER_ID
        played_on: list[str] = []
        route_play_media = players._handle_play_media

        async def _handle_play_media(player_id: str, media: PlayerMedia) -> None:
            # the group plays through its own protocol, a member is only recorded
            if player_id == GROUP_PLAYER_ID:
                await route_play_media(player_id, media)
                return
            played_on.append(player_id)

        players._handle_play_media = _handle_play_media  # type: ignore[method-assign]

        async def _resume(queue_id: str, fade_in: bool | None = None) -> None:  # noqa: ARG001
            # a queue play action: the group's lock, then the play of the queue's next item
            async with players.get_group_and_player_lock(queue_id):
                await players.play_media(queue_id, PlayerMedia(uri="x", source_id=queue_id))

        mass.player_queues.get = MagicMock(
            side_effect=lambda queue_id: MagicMock(queue_id=queue_id)
        )
        mass.player_queues.has_lost_paused_stream = MagicMock(return_value=False)
        mass.player_queues.resume = AsyncMock(side_effect=_resume)
        return players, ugp, played_on

    @pytest.mark.parametrize(
        "command",
        [
            "cmd_play",
            "cmd_resume",
            "play_media",
            "play action on its queue",
            "transfer of its queue to the group",
        ],
    )
    async def test_every_member_plays_and_the_command_returns_at_once(
        self, monkeypatch: pytest.MonkeyPatch, command: str
    ) -> None:
        """The member the command was addressed to is played on like the others."""
        players, _ugp, played_on = self._held_group(monkeypatch)
        if command in ("play_media", "play action on its queue"):
            # the member's play follows its group rather than taking it out of it
            cast("MagicMock", players.mass).config.get_player_value = MagicMock(
                side_effect=lambda _player_id, key, default=None: (
                    False if key == CONF_PLAY_MEDIA_OVERRIDES_GROUP else default
                )
            )
        if command == "play_media":
            call = players.play_media("m1", PlayerMedia(uri="x"))
        elif command == "play action on its queue":
            # a play action holds the member's own queue, and with it the member's lock
            call = _MemberQueue(cast("MagicMock", players.mass), "m1").play_index("m1")
        elif command == "transfer of its queue to the group":
            # a transfer holds the player of either queue until the group plays
            call = _transfer_to_the_group(players, "m1")
        else:
            call = getattr(players, command)("m1")

        waits = record_lock_waits(players)
        loop = asyncio.get_running_loop()

        # the clock only moves while the loop waits for a timer, so a pause of the process
        # (garbage collection, a busy machine) does not count, and any wait does
        with virtual_loop_clock():
            started = loop.time()
            await call
            took = loop.time() - started

        assert waits == []
        assert took < LOCK_BUDGET
        assert sorted(played_on) == ["m1", "m2"]


class TestStreamContentLength:
    """The group stream gives a content length to the member that needs one."""

    UGP_CONTENT_LENGTH = 4294967296

    async def _serve(
        self, member_requires_it: bool, member_id: str, version: HttpVersion = HttpVersion11
    ) -> web.StreamResponse:
        """Serve a probe of the group stream to member_id and return the prepared response."""
        mass = _make_mock_mass()
        _real_output_formats(mass)
        ugp = _make_ugp(mass, members=["m1"])
        ugp.stream = MagicMock(done=False, base_pcm_format=PIVOT_FORMAT)
        # the protocol that renders the member's audio tells whether it needs a length
        _member, protocol = attach_mock(
            MockProvider("sonos", mass=mass), "proto_m1", player_id="m1"
        )
        request = make_mocked_request(
            "HEAD", f"/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id={member_id}", version=version
        )
        with patch.object(
            type(protocol),
            "default_playback_quirks",
            new_callable=PropertyMock,
            return_value={PlaybackQuirk.REQUIRES_CONTENT_LENGTH} if member_requires_it else set(),
        ):
            return await ugp._serve_ugp_stream(request)

    async def test_member_that_requires_it_gets_a_content_length(self) -> None:
        """A member whose output protocol needs a content length gets one."""
        resp = await self._serve(member_requires_it=True, member_id="m1")

        assert resp.content_length == self.UGP_CONTENT_LENGTH

    @pytest.mark.parametrize("version", [HttpVersion10, HttpVersion11], ids=["http10", "http11"])
    async def test_member_that_does_not_require_it_gets_no_length(
        self, version: HttpVersion
    ) -> None:
        """Other members get no length and no forced chunking, on any HTTP version."""
        resp = await self._serve(member_requires_it=False, member_id="m1", version=version)

        assert resp.prepared
        assert resp.content_length is None
        assert not resp.chunked

    async def test_unknown_member_gets_no_length(self) -> None:
        """A stale member id in the stream url falls back to no fixed length."""
        resp = await self._serve(member_requires_it=True, member_id="ghost")

        assert resp.content_length is None


class TestLateMember:
    """A member that asks for the stream once it was handed out, long before it is played."""

    # three seconds of recognisable audio, eight bytes in each chunk
    AUDIO = bytes(range(30 * 8))

    @asynccontextmanager
    async def _handed_out(self, media_type: MediaType) -> AsyncIterator[UniversalGroupPlayer]:
        """
        Play media on a group, of which member m1 took the whole stream a second ago.

        :param media_type: The type of the media.
        """
        mass = _make_mock_mass()
        _real_output_formats(mass)
        ugp = _make_ugp(mass)
        ugp._attr_static_group_members = ["m1", "m2"]
        _group_members_of(mass, _make_member(mass, "m1"), _make_member(mass, "m2"))

        async def _source() -> AsyncIterator[bytes]:
            for start in range(0, len(self.AUDIO), 8):
                yield self.AUDIO[start : start + 8]

        async def _unchanged(**kwargs: Any) -> AsyncIterator[bytes]:
            async for chunk in kwargs["audio_input"]:
                yield chunk

        mass.streams.get_stream.return_value = _source()
        with (
            patch(
                "music_assistant.providers.universal_group.ugp_stream.get_ffmpeg_stream", _unchanged
            ),
            patch.object(
                mass.streams.audio,
                "get_player_output_plan",
                return_value=MagicMock(filter_params=[]),
            ),
            patch.object(ugp, "update_state"),
            virtual_loop_clock(),
        ):
            async with asyncio.timeout(60):
                await ugp.play_media(
                    MagicMock(
                        uri="x://y",
                        source_id="src",
                        queue_session_id="session-1",
                        media_type=media_type,
                    )
                )
                assert await self._serve(ugp, "m1") == self.AUDIO
                await asyncio.sleep(1.02)
                assert ugp.stream is not None
                assert ugp.stream.done
                yield ugp

    async def _serve(
        self,
        ugp: UniversalGroupPlayer,
        member_id: str,
        on_prepare: Callable[[Any], None] | None = None,
    ) -> bytes:
        """
        Serve the stream of a group to a member and return the audio it gets.

        :param ugp: The group.
        :param member_id: The member that asks for the stream.
        :param on_prepare: Called when the response starts.
        """
        request = MagicMock(
            path=f"/ugp/{GROUP_PROTOCOL_ID}.mp3", query={"player_id": member_id}, method="GET"
        )
        response = MagicMock(prepare=AsyncMock(side_effect=on_prepare), write=AsyncMock())
        with patch(
            "music_assistant.providers.universal_group.player.web.StreamResponse",
            return_value=response,
        ):
            await ugp._serve_ugp_stream(request)
        return b"".join(call.args[0] for call in response.write.await_args_list)

    @pytest.mark.parametrize(
        ("media_type", "starts_at"),
        [(MediaType.ANNOUNCEMENT, 0), (MediaType.FLOW_STREAM, 10 * 8)],
        ids=["announcement", "music"],
    )
    async def test_a_late_member_is_served_the_ended_stream_once(
        self, media_type: MediaType, starts_at: int
    ) -> None:
        """It gets an announcement in full and the rest of music, and a 404 when it asks again."""
        async with self._handed_out(media_type) as ugp:
            assert await self._serve(ugp, "m2") == self.AUDIO[starts_at:]
            for member_id in ("m1", "m2"):
                with pytest.raises(web.HTTPNotFound):
                    await self._serve(ugp, member_id)

    async def test_a_late_member_is_served_while_the_group_lets_go_of_the_stream(self) -> None:
        """The others may have played the stream to its end while the response starts."""
        async with self._handed_out(MediaType.ANNOUNCEMENT) as ugp:

            def _let_go(_request: Any) -> None:
                ugp.stream = None

            assert await self._serve(ugp, "m2", _let_go) == self.AUDIO

    @pytest.mark.parametrize(
        "pcm_format",
        [
            PIVOT_FORMAT,
            AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16),
        ],
        ids=["format of the group", "other format"],
    )
    async def test_a_late_member_that_takes_pcm_gets_the_ended_stream_once(
        self, pcm_format: AudioFormat
    ) -> None:
        """A member that does not fetch the stream over HTTP is refused when it asks again."""
        media = PlayerMedia(uri=f"http://test/ugp/{GROUP_PROTOCOL_ID}.mp3?player_id=m2")
        async with self._handed_out(MediaType.ANNOUNCEMENT) as ugp:
            audio = ugp.get_shared_stream(media, pcm_format)
            assert audio is not None
            assert b"".join([chunk async for chunk in audio]) == self.AUDIO
            with pytest.raises(AudioError):
                ugp.get_shared_stream(media, pcm_format)
