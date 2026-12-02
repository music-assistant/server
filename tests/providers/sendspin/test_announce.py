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
from music_assistant_models.enums import ContentType, PlaybackState, PlayerFeature
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.helpers.announcements import (
    ANNOUNCEMENT_DUCK_DB,
    ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS,
    ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS,
)
from music_assistant.models.player_protocol import AnnouncementFeature
from music_assistant.providers.sendspin import announce
from music_assistant.providers.sendspin.announce_overlay import AnnouncementOverlay
from music_assistant.providers.sendspin.player import SendspinPlayer
from tests.providers.sendspin.test_hass_announce import ENTITY_ID, _hass_provider
from tests.providers.sendspin.test_hass_announce import _player as _bare_player

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from music_assistant.mass import MusicAssistant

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


class _FakeSession:
    """Stands in for a playback session that starts every announcement at START_US."""

    def __init__(self, leader_id: str = "leader") -> None:
        self.player = SimpleNamespace(protocol_id=leader_id)
        self.pcm_format = PCM_FORMAT
        self.mixable = True
        self.earliest_us: int | None = START_US - 1_000_000
        # whether the audio of an announcement is sent to the players at once
        self.sends_audio = True
        self.overlays: list[AnnouncementOverlay] = []
        self.ended: list[AnnouncementOverlay] = []

    def can_mix_announcement(self) -> bool:
        return self.mixable

    def earliest_announcement_us(self) -> int | None:
        return self.earliest_us

    def mix_announcement(self, overlay: AnnouncementOverlay) -> bool:
        if not self.mixable or (self.overlays and self.overlays[-1] not in self.ended):
            return False
        self.overlays.append(overlay)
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


def _client(*, keeps_audio: bool = True, timed_clear: bool = True) -> MagicMock:
    """Build a Sendspin client with one audio role."""
    role = MagicMock()
    role.supports_timestamped_clear.return_value = timed_clear
    client = MagicMock(active_roles=[role])
    client.keeps_audio = keeps_audio
    return client


def _provider(now_us: Callable[[], int] = lambda: START_US - 2_000_000) -> MagicMock:
    provider = MagicMock()
    provider.server_api.allow_noncompliant_clients = False
    provider.server_api.clock.now_us = now_us
    provider.keeps_audio_at_timed_clear = MagicMock(side_effect=lambda client: client.keeps_audio)
    provider.session_announcements = {}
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
        player.player.active_group = group_id
        player.api.group.clients = [_client() for _ in players]
    mass.streams.announcement_renderer.get_for_player = MagicMock(
        side_effect=lambda player_id: ANNOUNCE_DATA if player_id == group_id else None
    )
    return players


def _announcement() -> PlayerMedia:
    return PlayerMedia(uri="http://mass.local/announcement.mp3", custom_data=dict(ANNOUNCE_DATA))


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

    assert announce.announcement_session(player) is cast("Any", session)


def test_no_mix_without_playback_to_mix_into() -> None:
    """An idle player, or one whose audio is about to end, is left to the controller."""
    session = _FakeSession()
    session.mixable = False
    player = _make_player("solo", session, _mass(_render()), _provider())

    assert announce.announcement_session(player) is None


def test_member_of_a_session_only_mixes_when_its_group_announces() -> None:
    """One mix is heard on every player of a session, so it needs all of them to be meant."""
    session = _FakeSession()
    mass = _mass(_render())
    member, _other = _make_group(session, mass, _provider(), "one", "two")

    assert announce.announcement_session(member) is cast("Any", session)
    # addressed alone, while the others of its session play on
    mass.streams.announcement_renderer.get_for_player = MagicMock(return_value=None)
    assert announce.announcement_session(member) is None


def test_no_mix_when_a_client_of_the_session_would_drop_its_audio() -> None:
    """A client known to drop its audio at a timed clear keeps the whole session out."""
    session = _FakeSession()
    player = _make_player("solo", session, _mass(_render()), _provider())
    player.api.group.clients = [_client(), _client(keeps_audio=False)]

    assert announce.announcement_session(player) is None


def test_no_mix_when_a_role_cannot_keep_audio_before_a_cut() -> None:
    """A bridged player in the session takes no timed clear at all."""
    session = _FakeSession()
    player = _make_player("solo", session, _mass(_render()), _provider())
    player.api.group.clients = [_client(), _client(timed_clear=False)]

    assert announce.announcement_session(player) is None


def test_no_mix_for_legacy_clients_or_an_unattached_protocol() -> None:
    """Clients that may not follow the spec, and a protocol without a player, get no mix."""
    session = _FakeSession()
    provider = _provider()
    player = _make_player("solo", session, _mass(_render()), provider)

    provider.server_api.allow_noncompliant_clients = True
    assert announce.announcement_session(player) is None
    provider.server_api.allow_noncompliant_clients = False
    player.player = None
    assert announce.announcement_session(player) is None


# -- what the player reports and where its announcement goes ---------------------


def _real_player(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mixable: bool,
    volume: bool = True,
    playing: bool = False,
    session_players: int = 1,
) -> Any:
    """Build a real Sendspin player whose session does or does not mix announcements in."""
    player = _bare_player()
    player._player = cast(
        "Any",
        SimpleNamespace(
            name="Kitchen",
            volume_control="native" if volume else PLAYER_CONTROL_NONE,
            volume_level=30 if volume else None,
            playback_state=PlaybackState.PLAYING if playing else PlaybackState.IDLE,
        ),
    )
    monkeypatch.setattr(
        announce, "announcement_session", lambda _player: object() if mixable else None
    )
    monkeypatch.setattr(
        SendspinPlayer, "session_players", lambda _self: [object()] * session_players
    )
    return player


def test_mixing_player_announces_in_place_at_the_announcement_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While its playback can take the mix, the player announces in place, with volume."""
    player = _real_player(monkeypatch, mixable=True)

    assert PlayerFeature.PLAY_ANNOUNCEMENT in player.supported_features
    assert player.announcement_features == {
        AnnouncementFeature.COORDINATES_START,
        AnnouncementFeature.SUPPORTS_VOLUME,
        AnnouncementFeature.APPLIES_VOLUME,
    }
    # the feature is not stored: it goes when the playback does
    monkeypatch.setattr(announce, "announcement_session", lambda _player: None)
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in player.supported_features
    assert player.announcement_features == {AnnouncementFeature.SUPPORTS_VOLUME}


def test_player_without_a_volume_to_set_claims_no_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that takes no volume command mixes the clip in at the level it plays at."""
    player = _real_player(monkeypatch, mixable=True, volume=False)

    assert player.announcement_features == {AnnouncementFeature.COORDINATES_START}


def test_idle_speaker_that_keeps_its_audio_does_not_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Such a speaker is left to the controller, which plays the clip at the wanted volume."""
    player = _real_player(monkeypatch, mixable=False)
    player.hass_sw_version = "2026.12.0 (Dec 17 2026, 09:30:00)"
    player.set_hass_announce_entity(ENTITY_ID)

    assert PlayerFeature.PLAY_ANNOUNCEMENT not in player.supported_features
    assert player.announcement_features == {AnnouncementFeature.SUPPORTS_VOLUME}


def test_speaker_announced_on_alone_among_others_relays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While it plays along with others, a speaker ducks by itself through Home Assistant."""
    player = _real_player(monkeypatch, mixable=False, playing=True, session_players=2)
    player.hass_sw_version = "2026.12.0 (Dec 17 2026, 09:30:00)"
    player.set_hass_announce_entity(ENTITY_ID)

    assert PlayerFeature.PLAY_ANNOUNCEMENT in player.supported_features
    assert player.announcement_features == set()
    # not once the others stopped playing, or without a Home Assistant entity
    player._player.playback_state = PlaybackState.IDLE
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in player.supported_features
    player._player.playback_state = PlaybackState.PLAYING
    player.set_hass_announce_entity(None)
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in player.supported_features


async def test_speaker_that_drops_its_audio_relays_what_cannot_be_mixed_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Firmware that drops its audio at a timed clear announces through Home Assistant."""
    player = _real_player(monkeypatch, mixable=False)
    player.hass_sw_version = "26.11.0 (ESPHome 2026.11.0b4)"
    hass = _hass_provider({})
    player.mass = cast("MusicAssistant", SimpleNamespace(get_provider=lambda _domain: hass))
    player.set_hass_announce_entity(ENTITY_ID)
    mixed = AsyncMock()
    monkeypatch.setattr(announce, "play_announcement", mixed)
    announcement = _announcement()

    assert PlayerFeature.PLAY_ANNOUNCEMENT in player.supported_features
    assert player.announcement_features == set()
    await player.play_announcement(announcement, 50)

    hass.play_announcement_on_entity.assert_awaited_once_with(ENTITY_ID, announcement)
    mixed.assert_not_awaited()


async def test_mix_wins_over_the_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    """A speaker with a Home Assistant entity mixes the clip in whenever it can."""
    player = _real_player(monkeypatch, mixable=True)
    hass = _hass_provider({})
    player.mass = cast("MusicAssistant", SimpleNamespace(get_provider=lambda _domain: hass))
    player.set_hass_announce_entity(ENTITY_ID)
    mixed = AsyncMock()
    monkeypatch.setattr(announce, "play_announcement", mixed)
    announcement = _announcement()

    assert AnnouncementFeature.APPLIES_VOLUME in player.announcement_features
    await player.play_announcement(announcement, 50)

    mixed.assert_awaited_once_with(player, announcement, 50)
    hass.play_announcement_on_entity.assert_not_awaited()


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
        announce.play_announcement(near, _announcement(), 50),
        announce.play_announcement(far, _announcement(), 50),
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
    # the member that changes least (40 -> 50) sets how far the music goes down
    music = np.full(48000 * 2, 0.5, dtype=np.float32).tobytes()
    mixed = np.frombuffer(overlay.mix(music, 500_000, PCM_FORMAT), dtype="<f4")
    duck = 10 ** (ANNOUNCEMENT_DUCK_DB / 20)
    assert mixed[0] == pytest.approx(0.5 * duck / (50 / 40) ** 1.5 + 0.25, abs=1e-6)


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
    for player in (one, two):
        player.player.active_group = "grp"
        player.player.attached_protocols = {player.protocol_id: player}
    mass.streams.announcement_renderer.get_for_player = MagicMock(
        side_effect=lambda player_id: ANNOUNCE_DATA if player_id == "grp" else None
    )
    mass.players.iter_group_members = MagicMock(return_value=[one.player, two.player])
    monkeypatch.setattr("music_assistant.providers.sendspin.player.SendspinPlayer", MagicMock)
    _record_timeline(monkeypatch, mass)

    await asyncio.gather(
        announce.play_announcement(one, _announcement(), None),
        announce.play_announcement(two, _announcement(), None),
    )

    # the session that needs the most lead decides for both
    assert quick.overlays[0].not_before_us == slow.earliest_us
    assert slow.overlays[0].not_before_us == slow.earliest_us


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


async def test_announcement_fails_when_the_playback_is_gone() -> None:
    """A playback that ended before the clip could be mixed in fails the announcement."""
    session = _FakeSession()
    session.mixable = False
    player = _make_player("solo", session, _mass(_render()), _provider())

    with pytest.raises(PlayerCommandFailed, match="no playback of its own"):
        await announce.play_announcement(player, _announcement(), 50)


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
    cancelled = asyncio.create_task(announce.play_announcement(one, _announcement(), 50))
    waiting = asyncio.create_task(announce.play_announcement(two, _announcement(), 50))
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

    await announce.play_announcement(one, _announcement(), 50)
    await announce.play_announcement(late, _announcement(), 50)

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

    first = asyncio.create_task(announce.play_announcement(one, _announcement(), 50))
    for _ in range(20):
        await asyncio.sleep(0)
    now_us = START_US + 1_000_000
    joined = asyncio.create_task(announce.play_announcement(late, _announcement(), 50))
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
    second_session.overlays[0].cancel()
    await asyncio.wait_for(still_playing, 1)


async def test_group_that_announces_the_same_clip_again_plays_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The calls of one group announcement share a mix, those of the next one get their own."""
    session = _FakeSession()
    mass = _mass(_render())
    one, two = _make_group(session, mass, _provider(), "one", "two")
    _record_timeline(monkeypatch, mass)

    await announce.play_announcement(one, _announcement(), None)
    await announce.play_announcement(two, _announcement(), None)
    assert len(session.overlays) == 1

    # the group announces again: the same audio, registered anew
    again = dict(ANNOUNCE_DATA)
    mass.streams.announcement_renderer.get_for_player = MagicMock(
        side_effect=lambda player_id: again if player_id == "grp" else None
    )
    await announce.play_announcement(one, _announcement(), None)
    await announce.play_announcement(two, _announcement(), None)

    assert len(session.overlays) == 2
    assert len(one.provider.session_announcements) == 1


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
