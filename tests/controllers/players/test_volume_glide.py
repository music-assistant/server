"""
Tests for the smooth volume transitions of the players controller.

The players run on a clock that moves only while the loop waits, so each step of a glide lands
on the exact moment it is planned for.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_FAKE
from music_assistant_models.enums import PlaybackState, PlayerFeature, ProtocolRole

from music_assistant.constants import (
    ATTR_VOLUME_GLIDE,
    CONF_MAX_VOLUME,
    CONF_MIN_VOLUME,
    CONF_MUTE_CONTROL,
    CONF_SMOOTH_VOLUME,
)
from music_assistant.controllers.players import PlayerController
from music_assistant.controllers.players.volume_glide import GLIDE_ECHO_WINDOW, glide_steps
from music_assistant.models.player import Player
from tests.common import (
    MockProtocol,
    MockProvider,
    attach_mock,
    use_real_timers,
    virtual_loop_clock,
)

# what a player that glides its volume declares
GLIDE_FEATURES = frozenset(
    {PlayerFeature.VOLUME_SET, PlayerFeature.VOLUME_MUTE, PlayerFeature.SMOOTH_VOLUME}
)
# the levels a glide from 30 to 70 sends, one every 50 ms
LEVELS_30_TO_70 = [34, 38, 42, 46, 50, 54, 58, 62, 66, 70]


class Device:
    """The volume control of a player, which notes each level it gets and when it got it."""

    def __init__(self, player: Player, protocol: MockProtocol, *, reports: bool = True) -> None:
        """
        Initialize the device.

        :param player: The player the device is the volume control of.
        :param protocol: Its native protocol.
        :param reports: Let the device report each level back at once, like most devices do.
        """
        self.player = player
        self.protocol = protocol
        self.sent: list[tuple[float, int]] = []
        self._reports = reports
        protocol.volume_set = AsyncMock(side_effect=self._volume_set)  # type: ignore[method-assign]

    @property
    def levels(self) -> list[int]:
        """Return the levels the device got, in order."""
        return [level for _, level in self.sent]

    def report(self, level: int) -> None:
        """Let the device report a level, as it does when it changes."""
        self.protocol._attr_volume_level = level
        _refresh(self.player)

    async def _volume_set(self, level: int) -> None:
        self.sent.append((asyncio.get_running_loop().time(), level))
        if self._reports:
            self.report(level)


def _refresh(*players: Player) -> None:
    """Recalculate the state of the given players, without publishing it."""
    for player in players:
        player._cache.clear()
        for protocol in player.attached_protocols.values():
            protocol._cache.clear()
        player.update_state(signal_event=False, force_update=True)


def _configure(
    mock_mass: MagicMock,
    smooth: set[str],
    values: dict[str, object] | None = None,
) -> None:
    """
    Answer the player config of the mocked mass.

    :param mock_mass: The mocked MusicAssistant instance.
    :param smooth: The ids of the players that have smooth volume transitions switched on.
    :param values: Other config values, for every player.
    """
    config: dict[str, object] = {CONF_MIN_VOLUME: 0, CONF_MAX_VOLUME: 100, **(values or {})}

    def _get_player_value(player_id: str, key: str, default: object = None) -> object:
        if key == CONF_SMOOTH_VOLUME:
            return player_id in smooth
        return config.get(key, default)

    mock_mass.config.get_player_value = MagicMock(side_effect=_get_player_value)


def _device(
    provider: MockProvider,
    player_id: str,
    *,
    features: frozenset[PlayerFeature] = GLIDE_FEATURES,
    state: PlaybackState = PlaybackState.PLAYING,
    muted: bool = False,
    reports: bool = True,
) -> Device:
    """
    Return the device of a new player with a native protocol, at level 30.

    :param provider: The (mock) provider of the protocol; its mass holds the controller.
    :param player_id: Id of the player.
    :param features: The features its protocol declares.
    :param state: Its playback state.
    :param muted: Whether it is muted.
    :param reports: Let the device report each level back at once.
    """
    player, protocol = attach_mock(
        provider, f"proto_{player_id}", player_id, role=ProtocolRole.NATIVE, player_id=player_id
    )
    protocol._attr_supported_features = set(features)
    protocol._attr_volume_level = 30
    protocol._attr_volume_muted = muted
    protocol._attr_playback_state = state
    _refresh(player)
    return Device(player, protocol, reports=reports)


@pytest.fixture
def mock_mass() -> Iterator[MagicMock]:
    """Create a mock MusicAssistant instance, with the real tasks of the server."""
    mass = MagicMock()
    mass.closing = False
    mass.config.get_raw_core_config_value = MagicMock(return_value="GLOBAL")
    mass.player_queues.get = MagicMock(return_value=None)
    _configure(mass, smooth={"player_1"})
    use_real_timers(mass)
    yield mass
    for task in list(mass._tracked_tasks.values()):
        task.cancel()


@pytest.fixture
def controller(mock_mass: MagicMock) -> PlayerController:
    """Create a PlayerController instance that is the one of the mocked mass."""
    controller = PlayerController(mock_mass)
    mock_mass.players = controller
    return controller


@pytest.fixture
def provider(controller: PlayerController) -> MockProvider:
    """Create a mock provider whose players are those of the controller."""
    return MockProvider(
        "test_provider", instance_id="test", mass=cast("MagicMock", controller.mass)
    )


@pytest.fixture(autouse=True)
async def clock() -> AsyncIterator[None]:
    """Run the test on a clock that moves only while the loop waits."""
    with virtual_loop_clock():
        yield


def _since(device: Device, started: float) -> list[tuple[float, int]]:
    """Return each level the device got, with the seconds since the given moment."""
    return [(round(at - started, 3), level) for at, level in device.sent]


class TestGlideSteps:
    """The steps of a glide move evenly to their target in half a second."""

    def test_a_glide_up_sends_a_level_every_50_ms(self) -> None:
        """A glide sends ten levels, the first at once and the last on the target."""
        steps = glide_steps(30, 70)
        assert [level for _, level in steps] == LEVELS_30_TO_70
        assert [offset for offset, _ in steps] == pytest.approx([i * 0.05 for i in range(10)])

    def test_a_glide_down_ends_on_its_target(self) -> None:
        """A glide down moves the same way, in the other direction."""
        assert [level for _, level in glide_steps(70, 30)] == [
            66,
            62,
            58,
            54,
            50,
            46,
            42,
            38,
            34,
            30,
        ]

    def test_a_small_change_sends_each_level_once(self) -> None:
        """A level only goes out when the whole number changes."""
        assert glide_steps(50, 52) == pytest.approx([(0.0, 51), (0.25, 52)])
        assert glide_steps(50, 51) == [(0.0, 51)]


class TestGlide:
    """A volume command glides to its level on a player that has smooth volume transitions on."""

    async def test_a_volume_command_glides_to_its_level(
        self, controller: PlayerController, provider: MockProvider
    ) -> None:
        """The first step goes out at once, the others one every 50 ms after it."""
        device = _device(provider, "player_1")
        started = asyncio.get_running_loop().time()

        await controller.cmd_volume_set("player_1", 70)
        assert device.levels == [34]

        await asyncio.sleep(1)
        assert _since(device, started) == [
            (round(i * 0.05, 3), level) for i, level in enumerate(LEVELS_30_TO_70)
        ]

    async def test_the_player_shows_the_level_it_glides_to(
        self, controller: PlayerController, provider: MockProvider
    ) -> None:
        """The levels the device passes on its way, also a late one, do not show."""
        device = _device(provider, "player_1")

        await controller.cmd_volume_set("player_1", 70)
        assert device.protocol.volume_level == 34
        assert device.player.volume_level == 70

        await asyncio.sleep(0.22)
        assert device.protocol.volume_level == 50
        assert device.player.volume_level == 70

        await asyncio.sleep(0.5)
        # the glide is done; a level it sent that the device reports late still does not show
        device.report(50)
        assert device.player.volume_level == 70

    async def test_a_level_the_glide_did_not_send_shows(
        self, controller: PlayerController, provider: MockProvider
    ) -> None:
        """A level changed on the device itself during a glide shows at once."""
        device = _device(provider, "player_1")

        await controller.cmd_volume_set("player_1", 70)
        device.report(55)
        assert device.player.volume_level == 55

    async def test_the_glide_is_let_go_after_its_levels_came_back(
        self, controller: PlayerController, provider: MockProvider
    ) -> None:
        """Once the device had time to report the levels, what it reports shows again."""
        device = _device(provider, "player_1")

        await controller.cmd_volume_set("player_1", 70)
        await asyncio.sleep(0.45 + GLIDE_ECHO_WINDOW + 0.01)

        assert ATTR_VOLUME_GLIDE not in device.player.extra_data
        device.report(50)
        assert device.player.volume_level == 50

    @pytest.mark.parametrize(
        "reports",
        [
            pytest.param(True, id="the device reports each level"),
            pytest.param(False, id="the device does not report back yet"),
        ],
    )
    async def test_a_new_level_takes_over_from_the_last_level_sent(
        self, controller: PlayerController, provider: MockProvider, reports: bool
    ) -> None:
        """No step of the first glide lands after the second command."""
        device = _device(provider, "player_1", reports=reports)

        await controller.cmd_volume_set("player_1", 70)
        await asyncio.sleep(0.12)
        assert device.levels == [34, 38, 42]

        await controller.cmd_volume_set("player_1", 30)
        assert device.player.volume_level == 30
        await asyncio.sleep(1)

        assert device.levels == [34, 38, 42, *(level for _, level in glide_steps(42, 30))]
        # a level both glides sent still shows the target of the last one
        device.report(38)
        assert device.player.volume_level == 30

    @pytest.mark.parametrize(
        ("features", "state", "muted", "smooth"),
        [
            pytest.param(GLIDE_FEATURES, PlaybackState.PAUSED, False, True, id="paused"),
            pytest.param(GLIDE_FEATURES, PlaybackState.IDLE, False, True, id="idle"),
            pytest.param(GLIDE_FEATURES, PlaybackState.PLAYING, True, True, id="muted"),
            pytest.param(GLIDE_FEATURES, PlaybackState.PLAYING, False, False, id="setting off"),
            pytest.param(
                GLIDE_FEATURES - {PlayerFeature.SMOOTH_VOLUME},
                PlaybackState.PLAYING,
                False,
                True,
                id="feature absent",
            ),
        ],
    )
    async def test_the_volume_jumps_where_it_does_not_glide(
        self,
        controller: PlayerController,
        provider: MockProvider,
        mock_mass: MagicMock,
        features: frozenset[PlayerFeature],
        state: PlaybackState,
        muted: bool,
        smooth: bool,
    ) -> None:
        """A player that is not playing, is muted or does not glide gets the level at once."""
        _configure(mock_mass, smooth={"player_1"} if smooth else set())
        device = _device(provider, "player_1", features=features, state=state, muted=muted)

        await controller.cmd_volume_set("player_1", 70)
        await asyncio.sleep(1)

        assert device.levels == [70]
        assert ATTR_VOLUME_GLIDE not in device.player.extra_data

    async def test_the_volume_jumps_while_its_protocol_can_not_glide_it(
        self, controller: PlayerController, provider: MockProvider
    ) -> None:
        """A protocol that takes no series of levels right now gets the level at once."""
        device = _device(provider, "player_1")

        with patch.object(MockProtocol, "can_glide_volume", False):
            await controller.cmd_volume_set("player_1", 70)
            await asyncio.sleep(1)
        await controller.cmd_volume_set("player_1", 30)
        await asyncio.sleep(1)

        assert device.levels == [70, *(level for _, level in glide_steps(70, 30))]

    async def test_each_member_of_a_group_follows_its_own_setting(
        self, controller: PlayerController, provider: MockProvider, mock_mass: MagicMock
    ) -> None:
        """A group volume change glides on the members that have it on, and jumps on the rest."""
        _configure(mock_mass, smooth={"member"})
        leader = _device(provider, "leader")
        member = _device(provider, "member")
        leader.protocol._attr_group_members = [leader.protocol.protocol_id, "proto_member"]
        _refresh(member.player, leader.player)

        await controller.cmd_group_volume("leader", 70)
        await asyncio.sleep(1)

        assert leader.levels == [70]
        assert member.levels == LEVELS_30_TO_70


class TestInstantVolume:
    """A volume change of the server itself lands at once, also where a user's change glides."""

    async def test_set_volume_instantly_lands_at_once_and_stops_a_glide(
        self, controller: PlayerController, provider: MockProvider
    ) -> None:
        """No step of a running glide lands after it."""
        device = _device(provider, "player_1")
        await controller.cmd_volume_set("player_1", 70)
        await asyncio.sleep(0.12)

        await controller.set_volume_instantly("player_1", 20)
        await asyncio.sleep(1)

        assert device.levels == [34, 38, 42, 20]
        assert device.player.volume_level == 20
        assert ATTR_VOLUME_GLIDE not in device.player.extra_data

    async def test_the_internal_volume_path_lands_at_once(
        self, controller: PlayerController, provider: MockProvider
    ) -> None:
        """The volume path the announcements of the controller take sends one level."""
        device = _device(provider, "player_1")

        await controller._handle_cmd_volume_set("player_1", 70)
        await asyncio.sleep(1)

        assert device.levels == [70]

    async def test_enforcing_the_volume_limits_lands_at_once(
        self, controller: PlayerController, provider: MockProvider, mock_mass: MagicMock
    ) -> None:
        """A level the device reports above the maximum volume is set back in one go."""
        _configure(mock_mass, smooth={"player_1"}, values={CONF_MAX_VOLUME: 80})
        device = _device(provider, "player_1")
        device.report(100)

        assert controller._enforce_volume_limits(device.player)
        await asyncio.sleep(1)

        assert device.levels == [80]

    async def test_a_fake_mute_lands_at_once(
        self, controller: PlayerController, provider: MockProvider, mock_mass: MagicMock
    ) -> None:
        """A fake mute and its unmute each set one level."""
        _configure(mock_mass, smooth={"player_1"}, values={CONF_MUTE_CONTROL: PLAYER_CONTROL_FAKE})
        device = _device(provider, "player_1")

        await controller.cmd_volume_mute("player_1", True)
        await asyncio.sleep(1)
        await controller.cmd_volume_mute("player_1", False)
        await asyncio.sleep(1)

        assert device.levels == [0, 30]
