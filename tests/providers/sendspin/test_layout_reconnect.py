"""Tests for a Sendspin client that comes back with other formats, before or while it plays 5.1."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, Mock

import numpy as np
import pytest
from aiosendspin.clock import ManualClock
from aiosendspin.models import AudioCodec
from aiosendspin.models.core import ClientStatePayload
from aiosendspin.models.player import PlayerStatePayload, SupportedAudioFormat
from aiosendspin.noise.keys import Identity
from aiosendspin.noise.trust_store import InMemoryServerPairingStore
from aiosendspin.server import ClientConnectedEvent, SendspinServer
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.audio_transformers import TransformerPool
from aiosendspin.server.push_stream import MAIN_CHANNEL, PushStream

from music_assistant.constants import PlaybackMethod
from music_assistant.helpers.audio import fold_pcm_to_stereo
from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import _MemberPipeline, _PipelineConfig
from music_assistant.providers.sendspin.player import SendspinPlayer
from music_assistant.providers.sendspin.provider import SendspinProvider
from tests.providers.sendspin.bridge_harness import hello
from tests.providers.sendspin.test_member_layout import (
    LAYOUT_CLIENT,
    SIX_FIRST,
    _flac,
    _group,
    _member,
    _plays,
)
from tests.providers.sendspin.test_multi_channel_session import LEADER_ID, MEMBER_ID, _pcm
from tests.providers.sendspin.test_per_track_playback import _media
from tests.providers.sendspin.test_refresh_player import _make_provider
from tests.providers.sendspin.test_session_sample_rate import (
    FLAC_44K,
    FLAC_48K,
    FLAC_96K,
    OPUS_48K,
    _flow_item,
)

if TYPE_CHECKING:
    from aiosendspin.server.roles import AudioRequirements
    from aiosendspin.server.roles.player.v1 import PlayerV1Role

PCM_STEREO = SupportedAudioFormat(codec=AudioCodec.PCM, channels=2, sample_rate=48000, bit_depth=16)
_CHUNK_FRAMES = 4800
# every channel of the 5.1 audio holds this level, and so does its stereo mix
_LEVEL = 0.25


@pytest.fixture(autouse=True)
def _plays_item_by_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the player of these tests play a queue item by item."""
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.PLAYER_QUEUE)


def _stream_format(channels: int) -> SendspinAudioFormat:
    """Return the format a session prepares its audio in, in a number of channels."""
    return SendspinAudioFormat(
        sample_rate=48000, channels=channels, bit_depth=32, sample_type="float"
    )


def _come_back(
    player: SendspinPlayer, role: PlayerV1Role, formats: list[SupportedAudioFormat]
) -> None:
    """
    Let the connection of a client drop and come back, up to where its roles are attached.

    :param player: The player of the client.
    :param role: Its player role.
    :param formats: The formats the hello of the new connection lists.
    """
    role.on_disconnect()
    cast("Any", player.api).info.player_support.supported_formats = formats
    role.on_connect()
    # what the provider does once the roles of the new connection are attached
    SendspinProvider._set_format_again(cast("Any", player.provider), player.protocol_id)


def _role_format(role: PlayerV1Role) -> tuple[AudioCodec | None, int, int]:
    """Return the codec, the channel count and the sample rate a role plays in."""
    assert role.preferred_format is not None
    return role.preferred_codec, role.preferred_format.channels, role.preferred_format.sample_rate


class _WideStream:
    """A client that a playing session sends 5.1 audio, over a real push stream and player role."""

    def __init__(self) -> None:
        """Build the client and its session, which sends it nothing yet."""
        self.player, self.role = _member(LAYOUT_CLIENT, "5.1")
        _group(self.player)
        client = self.client = cast("Any", self.player.api)
        client.available = client.is_connected = True
        client.has_warm_reattached_roles = client.has_warm_disconnected_roles = False
        client.awaits_playback.return_value = client.awaits_role_state.return_value = False
        client.active_roles = [self.role]
        client._server.clock = ManualClock()
        client._server.loop = asyncio.get_running_loop()
        client.info.player_support.buffer_capacity = 1_000_000
        group = client.group
        group.transformer_pool = TransformerPool()
        self.stream = PushStream(loop=asyncio.get_running_loop(), clock=ManualClock(), group=group)
        group.on_role_format_changed.side_effect = self.stream.on_role_format_changed
        assert self.player.playback_session is not None
        self.session = self.player.playback_session
        # the channel of the 5.1 audio the session makes for the client
        self.channel = self.session._get_or_create_preassigned_channel(self.player.protocol_id)
        self.session._member_pipelines[self.player.protocol_id] = _MemberPipeline(
            self.player.protocol_id,
            self.channel,
            _PipelineConfig(True, (), input_channels=6, output_channels=6, on_layout=True),
        )
        self.stream.enable_pcm_cache_for_channel(self.channel)
        group.get_channel_for_player.side_effect = self.session._resolve_channel_for_player
        # per chunk the client was sent: the channel count of its format and the audio
        self.sent: list[tuple[int, bytes]] = []
        client.send_binary.side_effect = lambda data, **_: self.sent.append(
            (self.requirements().channels, data)
        )

    def requirements(self) -> AudioRequirements:
        """Return the format and the channel the role of the client takes its audio in."""
        requirements = self.role.get_audio_requirements()
        assert requirements is not None
        return requirements

    async def start(self) -> None:
        """Let the session send the client audio, as a start of it does."""
        await self.player._apply_preferred_format()
        _plays(self.player)
        self.session._push_stream = self.stream
        self.client.group.has_active_stream = True
        await self.commit(10)

    async def commit(self, chunks: int) -> None:
        """
        Let the session send audio: the 5.1 audio of the client and its stereo mix.

        :param chunks: The number of chunks.
        """
        wide = np.full((_CHUNK_FRAMES, 6), _LEVEL, dtype="<f4").tobytes()
        for _ in range(chunks):
            self.stream.prepare_audio(
                fold_pcm_to_stereo(wide, _pcm(6)), _stream_format(2), channel_id=MAIN_CHANNEL
            )
            self.stream.prepare_audio(wide, _stream_format(6), channel_id=self.channel)
            await self.stream.commit_audio()

    async def end_last_item(self) -> None:
        """Let the session end its last item, whose last audio is still to be played."""
        self.session._pull_channels = 6
        cast("Any", self.session)._get_output_plan = Mock(return_value=None)
        await self.session._restart_member_pipelines()
        await self.stream.flush_audio()

    def come_back(self, formats: list[SupportedAudioFormat]) -> None:
        """
        Let the connection of the client drop and come back, up to where its roles are attached.

        :param formats: The formats the hello of the new connection lists.
        """
        self.client.is_connected = False
        _come_back(self.player, self.role, formats)

    async def join(self, *, more_audio: bool = True) -> list[tuple[int, bytes]]:
        """
        Let the client that came back join the stream, and return what it is sent from there.

        :param more_audio: False for a session that has no audio left to send.
        """
        sent_before = len(self.sent)
        self.client.is_connected = True
        self.stream.on_role_join(self.role)
        for _ in range(100):
            if more_audio:
                await self.commit(1)
            if len(self.sent) > sent_before:
                break
            # a role that catches up at another sample rate makes its audio in a worker
            await asyncio.sleep(0.01)
        if more_audio:
            await self.commit(4)
        await self.stream.flush_audio()
        return self.sent[sent_before:]

    def restart_asked(self) -> bool:
        """Return whether the session was asked to look whether its stream has to start again."""
        call_later = cast("Mock", self.player.mass.call_later)
        if not call_later.called:
            return False
        call_later.assert_called_once_with(
            playback._RESTART_CHECK_DELAY_S,
            self.session._restart_when_due,
            self.session.playback_task,
            task_id=f"sendspin_layout_{self.player.protocol_id}",
        )
        return True


@pytest.mark.parametrize("formats", [[FLAC_48K], [PCM_STEREO]], ids=["FLAC", "PCM"])
async def test_a_client_that_comes_back_without_its_layout_gets_the_stereo_audio_until_the_restart(
    formats: list[SupportedAudioFormat],
) -> None:
    """A client that lists stereo only from now on never gets its 5.1 audio folded by its role."""
    rig = _WideStream()
    await rig.start()
    assert {channels for channels, _ in rig.sent} == {6}

    rig.come_back(formats)

    assert (rig.requirements().channels, rig.requirements().channel_id) == (2, MAIN_CHANNEL)
    # its stream starts again, in the layout it has by then
    assert rig.restart_asked()
    assert rig.session._restart_due()
    assert (rig.player.streamed_layout, rig.player.layout_channel_count()) == (6, None)
    sent = await rig.join()
    assert sent
    assert {channels for channels, _ in sent} == {2}
    if formats == [PCM_STEREO]:
        levels = np.concatenate([np.frombuffer(data, dtype="<i2") for _, data in sent]) / 32768
        # the mix the session made, not one of the role that is far louder
        assert np.allclose(levels, _LEVEL, atol=0.001)
    rig.stream.stop()


async def test_a_client_that_comes_back_while_the_last_audio_plays_gets_the_stereo_audio() -> None:
    """A client that comes back in stereo at the end of the last item gets the mix of the session."""
    rig = _WideStream()
    await rig.start()
    await rig.end_last_item()
    assert not rig.session._member_pipelines

    rig.come_back([PCM_STEREO])

    assert (rig.requirements().channels, rig.requirements().channel_id) == (2, MAIN_CHANNEL)
    sent = await rig.join(more_audio=False)
    assert sent
    levels = np.concatenate([np.frombuffer(data, dtype="<i2") for _, data in sent]) / 32768
    # the audio that is still to be played, not the 5.1 audio of it folded by the role
    assert np.allclose(levels, _LEVEL, atol=0.001)
    rig.stream.stop()


async def test_a_client_that_comes_back_with_its_layout_at_another_rate_is_set_to_it_again() -> (
    None
):
    """A client that lists its 5.1 format at another sample rate gets that before any audio."""
    rig = _WideStream()
    await rig.start()

    rig.come_back([FLAC_48K, _flac(6, 96000)])

    assert rig.role.preferred_format is not None
    assert (
        rig.role.preferred_codec,
        rig.role.preferred_format.channels,
        rig.role.preferred_format.sample_rate,
    ) == (AudioCodec.FLAC, 6, 96000)
    assert rig.requirements().channel_id == rig.channel
    assert not rig.restart_asked()
    assert not rig.session._restart_due()
    sent = await rig.join()
    assert sent
    assert {channels for channels, _ in sent} == {6}
    rig.stream.stop()


@pytest.mark.parametrize(
    "formats", [[FLAC_96K, FLAC_48K, OPUS_48K], [FLAC_44K, FLAC_48K, OPUS_48K]], ids=["96k", "44k"]
)
async def test_a_stereo_client_that_comes_back_plays_the_format_it_asks_for(
    formats: list[SupportedAudioFormat],
) -> None:
    """A stereo client that asks for Opus itself plays Opus before and after it comes back."""
    player, role = _member(formats)
    _group(player)
    asks_for_opus = ClientStatePayload(player=PlayerStatePayload(format=OPUS_48K))
    role.on_initial_client_state(asks_for_opus)
    await player.follow_session_sample_rate(_flow_item("item", 48000).streamdetails)
    _plays(player)
    assert _role_format(role) == (AudioCodec.OPUS, 2, 48000)

    _come_back(player, role, formats)
    role.on_initial_client_state(asks_for_opus)

    assert _role_format(role) == (AudioCodec.OPUS, 2, 48000)
    cast("Mock", player.mass.call_later).assert_not_called()


async def test_a_client_that_comes_back_with_a_layout_it_did_not_list_starts_its_stream_again() -> (
    None
):
    """A client that is sent stereo and lists its 5.1 format from now on is asked to start again."""
    player, role = _member([FLAC_48K, OPUS_48K], "5.1")
    _group(player)
    await player._apply_preferred_format()
    session = _plays(player)
    assert (player.streamed_layout, player.layout_channel_count()) == (None, None)

    _come_back(player, role, LAYOUT_CLIENT)

    assert (player.streamed_layout, player.layout_channel_count()) == (None, 6)
    # the stream is in stereo until it starts again, and so is the format
    assert _role_format(role) == (AudioCodec.FLAC, 2, 48000)
    cast("Mock", player.mass.call_later).assert_called_once_with(
        playback._RESTART_CHECK_DELAY_S,
        session._restart_when_due,
        session.playback_task,
        task_id=f"sendspin_layout_{player.protocol_id}",
    )


class _PlayingGroup:
    """A leader whose session plays a 5.1 item, and a client that is sent no audio, on a server."""

    def __init__(self, formats: list[SupportedAudioFormat]) -> None:
        """
        Build the leader, which plays, and the client, which is connected and idle.

        :param formats: The formats the hello of the idle client lists.
        """
        self.server = SendspinServer(
            asyncio.get_running_loop(),
            Identity.generate(),
            "test",
            client_session=MagicMock(),
            pairing_store=InMemoryServerPairingStore(),
            clock=ManualClock(),
        )
        self.players: dict[str, SendspinPlayer] = {}
        self.roles: dict[str, PlayerV1Role] = {}
        for player_id, listed in ((LEADER_ID, LAYOUT_CLIENT), (MEMBER_ID, formats)):
            player, _ = _member(listed, "5.1", player_id=player_id)
            player.api = self.server.get_or_create_client(player_id)
            player._attr_group_members = []
            player._attr_supported_features = set()
            cast("Any", player).update_state = Mock()
            self.players[player_id] = player
        self.leader, self.member = self.players[LEADER_ID], self.players[MEMBER_ID]
        self.member._provider = self.leader._provider
        provider = cast("Any", self.leader.provider)
        provider.server_api = self.server
        provider.get_protocol = provider.layout_owner = self.players.get
        self.connect(LEADER_ID, LAYOUT_CLIENT)
        self.connect(MEMBER_ID, formats)
        # the provider of the server, which hears of a connection that came back
        self.provider = _make_provider(None)
        cast("Any", self.provider.mass).players.get_protocol = self.players.get
        cast("Any", self.provider)._refresh_player_state = Mock()
        self.server.add_event_listener(
            lambda server, event: (
                self.provider.event_cb(server, event)
                if isinstance(event, ClientConnectedEvent)
                else None
            )
        )
        assert self.leader.playback_session is not None
        self.session = self.leader.playback_session

    def connect(self, player_id: str, formats: list[SupportedAudioFormat]) -> None:
        """
        Attach a connection of a client to the server, up to its first state.

        :param player_id: The client.
        :param formats: The formats its hello lists.
        """
        client = self.players[player_id].api
        payload = hello(player_id, "player@v1")
        payload.supported_roles = ["player@v1"]
        assert payload.player_support is not None
        payload.player_support.supported_formats = formats
        payload.player_support.buffer_capacity = 10_000_000
        client.attach_connection(
            MagicMock(is_server_initiated=True, uses_pre_spec_177_wire=False),
            client_info=payload,
            negotiated_roles=["player@v1"],
            active_roles=["player@v1"],
        )
        role = self.roles[player_id] = cast("PlayerV1Role", client.roles_by_family("player")[0])
        state = ClientStatePayload(player=PlayerStatePayload())
        client.release_all_role_holds()
        role.on_initial_client_state(state)
        client.mark_connected()

    async def start(self) -> None:
        """Let the session of the leader play a 5.1 item, as a start of it does."""
        for player in self.players.values():
            await player._apply_preferred_format()
        streamdetails = _flow_item("item", 48000).streamdetails
        streamdetails.audio_format.channels = 6
        session = cast("Any", self.session)
        session._item_streamdetails = streamdetails
        await self.leader.follow_session_sample_rate(streamdetails)
        session._pcm_format, session._pull_channels = _pcm(2), 6
        # no player of these tests has DSP
        session._get_output_plan = Mock(return_value=None)
        session._has_dsp_stage = Mock(return_value=False)
        cast("Any", self.leader.mass).config.get_player_dsp_config.return_value = MagicMock(
            enabled=False
        )
        session._push_stream = self.leader.api.group.start_stream(
            channel_resolver=self.session._resolve_channel_for_player
        )
        session._playback_running = True
        await self.session._sync_member_pipeline(LEADER_ID)
        # the item that plays, as the session opened it
        session._get_item_streamdetails = lambda _media: streamdetails
        self.session._item_starts = [(0, _media("item"))]
        self.session._item_pulls = {0: 6}

    async def come_back(self, formats: list[SupportedAudioFormat]) -> None:
        """
        Let the connection of the idle client drop and come back.

        :param formats: The formats the hello of the new connection lists.
        """
        self.member.api.detach_connection(None)
        self.connect(MEMBER_ID, formats)
        # the provider sets a format again after the event of the new connection
        await asyncio.sleep(0)

    async def stop(self) -> None:
        """End the session and the connections."""
        await self.session._clear_join_catchup()
        await self.session._clear_member_pipelines()
        self.leader.api.group.stop_stream()
        for player in self.players.values():
            player.api.detach_connection(None)
            player.api._cancel_cleanup()


@pytest.mark.parametrize(
    ("before", "after", "idle", "stale", "joined"),
    [
        # a client that lists its 5.1 format from now on
        ([FLAC_48K, OPUS_48K], LAYOUT_CLIENT, (None, 6), 2, 6),
        ([FLAC_48K, OPUS_48K], SIX_FIRST, (None, 6), 2, 6),
        # a client that lists stereo only from now on
        (LAYOUT_CLIENT, [FLAC_48K, OPUS_48K], (6, None), 6, None),
    ],
    ids=["gains 5.1", "gains 5.1 as its first format", "loses 5.1"],
)
async def test_an_idle_client_that_comes_back_joins_in_the_layout_it_has_by_then(
    before: list[SupportedAudioFormat],
    after: list[SupportedAudioFormat],
    idle: tuple[int | None, int | None],
    stale: int,
    joined: int | None,
) -> None:
    """A client that came back idle with another hello joins a playing group in its new layout."""
    rig = _PlayingGroup(before)
    await rig.start()
    session, member, role = rig.session, rig.member, rig.roles[MEMBER_ID]
    await rig.come_back(after)
    # nothing sets the layout of a client that is sent no audio
    assert (member.streamed_layout, member.layout_channel_count()) == idle

    group = rig.leader.api.group
    await group.add_client(member.api)
    # the first look at the client, by its group, still finds the layout of before
    assert session._pipeline_config_cache[MEMBER_ID].output_channels == stale
    await rig.leader._sync_membership_from_group(group)

    try:
        assert MEMBER_ID in session._members
        assert member.streamed_layout == member.layout_channel_count() == joined
        config = session._member_pipelines[MEMBER_ID].config
        assert config == session._pipeline_config_cache[MEMBER_ID]
        requirements = role.get_audio_requirements()
        assert requirements is not None
        if joined is None:
            assert (config.requires_transform, config.output_channels) == (False, 2)
            assert requirements.channel_id == MAIN_CHANNEL
        else:
            assert (config.input_channels, config.output_channels) == (6, joined)
            assert requirements.channel_id == session._preassigned_channels[MEMBER_ID]
        assert _role_format(role) == (AudioCodec.FLAC, joined or 2, 48000)
        # the look every join in a group with a layout asks for finds nothing to start again
        cast("Mock", rig.leader.mass.call_later).assert_called_once()
        assert not session._restart_due()
    finally:
        await rig.stop()


async def test_a_client_that_comes_back_is_set_to_its_format_once_its_roles_are_attached() -> None:
    """The provider sets the format of a player again after the event of its new connection."""
    player = Mock(spec=SendspinPlayer)
    provider = _make_provider(player)

    provider.event_cb(cast("SendspinServer", None), ClientConnectedEvent("c"))

    # aiosendspin attaches the roles of the new connection after the event
    player.on_reconnected.assert_not_called()
    await asyncio.sleep(0)
    player.on_reconnected.assert_called_once_with()


async def test_a_client_that_is_sent_no_audio_keeps_what_its_role_picked() -> None:
    """Only a client that a session sends audio is set to its format again when it comes back."""
    player, role = _member(LAYOUT_CLIENT, "5.1")
    _group(player)
    await player._apply_preferred_format()
    role.set_preferred_format = Mock()  # type: ignore[method-assign]

    player.on_reconnected()

    role.set_preferred_format.assert_not_called()
    cast("Mock", player.mass.call_later).assert_not_called()
