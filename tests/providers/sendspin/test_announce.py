"""Tests for the routing and timing of announcements mixed into Sendspin playback."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.constants import PLAYER_CONTROL_NONE
from music_assistant_models.enums import ContentType, PlayerFeature
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.helpers.announcements import (
    ANNOUNCEMENT_DUCK_DB,
    ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS,
    ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS,
)
from music_assistant.models.player_protocol import (
    AnnouncementFeature,
    NativeAnnouncementUnavailable,
)
from music_assistant.providers.sendspin import announce
from music_assistant.providers.sendspin.announce_overlay import AnnouncementOverlay
from music_assistant.providers.sendspin.bridge_role import BridgePlayerRole
from music_assistant.providers.sendspin.player import SendspinPlayer

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=2
)
ANNOUNCE_DATA = {
    "announcement_url": "http://example.local/doorbell.mp3",
    "pre_announce": False,
    "pre_announce_url": "",
}
# server-clock time the fake session starts an announcement at
START_US = 50_000_000
CLIP_SECONDS = 2.0

pytestmark = pytest.mark.usefixtures("virtual_clock")


class _FakeSession:
    """Stands in for a playback session that starts every announcement at START_US."""

    def __init__(self, leader_id: str = "leader") -> None:
        self.player = SimpleNamespace(protocol_id=leader_id)
        self.pcm_format = PCM_FORMAT
        self.plays_audio = True
        self.mixable = True
        self.earliest_us: int | None = START_US - 1_000_000
        # whether the audio of an announcement is sent to the players at once
        self.sends_audio = True
        # whether the players take the cut the announcement needs
        self.takes_cut = True
        self.overlays: list[AnnouncementOverlay] = []
        self.ended: list[AnnouncementOverlay] = []

    def can_mix_announcement(self) -> bool:
        return self.plays_audio and self.mixable

    def earliest_announcement_us(self) -> int | None:
        return self.earliest_us

    def mix_announcement(self, overlay: AnnouncementOverlay) -> bool:
        if not self.can_mix_announcement() or (
            self.overlays and self.overlays[-1] not in self.ended
        ):
            return False
        self.overlays.append(overlay)
        if not self.takes_cut:
            overlay.fail(NativeAnnouncementUnavailable("the audio it was sent cannot be replaced"))
            return True
        overlay.start(0)
        if self.sends_audio:
            overlay.on_committed(0, START_US, overlay.duration_us)
        return True

    def end_announcement(self, overlay: AnnouncementOverlay) -> None:
        self.ended.append(overlay)
        overlay.cancel()


def _render(key: str = "doorbell") -> MagicMock:
    """Build a finished announcement render of CLIP_SECONDS."""
    render = MagicMock()
    render.key = key
    render.duration = CLIP_SECONDS
    render.wait_finished = AsyncMock(return_value=CLIP_SECONDS)

    async def get_stream(_pcm_format: AudioFormat) -> AsyncIterator[bytes]:
        yield np.full(int(48000 * CLIP_SECONDS) * 2, 0.25, dtype=np.float32).tobytes()

    render.get_stream = get_stream
    return render


def _mass(render: MagicMock) -> MagicMock:
    mass = MagicMock()
    mass.players.cmd_volume_set = AsyncMock()
    mass.players.scale_volume_to_device = MagicMock(side_effect=lambda _player_id, level: level)
    mass.create_task = MagicMock(
        side_effect=lambda coro, *_a, **_k: asyncio.get_running_loop().create_task(coro)
    )
    renderer = mass.streams.announcement_renderer
    renderer.acquire = MagicMock(return_value=render)
    renderer.release = AsyncMock()
    renderer.get_for_player = MagicMock(return_value=None)
    renderer.get = MagicMock(return_value=render)
    return mass


def _client(*, timed_clear: bool = True, family: str = "player") -> MagicMock:
    """Build a Sendspin client with one audio role."""
    role = MagicMock()
    role.supports_timestamped_clear.return_value = timed_clear
    client = MagicMock(active_roles=[role])
    client.roles_by_family = MagicMock(side_effect=lambda asked: [role] if asked == family else [])
    return client


def _bridge_client(*, takes_timed_clears: bool) -> MagicMock:
    """
    Build the Sendspin client of a bridged player, with the role every bridge has.

    :param takes_timed_clears: Whether its bridge takes a clear of the audio from a time
        on, as the AirPlay bridge does and the squeezelite and Chromecast bridges do not.
    """
    role = BridgePlayerRole(client=MagicMock())
    role.setup_audio_requirements()
    if takes_timed_clears:
        role.take_timed_clears(MagicMock(), lambda: 2550)
    client = MagicMock(active_roles=[role])
    client.roles_by_family = MagicMock(
        side_effect=lambda asked: [role] if asked == "player" else []
    )
    return client


def _provider(now_us: Callable[[], int] = lambda: START_US - 2_000_000) -> MagicMock:
    provider = MagicMock()
    provider.server_api.clock.now_us = now_us
    provider.group_announcements = {}
    provider.announce_plans = {}
    return provider


def _make_player(
    name: str,
    session: _FakeSession,
    mass: MagicMock,
    provider: MagicMock,
    *,
    volume_level: int | None = 20,
    output_delay_us: int = 0,
) -> MagicMock:
    """Build a Sendspin player that plays alone in the given session."""
    player = MagicMock()
    # found among the protocols of the member of a group by its class
    player.__class__ = SendspinPlayer  # type: ignore[assignment]
    player.protocol_id = name
    player.display_name = name
    player.mass = mass
    player.provider = provider
    player.logger = logging.getLogger("test.sendspin.announce")
    player.playback_session = session
    player.output_delay_us = output_delay_us
    player.player.player_id = f"pl_{name}"
    player.player.name = name
    player.player.active_group = None
    player.player.volume_level = volume_level
    player.player.volume_control = "native"
    # the volume of the player is that of its Sendspin client
    player.player.volume_control_for_output = MagicMock(return_value="native")
    player.player.own_protocol = player
    player.player.attached_protocols = {name: player}
    player.player.logger = player.logger
    player.session_players = MagicMock(return_value=[player])
    player.api.group.clients = [_client()]
    return player


def _make_group(
    session: _FakeSession, mass: MagicMock, provider: MagicMock, *names: str, group_id: str = "grp"
) -> list[MagicMock]:
    """Build the players of one session that play for a group player, which announces."""
    players = [_make_player(name, session, mass, provider) for name in names]
    for player in players:
        player.session_players = MagicMock(return_value=players)
        player.api.group.clients = [_client() for _ in players]
    _announce_on_group(mass, *players, group_id=group_id)
    return players


def _announce_on_group(mass: MagicMock, *players: MagicMock, group_id: str = "grp") -> None:
    """Have a group player that holds the players announce."""
    for player in players:
        player.player.active_group = group_id
    mass.players.iter_group_members = MagicMock(return_value=[p.player for p in players])
    mass.streams.announcement_renderer.get_for_player = MagicMock(
        side_effect=lambda player_id: ANNOUNCE_DATA if player_id == group_id else None
    )


def _announcement(group_id: str | None = None) -> PlayerMedia:
    """
    Build the announcement a player is asked to play.

    :param group_id: The group player that announces, for a call to one of its members.
    """
    custom_data: dict[str, Any] = dict(ANNOUNCE_DATA)
    if group_id is not None:
        custom_data["group_player_id"] = group_id
    return PlayerMedia(uri="http://mass.local/announcement.mp3", custom_data=custom_data)


def _record_timeline(
    monkeypatch: pytest.MonkeyPatch, mass: MagicMock
) -> list[tuple[str, str, float]]:
    """
    Record the volume commands and the instants waited for, without spending the waits.

    :return: The ordered log of ("hold", "", server-clock us) and ("volume", player id, level).
    """
    events: list[tuple[str, str, float]] = []

    async def wait_until(
        _overlay: AnnouncementOverlay, instant_us: int, _now_us: Callable[[], int]
    ) -> bool:
        events.append(("hold", "", instant_us))
        return True

    monkeypatch.setattr(AnnouncementOverlay, "wait_until", wait_until)
    monkeypatch.setattr(AnnouncementOverlay, "wait_ended", AsyncMock())
    mass.players.cmd_volume_set = AsyncMock(
        side_effect=lambda player_id, level: events.append(("volume", player_id, level))
    )
    return events


# -- which session an announcement is mixed into --------------------------------


def test_player_that_plays_alone_mixes_the_announcement_into_its_session() -> None:
    """A player alone in a playing session gets the announcement mixed in."""
    session = _FakeSession()
    player = _make_player("solo", session, _mass(_render()), _provider())

    assert announce.offers_announcement(player)
    assert announce.announcement_session(player) is cast("Any", session)


def test_legacy_clients_get_the_mix_too() -> None:
    """Allowing clients that may not follow the spec does not keep the mix away."""
    session = _FakeSession()
    provider = _provider()
    provider.server_api.allow_noncompliant_clients = True
    player = _make_player("solo", session, _mass(_render()), provider)

    assert announce.offers_announcement(player)
    assert announce.announcement_session(player) is cast("Any", session)


def test_no_offer_without_playback_to_mix_into() -> None:
    """A player whose session sends no audio, or a protocol without a player, offers nothing."""
    session = _FakeSession()
    player = _make_player("solo", session, _mass(_render()), _provider())

    session.plays_audio = False
    assert not announce.offers_announcement(player)
    assert announce.announcement_session(player) is None
    session.plays_audio = True
    player.player = None
    assert not announce.offers_announcement(player)


def test_offered_mix_that_cannot_start_now_has_no_session() -> None:
    """Whether the audio that was sent lets the announcement start soon shows when it is asked."""
    session = _FakeSession()
    session.mixable = False
    player = _make_player("solo", session, _mass(_render()), _provider())

    assert announce.offers_announcement(player)
    assert announce.announcement_session(player) is None


def test_offer_reads_nothing_that_resolves_the_channel_of_a_player() -> None:
    """The offer is part of the player's features, which resolving a channel reads back."""
    session = MagicMock(plays_audio=True)
    player = _make_player("solo", cast("Any", session), _mass(_render()), _provider())
    (client,) = player.api.group.clients
    (role,) = client.active_roles

    assert announce.offers_announcement(player)

    role.get_audio_requirements.assert_not_called()
    session.can_mix_announcement.assert_not_called()
    session.earliest_announcement_us.assert_not_called()


def test_member_of_a_session_only_mixes_when_its_group_announces() -> None:
    """One mix is heard on every player of a session, so it needs all of them to be meant."""
    session = _FakeSession()
    mass = _mass(_render())
    member, _other = _make_group(session, mass, _provider(), "one", "two")

    assert announce.offers_announcement(member)
    assert announce.announcement_session(member) is cast("Any", session)
    # addressed alone, while the others of its session play on
    mass.streams.announcement_renderer.get_for_player = MagicMock(return_value=None)
    assert not announce.offers_announcement(member)
    assert announce.announcement_session(member) is None


def test_no_offer_with_a_bridged_player_that_takes_no_timed_clear_in_the_session() -> None:
    """A squeezelite or Chromecast bridge only takes a clear of all its audio."""
    session = _FakeSession()
    mass = _mass(_render())
    member, bridged = _make_group(session, mass, _provider(), "one", "two")
    for player in (member, bridged):
        player.api.group.clients = [_client(), _bridge_client(takes_timed_clears=False)]

    assert not announce.offers_announcement(member)
    assert not announce.offers_announcement(bridged)
    assert announce.announcement_session(member) is None


def test_group_with_a_bridged_player_that_takes_timed_clears_gets_the_mix() -> None:
    """An AirPlay speaker in a group that announces plays the mix of its session too."""
    session = _FakeSession()
    mass = _mass(_render())
    member, bridged = _make_group(session, mass, _provider(), "one", "two")
    for player in (member, bridged):
        player.api.group.clients = [_client(), _bridge_client(takes_timed_clears=True)]

    assert announce.offers_announcement(member)
    assert announce.offers_announcement(bridged)
    assert announce.announcement_session(bridged) is cast("Any", session)


def test_bridged_player_that_plays_alone_leaves_the_announcement_to_the_protocol_it_rides_on() -> (
    None
):
    """
    A bridged player alone in its session announces through the protocol under its bridge.

    That protocol mixes the clip into the audio it sends, which starts sooner than the mix
    of the session. The session mixes it when that protocol does not, and for a group that
    announces, whose members play the clip together.
    """
    session = _FakeSession()
    mass = _mass(_render())
    player = _make_player("bridged", session, mass, _provider())
    player.api.group.clients = [_bridge_client(takes_timed_clears=True)]
    underlying = MagicMock(supported_features={PlayerFeature.PLAY_ANNOUNCEMENT})
    player.underlying_protocol_id = "airplay"
    player.player.attached_protocols["airplay"] = underlying

    assert not announce.offers_announcement(player)
    assert announce.announcement_session(player) is None

    underlying.supported_features = set()
    assert announce.offers_announcement(player)

    underlying.supported_features = {PlayerFeature.PLAY_ANNOUNCEMENT}
    _announce_on_group(mass, player)
    assert announce.offers_announcement(player)
    assert announce.announcement_session(player) is cast("Any", session)


def test_player_that_is_no_bridge_mixes_the_announcement_itself() -> None:
    """A Sendspin client rides on no other protocol, so its session mixes the clip."""
    session = _FakeSession()
    player = _make_player("solo", session, _mass(_render()), _provider())
    player.underlying_protocol_id = None

    assert announce.offers_announcement(player)


def test_no_mix_when_another_audio_role_takes_no_timed_clear() -> None:
    """A role that is no player but gets the audio keeps the cut from being made."""
    session = _FakeSession()
    player = _make_player("solo", session, _mass(_render()), _provider())
    player.api.group.clients = [_client(), _client(timed_clear=False, family="visualizer")]

    assert announce.offers_announcement(player)
    assert announce.announcement_session(player) is None


# -- what the player reports and where its announcement goes ---------------------


def _real_player(monkeypatch: pytest.MonkeyPatch, *, offers: bool, volume: bool = True) -> Any:
    """Build a real Sendspin player that does or does not offer to mix announcements in."""
    player = SendspinPlayer.__new__(SendspinPlayer)
    player._protocol_id = "kitchen"
    player._cache = {}
    player._attr_supported_features = set()
    player.logger = MagicMock()
    player._player = cast(
        "Any",
        SimpleNamespace(
            name="Kitchen",
            active_group=None,
            volume_control="native" if volume else PLAYER_CONTROL_NONE,
            volume_level=30 if volume else None,
        ),
    )
    monkeypatch.setattr(announce, "offers_announcement", lambda _player: offers)
    return player


def test_mixing_player_announces_in_place_at_the_announcement_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While its playback can take the mix, the player announces in place, with volume."""
    player = _real_player(monkeypatch, offers=True)

    assert PlayerFeature.PLAY_ANNOUNCEMENT in player.supported_features
    assert player.announcement_features == {
        AnnouncementFeature.COORDINATES_START,
        AnnouncementFeature.SUPPORTS_VOLUME,
        AnnouncementFeature.APPLIES_VOLUME,
    }
    # the feature is not stored: it goes when the playback does
    monkeypatch.setattr(announce, "offers_announcement", lambda _player: False)
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in player.supported_features
    assert player.announcement_features == {AnnouncementFeature.SUPPORTS_VOLUME}


def test_player_without_a_volume_to_set_claims_no_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that takes no volume command mixes the clip in at the level it plays at."""
    player = _real_player(monkeypatch, offers=True, volume=False)

    assert player.announcement_features == {AnnouncementFeature.COORDINATES_START}


async def test_player_hands_the_announcement_to_the_mix(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mix is the only way a Sendspin player plays an announcement itself."""
    player = _real_player(monkeypatch, offers=True)
    mixed = AsyncMock()
    monkeypatch.setattr(announce, "play_announcement", mixed)
    announcement = _announcement()

    await player.play_announcement(announcement, 50)

    mixed.assert_awaited_once_with(player, announcement, 50)


async def test_player_that_cannot_mix_leaves_the_announcement_to_the_controller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An announcement that comes when nothing can be mixed in is handed back."""
    player = _real_player(monkeypatch, offers=False)
    player.mass = _mass(_render())
    player._provider = _provider()

    with pytest.raises(NativeAnnouncementUnavailable):
        await player.play_announcement(_announcement(), 50)


# -- the announcement itself -------------------------------------------------------


async def test_volume_goes_up_in_the_lead_in_and_back_in_the_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The volume is raised inside the ducked lead-in and restored after the clip."""
    session = _FakeSession()
    mass = _mass(_render())
    player = _make_player("solo", session, mass, _provider(), volume_level=20)
    events = _record_timeline(monkeypatch, mass)

    await announce.play_announcement(player, _announcement(), 50)

    (overlay,) = session.overlays
    assert events == [
        ("hold", "", START_US + ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS * 1000),
        ("volume", "pl_solo", 50),
        (
            "hold",
            "",
            START_US + overlay.clip_end_us + ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS * 1000,
        ),
        ("volume", "pl_solo", 20),
    ]
    assert overlay.clip_end_us == 500_000 + int(CLIP_SECONDS * 1_000_000)
    assert session.ended == [overlay]


async def test_volume_commands_are_sent_the_output_delay_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that plays 5 s before its timestamps gets its volume commands 5 s sooner."""
    session = _FakeSession()
    mass = _mass(_render())
    player = _make_player(
        "delayed", session, mass, _provider(), volume_level=20, output_delay_us=5_000_000
    )
    events = _record_timeline(monkeypatch, mass)

    await announce.play_announcement(player, _announcement(), 50)

    (overlay,) = session.overlays
    holds = [instant for kind, _, instant in events if kind == "hold"]
    assert holds == [
        START_US + ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS * 1000 - 5_000_000,
        START_US + overlay.clip_end_us + ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS * 1000 - 5_000_000,
    ]


async def test_members_of_a_group_share_one_mix_and_keep_their_own_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The calls for the members of a session use one overlay, each with its own timing."""
    session = _FakeSession()
    mass = _mass(_render())
    provider = _provider()
    near, far = _make_group(session, mass, provider, "near", "far")
    near.player.volume_level = 20
    far.player.volume_level = 40
    far.output_delay_us = 3_000_000
    events = _record_timeline(monkeypatch, mass)

    await asyncio.gather(
        announce.play_announcement(near, _announcement("grp"), 50),
        announce.play_announcement(far, _announcement("grp"), 50),
    )

    (overlay,) = session.overlays
    assert session.ended == [overlay]
    assert sorted(event for event in events if event[0] == "volume") == [
        ("volume", "pl_far", 40),
        ("volume", "pl_far", 50),
        ("volume", "pl_near", 20),
        ("volume", "pl_near", 50),
    ]
    raise_at = START_US + ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS * 1000
    assert {raise_at, raise_at - 3_000_000} <= {instant for kind, _, instant in events}
    # the member that changes most (20 -> 50) sets how far the music goes down
    music = np.full(48000 * 2, 0.5, dtype=np.float32).tobytes()
    mixed = np.frombuffer(overlay.mix(music, 500_000, PCM_FORMAT), dtype="<f4")
    duck = 10 ** (ANNOUNCEMENT_DUCK_DB / 20)
    assert mixed[0] == pytest.approx(0.5 * duck / (50 / 20) ** 1.5 + 0.25, abs=1e-6)


async def test_sessions_of_one_group_start_at_one_instant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Players of a group that each play in a session of their own share the start."""
    mass = _mass(_render())
    provider = _provider()
    quick, slow = _FakeSession("quick"), _FakeSession("slow")
    slow.earliest_us = START_US + 700_000
    one = _make_player("one", quick, mass, provider)
    two = _make_player("two", slow, mass, provider)
    _announce_on_group(mass, one, two)
    _record_timeline(monkeypatch, mass)

    await asyncio.gather(
        announce.play_announcement(one, _announcement("grp"), None),
        announce.play_announcement(two, _announcement("grp"), None),
    )

    # the session that needs the most lead decides for both
    assert quick.overlays[0].not_before_us == slow.earliest_us
    assert slow.overlays[0].not_before_us == slow.earliest_us


async def test_call_that_names_no_group_is_not_the_announcement_of_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same clip asked for on a member itself is another announcement than its group's."""
    session = _FakeSession()
    mass = _mass(_render())
    one = _make_player("one", session, mass, _provider())
    # its group player announces the very same audio
    _announce_on_group(mass, one)
    _record_timeline(monkeypatch, mass)

    await announce.play_announcement(one, _announcement(), None)
    await announce.play_announcement(one, _announcement("grp"), None)

    # the call for the group played too: the one before it did not stand in for it
    assert len(session.overlays) == 2


async def test_group_is_mixed_into_all_of_its_sessions_or_none() -> None:
    """A session that cannot take the mix has every member hand the announcement back."""
    mass = _mass(_render())
    provider = _provider()
    quick, slow = _FakeSession("quick"), _FakeSession("slow")
    slow.mixable = False
    one = _make_player("one", quick, mass, provider)
    two = _make_player("two", slow, mass, provider)
    _announce_on_group(mass, one, two)

    for member in (one, two):
        with pytest.raises(NativeAnnouncementUnavailable, match="not every player of its group"):
            await asyncio.wait_for(announce.play_announcement(member, _announcement("grp"), 50), 1)

    assert quick.overlays == []
    assert slow.overlays == []
    mass.players.cmd_volume_set.assert_not_awaited()


async def test_group_is_not_mixed_into_a_session_that_plays_for_a_player_outside_it() -> None:
    """An announcement is only heard on the players of the group it is meant for."""
    mass = _mass(_render())
    provider = _provider()
    # group "x" plays on a and b in one session, and has an announcement of its own going
    together = _FakeSession("a")
    a, b = _make_group(together, mass, provider, "a", "b", group_id="x")
    # group "y" holds a and c, and c plays in a session of its own
    alone = _FakeSession("c")
    c = _make_player("c", alone, mass, provider)
    members = {"x": [a.player, b.player], "y": [a.player, c.player]}
    mass.players.get_player = MagicMock(side_effect=lambda group_id: group_id)
    mass.players.iter_group_members = MagicMock(side_effect=lambda group_id: members[group_id])
    mass.streams.announcement_renderer.get_for_player = MagicMock(
        side_effect=lambda player_id: dict(ANNOUNCE_DATA) if player_id in members else None
    )
    assert announce.offers_announcement(a)

    # b, which is no member of "y", would hear what is mixed into the session of a
    for member in (a, c):
        with pytest.raises(NativeAnnouncementUnavailable, match="not every player of its group"):
            await asyncio.wait_for(announce.play_announcement(member, _announcement("y"), 50), 1)

    assert together.overlays == []
    assert alone.overlays == []


async def test_group_is_asked_once_whether_its_sessions_take_the_mix() -> None:
    """Every member gets the answer the first call found, also when a session changed since."""
    mass = _mass(_render())
    provider = _provider()
    quick, slow = _FakeSession("quick"), _FakeSession("slow")
    slow.mixable = False
    one = _make_player("one", quick, mass, provider)
    two = _make_player("two", slow, mass, provider)
    _announce_on_group(mass, one, two)

    with pytest.raises(NativeAnnouncementUnavailable):
        await asyncio.wait_for(announce.play_announcement(one, _announcement("grp"), 50), 1)
    slow.mixable = True
    with pytest.raises(NativeAnnouncementUnavailable):
        await asyncio.wait_for(announce.play_announcement(two, _announcement("grp"), 50), 1)

    assert slow.overlays == []


async def test_member_whose_session_plays_nothing_for_the_group_hands_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that comes later only takes part in what its session has for the announcement."""
    session = _FakeSession()
    mass = _mass(_render())
    provider = _provider()
    one, two = _make_group(session, mass, provider, "one", "two")
    _record_timeline(monkeypatch, mass)
    await announce.play_announcement(one, _announcement("grp"), 50)

    # it moved to a session of its own since the first call came
    elsewhere = _FakeSession("elsewhere")
    two.playback_session = elsewhere
    two.session_players = MagicMock(return_value=[two])

    with pytest.raises(NativeAnnouncementUnavailable, match="not every player of its group"):
        await announce.play_announcement(two, _announcement("grp"), 50)
    assert elsewhere.overlays == []


async def test_playback_that_stops_ends_the_announcement_and_restores_the_volume() -> None:
    """A stop during the clip returns the call, with the volume back where it was."""
    session = _FakeSession()
    mass = _mass(_render())
    now_us = START_US
    player = _make_player("solo", session, mass, _provider(lambda: now_us), volume_level=20)

    call = asyncio.create_task(announce.play_announcement(player, _announcement(), 50))
    for _ in range(20):
        await asyncio.sleep(0)
    # past the lead-in: the volume is up and the clip plays
    now_us = START_US + 1_000_000
    await asyncio.sleep(0.25)
    mass.players.cmd_volume_set.assert_awaited_once_with("pl_solo", 50)

    session.overlays[0].cancel()
    await asyncio.wait_for(call, 1)
    for _ in range(5):
        await asyncio.sleep(0)

    assert mass.players.cmd_volume_set.await_args_list[-1].args == ("pl_solo", 20)


async def test_player_without_a_volume_to_set_mixes_without_volume_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a volume to set the clip plays at the level the player has."""
    session = _FakeSession()
    mass = _mass(_render())
    player = _make_player("solo", session, mass, _provider())
    player.player.volume_control = PLAYER_CONTROL_NONE
    events = _record_timeline(monkeypatch, mass)

    await announce.play_announcement(player, _announcement(), 50)

    assert len(session.overlays) == 1
    assert events == []


async def test_mix_that_cannot_start_when_asked_is_handed_back() -> None:
    """Audio that keeps the announcement waiting too long leaves it to the controller."""
    session = _FakeSession()
    session.mixable = False
    mass = _mass(_render())
    player = _make_player("solo", session, mass, _provider())

    with pytest.raises(NativeAnnouncementUnavailable, match="cannot be mixed into"):
        await announce.play_announcement(player, _announcement(), 50)

    assert session.overlays == []
    mass.players.cmd_volume_set.assert_not_awaited()


async def test_playback_that_changes_while_the_clip_is_rendered_hands_it_back() -> None:
    """A session that stopped, or changed its format, by the time the clip is there refuses it."""
    session = _FakeSession()
    render = _render()
    get_stream = render.get_stream

    async def slow_stream(pcm_format: AudioFormat) -> AsyncIterator[bytes]:
        session.mixable = False
        async for chunk in get_stream(pcm_format):
            yield chunk

    render.get_stream = slow_stream
    mass = _mass(render)
    player = _make_player("solo", session, mass, _provider())

    with pytest.raises(NativeAnnouncementUnavailable, match="its playback ended"):
        await asyncio.wait_for(announce.play_announcement(player, _announcement(), 50), 1)

    assert session.overlays == []
    mass.players.cmd_volume_set.assert_not_awaited()


async def test_cut_the_players_refuse_hands_the_announcement_back() -> None:
    """An announcement the session could not place is left to the controller."""
    session = _FakeSession()
    session.takes_cut = False
    mass = _mass(_render())
    player = _make_player("solo", session, mass, _provider())

    with pytest.raises(NativeAnnouncementUnavailable, match="cannot be replaced"):
        await announce.play_announcement(player, _announcement(), 50)

    mass.players.cmd_volume_set.assert_not_awaited()


async def test_playback_that_stops_before_the_clip_was_sent_hands_it_back() -> None:
    """A stop before any audio of the announcement was sent leaves it to the controller."""
    session = _FakeSession()
    session.sends_audio = False
    mass = _mass(_render())
    player = _make_player("solo", session, mass, _provider())

    call = asyncio.create_task(announce.play_announcement(player, _announcement(), 50))
    for _ in range(20):
        await asyncio.sleep(0)
    # what the session does with an announcement when its playback ends
    session.overlays[0].cancel()

    with pytest.raises(NativeAnnouncementUnavailable, match="before the announcement started"):
        await asyncio.wait_for(call, 1)
    mass.players.cmd_volume_set.assert_not_awaited()


async def test_member_whose_call_comes_after_the_mix_failed_is_handed_back_too() -> None:
    """Every member of a group gets the same answer, so the group can play it instead."""
    session = _FakeSession()
    session.takes_cut = False
    mass = _mass(_render())
    one, late = _make_group(session, mass, _provider(), "one", "late")

    with pytest.raises(NativeAnnouncementUnavailable):
        await announce.play_announcement(one, _announcement("grp"), 50)
    with pytest.raises(NativeAnnouncementUnavailable):
        await announce.play_announcement(late, _announcement("grp"), 50)

    assert len(session.overlays) == 1


async def test_announcement_nobody_waits_for_any_more_is_taken_out_of_the_session() -> None:
    """A call that is cancelled before the clip started leaves nothing in the session audio."""
    session = _FakeSession()
    session.sends_audio = False
    player = _make_player("solo", session, _mass(_render()), _provider())

    call = asyncio.create_task(announce.play_announcement(player, _announcement(), 50))
    for _ in range(20):
        await asyncio.sleep(0)
    (overlay,) = session.overlays
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    for _ in range(5):
        await asyncio.sleep(0)

    assert session.ended == [overlay]


@pytest.mark.parametrize(
    ("prev_level", "announce_level", "max_volume", "gain"),
    [
        (20, 50, 100, (50 / 20) ** 1.5),
        # a volume limit of 60: logical 20 and 50 land on device 12 and 30
        (20, 50, 60, (30 / 12) ** 1.5),
        (50, 20, 100, (20 / 50) ** 1.5),
        (30, 30, 100, 1.0),
        (0, 40, 100, float("inf")),
        (0, 0, 100, 1.0),
    ],
)
def test_volume_gain_follows_the_sendspin_volume_curve(
    prev_level: int, announce_level: int, max_volume: int, gain: float
) -> None:
    """The gain of a volume change is that of the device levels on the spec's curve."""
    mass = _mass(_render())
    mass.players.scale_volume_to_device = MagicMock(
        side_effect=lambda _player_id, level: (level * max_volume) // 100
    )
    player = _make_player("solo", _FakeSession(), mass, _provider(), volume_level=prev_level)

    assert announce._volume_gain(player, announce_level) == pytest.approx(gain)
    assert announce._volume_gain(player, None) == 1.0


async def test_volume_is_put_back_after_the_clip_as_it_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that stalls keeps the announcement, and its volume, until the clip was sent."""
    session = _FakeSession()
    session.sends_audio = False
    mass = _mass(_render())
    player = _make_player("solo", session, mass, _provider(), volume_level=20)
    events = _record_timeline(monkeypatch, mass)

    call = asyncio.create_task(announce.play_announcement(player, _announcement(), 50))
    for _ in range(20):
        await asyncio.sleep(0)
    (overlay,) = session.overlays
    # only the first audio of the lead-in was sent before the source stalled
    overlay.on_committed(0, START_US, 100_000)
    for _ in range(20):
        await asyncio.sleep(0)

    assert events == [
        ("hold", "", START_US + ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS * 1000),
        ("volume", "pl_solo", 50),
    ]
    assert not call.done()

    # the rest is sent 7 s later than back to back
    overlay.on_committed(100_000, START_US + 7_100_000, overlay.duration_us - 100_000)
    await asyncio.wait_for(call, 1)

    assert events[2:] == [
        (
            "hold",
            "",
            START_US + 7_000_000 + overlay.clip_end_us + ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS * 1000,
        ),
        ("volume", "pl_solo", 20),
    ]


async def test_cancelled_call_leaves_the_announcement_to_the_other_players(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that is cancelled does not end the announcement for the rest of its session."""
    session = _FakeSession()
    session.sends_audio = False
    mass = _mass(_render())
    one, two = _make_group(session, mass, _provider(), "one", "two")
    events = _record_timeline(monkeypatch, mass)
    cancelled = asyncio.create_task(announce.play_announcement(one, _announcement("grp"), 50))
    waiting = asyncio.create_task(announce.play_announcement(two, _announcement("grp"), 50))
    for _ in range(20):
        await asyncio.sleep(0)
    (overlay,) = session.overlays

    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    overlay.on_committed(0, START_US, overlay.duration_us)
    await asyncio.wait_for(waiting, 1)

    assert [event for event in events if event[0] == "volume"] == [
        ("volume", "pl_two", 50),
        ("volume", "pl_two", 20),
    ]
    assert session.ended == [overlay]


async def test_call_that_comes_after_the_announcement_played_does_not_play_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member whose call comes late heard the clip with the call of another member."""
    session = _FakeSession()
    mass = _mass(_render())
    one, late = _make_group(session, mass, _provider(), "one", "late")
    events = _record_timeline(monkeypatch, mass)

    await announce.play_announcement(one, _announcement("grp"), 50)
    await announce.play_announcement(late, _announcement("grp"), 50)

    assert len(session.overlays) == 1
    assert {player_id for kind, player_id, _ in events if kind == "volume"} == {"pl_one"}


async def test_call_that_comes_while_the_clip_plays_joins_it() -> None:
    """A member whose call comes after the clip started plays along, in the mix as it is."""
    session = _FakeSession()
    mass = _mass(_render())
    now_us = START_US
    one, late = _make_group(session, mass, _provider(lambda: now_us), "one", "late")
    one.player.volume_level = 20
    late.player.volume_level = 45

    first = asyncio.create_task(announce.play_announcement(one, _announcement("grp"), 50))
    for _ in range(20):
        await asyncio.sleep(0)
    now_us = START_US + 1_000_000
    # no other announcement could start now, which is nothing to the one that plays
    session.mixable = False
    joined = asyncio.create_task(announce.play_announcement(late, _announcement("grp"), 50))
    await asyncio.sleep(0.25)

    (overlay,) = session.overlays
    assert sorted(call.args for call in mass.players.cmd_volume_set.await_args_list) == [
        ("pl_late", 50),
        ("pl_one", 50),
    ]
    # the music under the clip stays as the first call placed it (20 -> 50)
    music = np.full(48000 * 2, 0.5, dtype=np.float32).tobytes()
    mixed = np.frombuffer(overlay.mix(music, 500_000, PCM_FORMAT), dtype="<f4")
    duck = 10 ** (ANNOUNCEMENT_DUCK_DB / 20)
    assert mixed[0] == pytest.approx(0.5 * duck / (50 / 20) ** 1.5 + 0.25, abs=1e-6)

    overlay.cancel()
    await asyncio.wait_for(asyncio.gather(first, joined), 1)


async def test_same_clip_asked_for_again_on_one_player_plays_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An announcement on one player is no part of another one with the same audio."""
    # every request for this clip gets the same render, for as long as one of them holds it
    mass = _mass(_render())
    provider = _provider()
    first_session, second_session = _FakeSession("first"), _FakeSession("second")
    second_session.sends_audio = False
    first = _make_player("first", first_session, mass, provider)
    second = _make_player("second", second_session, mass, provider)
    _record_timeline(monkeypatch, mass)
    still_playing = asyncio.create_task(announce.play_announcement(second, _announcement(), None))

    await announce.play_announcement(first, _announcement(), None)
    # asked for again while the second player still plays the clip
    await announce.play_announcement(first, _announcement(), None)

    assert len(first_session.overlays) == 2
    assert first_session.ended == first_session.overlays
    (overlay,) = second_session.overlays
    overlay.on_committed(0, START_US, overlay.duration_us)
    await asyncio.wait_for(still_playing, 1)


async def test_group_that_announces_the_same_clip_again_plays_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The calls of one group announcement share a mix, those of the next one get their own."""
    session = _FakeSession()
    mass = _mass(_render())
    one, two = _make_group(session, mass, _provider(), "one", "two")
    _record_timeline(monkeypatch, mass)

    await announce.play_announcement(one, _announcement("grp"), None)
    await announce.play_announcement(two, _announcement("grp"), None)
    assert len(session.overlays) == 1

    # the group announces again: the same audio, registered anew
    again = dict(ANNOUNCE_DATA)
    mass.streams.announcement_renderer.get_for_player = MagicMock(
        side_effect=lambda player_id: again if player_id == "grp" else None
    )
    await announce.play_announcement(one, _announcement("grp"), None)
    await announce.play_announcement(two, _announcement("grp"), None)

    assert len(session.overlays) == 2
    assert len(one.provider.group_announcements) == 1


async def test_volume_through_another_control_is_not_made_up_for_or_sent_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The curve and the output delay are those of the client, not of an amplifier."""
    session = _FakeSession()
    mass = _mass(_render())
    player = _make_player(
        "solo", session, mass, _provider(), volume_level=20, output_delay_us=5_000_000
    )
    player.player.volume_control_for_output = MagicMock(return_value="media_player.amplifier")
    events = _record_timeline(monkeypatch, mass)

    await announce.play_announcement(player, _announcement(), 50)

    (overlay,) = session.overlays
    assert events == [
        ("hold", "", START_US + ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS * 1000),
        ("volume", "pl_solo", 50),
        (
            "hold",
            "",
            START_US + overlay.clip_end_us + ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS * 1000,
        ),
        ("volume", "pl_solo", 20),
    ]
    # the music under the clip gets the plain duck
    music = np.full(48000 * 2, 0.5, dtype=np.float32).tobytes()
    mixed = np.frombuffer(overlay.mix(music, 500_000, PCM_FORMAT), dtype="<f4")
    assert mixed[0] == pytest.approx(0.5 * 10 ** (ANNOUNCEMENT_DUCK_DB / 20) + 0.25, abs=1e-6)
    # neither does the native volume of a device this client is only an output of
    player.player.volume_control_for_output = MagicMock(return_value="native")
    player.player.own_protocol = MagicMock()
    assert announce._volume_gain(player, 50) == 1.0
