"""Tests for the 5.1 and 7.1 layouts of a Sendspin player: its formats and what it is streamed in."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from aiosendspin.models import AudioCodec
from aiosendspin.models.core import ClientStatePayload
from aiosendspin.models.player import PlayerStatePayload, SupportedAudioFormat
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.constants import CONF_PLAYBACK_QUALITY, PlaybackMethod
from music_assistant.models.player_protocol import PlayableFormat, playable_formats_for
from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.multi_channel import SpeakerOutput
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from music_assistant.providers.sendspin.player import SendspinPlayer
from tests.providers.sendspin.test_playback_quality import ALL_CODECS
from tests.providers.sendspin.test_session_sample_rate import (
    FLAC_44K,
    FLAC_48K,
    FLAC_96K,
    OPUS_48K,
    _player,
)


def _flac(channels: int, sample_rate: int = 48000, bit_depth: int = 24) -> SupportedAudioFormat:
    """Return a FLAC format of a client in a number of channels."""
    return SupportedAudioFormat(
        codec=AudioCodec.FLAC, channels=channels, sample_rate=sample_rate, bit_depth=bit_depth
    )


if TYPE_CHECKING:
    from aiosendspin.server.roles.player.v1 import PlayerV1Role

PCM_8CH = SupportedAudioFormat(codec=AudioCodec.PCM, channels=8, sample_rate=48000, bit_depth=16)
# a client that plays stereo, 5.1 and 7.1 in FLAC, and stereo in Opus
LAYOUT_CLIENT = [FLAC_48K, FLAC_96K, _flac(6), _flac(6, 96000), _flac(8), OPUS_48K]
# a client that lists its 5.1 format first
SIX_FIRST = [_flac(6), FLAC_48K, OPUS_48K]


@pytest.fixture(autouse=True)
def _plays_item_by_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the players of these tests play a queue item by item, unless a test sets another way."""
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.PLAYER_QUEUE)


def _member(
    formats: list[SupportedAudioFormat],
    output_channels: str = "stereo",
    *,
    player_id: str = "client-0",
    playback_quality: str | None = None,
) -> tuple[SendspinPlayer, PlayerV1Role]:
    """
    Build a Sendspin player with an output channels setting.

    :param formats: The formats the client lists.
    :param output_channels: The value of its output channels setting.
    :param player_id: The client id.
    :param playback_quality: The value of its playback quality setting, None for its default.
    """
    player, role = _player(formats, player_id=player_id, playback_quality=playback_quality)
    audio = cast("Any", player.mass.streams.audio)
    audio.get_output_channels = MagicMock(return_value=output_channels)
    provider = cast("MagicMock", player.provider)
    provider.speaker_output.side_effect = SpeakerOutput
    player.playback_session = SendspinPlaybackSession(player)
    return player, role


def _set_playback_quality(player: SendspinPlayer, playback_quality: str) -> None:
    """Change the playback quality setting of a player."""
    values = {CONF_PLAYBACK_QUALITY: playback_quality}
    cast("MagicMock", player._config).get_value.side_effect = lambda key, default=None: values.get(
        key, default
    )
    cast("Any", player.mass).config.get_protocol_value.side_effect = (
        lambda _protocol_id, key, default=None: values.get(key, default)
    )


def _group(*members: SendspinPlayer) -> SendspinPlayer:
    """Put players in one Sendspin group and return its leader, the first of them."""
    by_id = {member.protocol_id: member for member in members}
    clients = [member.api for member in members]
    for member in members:
        cast("Any", member.api.group).clients = clients
        cast("MagicMock", member.provider).get_protocol = by_id.get
        cast("MagicMock", member.provider).layout_owner = by_id.get
    return members[0]


@pytest.mark.parametrize(
    "formats", [[FLAC_48K], [OPUS_48K, FLAC_48K, FLAC_44K], ALL_CODECS, [FLAC_96K, FLAC_44K]]
)
def test_a_client_without_a_layout_keeps_its_playable_formats(
    formats: list[SupportedAudioFormat],
) -> None:
    """A client that lists stereo formats only has the playable formats it had without layouts."""
    player, role = _player(formats)

    assert player.playable_formats == playable_formats_for(
        [ContentType(fmt.codec.value) for fmt in formats], player._played_sample_rates(role)
    )
    assert all(playable.channels == (2,) for playable in player.playable_formats)


def test_a_layout_is_listed_with_the_rates_of_its_own_formats() -> None:
    """Each layout a client lists is a playable format of its codec, with its own rates."""
    player, _ = _player(
        [FLAC_48K, FLAC_96K, _flac(6), _flac(6, 96000), _flac(6, 48000, 16), _flac(8), PCM_8CH]
    )

    layouts = [playable for playable in player.playable_formats if playable.channels != (2,)]

    assert layouts == [
        PlayableFormat(ContentType.FLAC, (48000,), (16, 24), channels=(6,)),
        PlayableFormat(ContentType.FLAC, (96000,), (24,), channels=(6,)),
        PlayableFormat(ContentType.FLAC, (48000,), (24,), channels=(8,)),
        PlayableFormat(ContentType.PCM, (48000,), (16,), channels=(8,)),
    ]


@pytest.mark.parametrize(
    ("formats", "output_channels", "playback_quality", "layout"),
    [
        (LAYOUT_CLIENT, "5.1", None, 6),
        (LAYOUT_CLIENT, "7.1", None, 8),
        (LAYOUT_CLIENT, "stereo", None, None),
        (LAYOUT_CLIENT, "left", None, None),
        # Opus has no layout, so the client is streamed in stereo
        (LAYOUT_CLIENT, "5.1", "compressed", None),
        # a layout the client does not list
        ([FLAC_48K, _flac(6)], "7.1", None, None),
        ([FLAC_48K, FLAC_96K], "5.1", None, None),
    ],
)
def test_a_client_has_the_layout_its_setting_asks_for_and_its_codec_lists(
    formats: list[SupportedAudioFormat],
    output_channels: str,
    playback_quality: str | None,
    layout: int | None,
) -> None:
    """A client is streamed in 5.1 or 7.1 when its setting asks for it in its streamed codec."""
    player, _ = _member(formats, output_channels, playback_quality=playback_quality)

    assert player.layout_channel_count() == layout


def test_a_speaker_of_a_multi_channel_player_has_no_layout() -> None:
    """A speaker that plays the channels of a multi-channel player is streamed as that asks."""
    player, _ = _member(LAYOUT_CLIENT, "5.1")
    provider = cast("MagicMock", player.provider)
    provider.speaker_output.side_effect = lambda _client_id: SpeakerOutput("multi-channel-player")

    assert player.layout_channel_count() is None


def test_a_client_without_a_layout_format_is_not_asked_for_its_settings() -> None:
    """A client that lists stereo formats only has no layout without a look at its settings."""
    player, _ = _member(ALL_CODECS, "5.1")
    audio = cast("Any", player.mass.streams.audio)

    assert player.layout_channel_count() is None
    audio.get_output_channels.assert_not_called()
    cast("MagicMock", player.provider).speaker_output.assert_not_called()


@pytest.mark.parametrize(
    ("member_layouts", "source_channels", "pulled"),
    [
        # no member with a layout: stereo, whatever the source
        (("stereo", "stereo"), None, 2),
        (("stereo", "stereo"), 6, 2),
        (("stereo",), 8, 2),
        # with one, a source keeps the nearest of 5.1 and 7.1 it has
        (("stereo", "5.1"), None, 8),
        (("stereo", "5.1"), 1, 2),
        (("stereo", "5.1"), 2, 2),
        (("stereo", "5.1"), 4, 6),
        (("stereo", "5.1"), 6, 6),
        (("stereo", "5.1"), 8, 8),
        (("7.1", "5.1"), 6, 6),
        (("7.1",), 8, 8),
        (("5.1",), 12, 8),
    ],
)
def test_a_source_is_pulled_in_its_own_layout_while_a_member_has_one(
    member_layouts: tuple[str, ...], source_channels: int | None, pulled: int
) -> None:
    """The group pulls a wide source in the layout of the source, and in stereo without a layout."""
    leader = _group(
        *(
            _member(LAYOUT_CLIENT, layout, player_id=f"client-{index}")[0]
            for index, layout in enumerate(member_layouts)
        )
    )

    assert leader.pull_channel_count(source_channels) == pulled


@pytest.mark.parametrize(
    ("member_layouts", "pulled"),
    [
        (("stereo", "stereo"), 2),
        (("5.1",), 6),
        (("7.1", "7.1"), 8),
        # members that differ share a stereo stream
        (("stereo", "5.1"), 2),
        (("7.1", "5.1"), 2),
    ],
)
@pytest.mark.parametrize("source_channels", [None, 2, 6, 8])
def test_a_continuous_stream_has_the_layout_all_members_share(
    monkeypatch: pytest.MonkeyPatch,
    member_layouts: tuple[str, ...],
    pulled: int,
    source_channels: int | None,
) -> None:
    """A continuous stream is pulled in one layout for every source: that of all its members."""
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.CONTINUOUS)
    leader = _group(
        *(
            _member(LAYOUT_CLIENT, layout, player_id=f"client-{index}")[0]
            for index, layout in enumerate(member_layouts)
        )
    )

    assert leader.pull_channel_count(source_channels) == pulled


def test_a_silent_client_has_no_say_in_what_is_pulled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client that renders no audio does not keep a continuous stream in stereo."""
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.CONTINUOUS)
    leader = _group(_member(LAYOUT_CLIENT, "5.1")[0], _member(ALL_CODECS, player_id="display")[0])
    provider = cast("MagicMock", leader.provider)
    provider.is_silent_client.side_effect = lambda client_id: client_id == "display"

    assert leader.pull_channel_count(None) == 6


@pytest.mark.parametrize(
    ("member_layouts", "continuous", "source_channels"),
    [
        (("stereo", "stereo"), False, 6),
        (("stereo", "5.1"), False, 2),
        (("stereo", "5.1"), False, 6),
        (("stereo", "5.1"), False, 8),
        (("stereo", "display", "5.1"), True, 2),
        (("7.1", "display", "7.1"), True, 2),
    ],
)
async def test_a_session_pulls_an_item_as_its_group_pulls_a_source_of_those_channels(
    monkeypatch: pytest.MonkeyPatch,
    member_layouts: tuple[str, ...],
    continuous: bool,
    source_channels: int,
) -> None:
    """A session that starts asks each item in the channel count its leader gives the core."""
    if continuous:
        monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.CONTINUOUS)
    members = [
        _member(
            ALL_CODECS if layout == "display" else LAYOUT_CLIENT,
            "stereo" if layout == "display" else layout,
            player_id=f"{layout}-{index}",
        )[0]
        for index, layout in enumerate(member_layouts)
    ]
    leader = _group(*members)
    for member in members:
        # as a start does for every member
        await member._apply_preferred_format()
    provider = cast("MagicMock", leader.provider)
    provider.is_silent_client.side_effect = lambda client_id: client_id.startswith("display")
    session = SendspinPlaybackSession(leader)
    source_format = AudioFormat(channels=source_channels)
    monkeypatch.setattr(
        session,
        "_get_item_streamdetails",
        lambda _media: SimpleNamespace(decoded_audio_format=source_format),
    )

    assert session._item_pull_channels(MagicMock()) == leader.pull_channel_count(source_channels)


def test_a_session_pulls_an_item_without_stream_details_in_stereo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item the queue holds no stream details of is asked in stereo."""
    leader = _group(_member(LAYOUT_CLIENT, "5.1")[0])
    leader.streamed_layout = 6
    session = SendspinPlaybackSession(leader)
    monkeypatch.setattr(session, "_get_item_streamdetails", lambda _media: None)

    assert session._item_pull_channels(MagicMock()) == 2


@pytest.mark.parametrize("session_rate", [None, 44100, 48000, 96000])
@pytest.mark.parametrize(
    ("formats", "output_channels", "channels"),
    [(LAYOUT_CLIENT, "5.1", 6), (LAYOUT_CLIENT, "7.1", 8), (SIX_FIRST, "5.1", 6)],
)
async def test_a_client_with_a_layout_is_always_set_to_a_format_of_it(
    formats: list[SupportedAudioFormat],
    output_channels: str,
    channels: int,
    session_rate: int | None,
) -> None:
    """The format of a client with a layout is set, also where it would pick that format itself."""
    player, role = _member(formats, output_channels)
    player._session_sample_rate = session_rate

    await player._apply_preferred_format()

    assert role._state().preferred_format_override is not None
    assert role.preferred_format is not None
    assert role.preferred_format.channels == channels
    assert role.preferred_codec == AudioCodec.FLAC
    listed_rates = {fmt.sample_rate for fmt in formats if fmt.channels == channels}
    assert role.preferred_format.sample_rate == (
        session_rate if session_rate in listed_rates else 48000
    )


async def test_a_format_the_client_asks_for_does_not_replace_its_layout() -> None:
    """A client set to 5.1 that asks for stereo itself keeps the format its audio is made in."""
    player, role = _member(SIX_FIRST, "5.1")
    await player._apply_preferred_format()

    role.on_initial_client_state(ClientStatePayload(player=PlayerStatePayload(format=FLAC_48K)))
    await player._apply_preferred_format()

    assert role.preferred_format is not None
    assert role.preferred_format.channels == player.layout_channel_count() == 6


@pytest.mark.parametrize("requested", [OPUS_48K, FLAC_48K])
@pytest.mark.parametrize("formats", [SIX_FIRST, [OPUS_48K, _flac(6), FLAC_48K]])
async def test_a_format_the_client_asks_for_while_it_plays_leaves_its_layout_and_the_pull(
    formats: list[SupportedAudioFormat], requested: SupportedAudioFormat
) -> None:
    """A codec the client asks for itself changes neither its layout nor what its group pulls."""
    player, role = _member(formats, "5.1")
    _group(player)
    await player._apply_preferred_format()
    # the role tells its player, as it does for a client that is connected
    role.emit_client_event = lambda event: player.event_cb(player.api, event)  # type: ignore[method-assign]
    cast("Any", player.api.group).has_active_stream = True

    role.on_client_state(ClientStatePayload(player=PlayerStatePayload(format=requested)))

    assert player.layout_channel_count() == player.streamed_layout == 6
    assert player.pull_channel_count(6) == 6
    assert role.preferred_format is not None
    assert (role.preferred_format.channels, role.preferred_codec) == (6, AudioCodec.FLAC)


def _plays(leader: SendspinPlayer, *members: SendspinPlayer) -> SendspinPlaybackSession:
    """Let the session of a leader send it and its members audio, and return that session."""
    session = leader.playback_session
    assert session is not None
    session._playback_running = True
    session._members.update(member.protocol_id for member in members)
    return session


_LAYOUT_CHANGES = pytest.mark.parametrize(
    ("formats", "before", "output_channels", "playback_quality", "kept", "at_next_start"),
    [
        (LAYOUT_CLIENT, ("5.1", None), "stereo", None, (6, AudioCodec.FLAC), (2, AudioCodec.FLAC)),
        (LAYOUT_CLIENT, ("5.1", None), "7.1", None, (6, AudioCodec.FLAC), (8, AudioCodec.FLAC)),
        # Opus has no layout, so the client goes on in stereo
        (
            LAYOUT_CLIENT,
            ("5.1", None),
            "5.1",
            "compressed",
            (6, AudioCodec.FLAC),
            (2, AudioCodec.OPUS),
        ),
        (LAYOUT_CLIENT, ("stereo", None), "5.1", None, (2, AudioCodec.FLAC), (6, AudioCodec.FLAC)),
        # and a lossless quality brings the layout the client was set to all along
        (
            LAYOUT_CLIENT,
            ("5.1", "compressed"),
            "5.1",
            "lossless_compressed",
            (2, AudioCodec.OPUS),
            (6, AudioCodec.FLAC),
        ),
        (
            SIX_FIRST,
            ("5.1", "compressed"),
            "5.1",
            "lossless_compressed",
            (2, AudioCodec.OPUS),
            (6, AudioCodec.FLAC),
        ),
    ],
    ids=["to stereo", "to 7.1", "to Opus", "to 5.1", "Opus to 5.1", "Opus to its first format"],
)


@_LAYOUT_CHANGES
@pytest.mark.parametrize("is_leader", [True, False])
async def test_a_client_that_is_sent_audio_keeps_its_layout_until_its_stream_starts_again(
    formats: list[SupportedAudioFormat],
    before: tuple[str, str | None],
    output_channels: str,
    playback_quality: str | None,
    kept: tuple[int, AudioCodec],
    at_next_start: tuple[int, AudioCodec],
    is_leader: bool,
) -> None:
    """A change of layout leaves the format of a client that plays, and asks for a restart."""
    other, _ = _member(LAYOUT_CLIENT, player_id="client-1")
    player, role = _member(formats, before[0], playback_quality=before[1])
    await player._apply_preferred_format()
    assert role.preferred_format is not None
    assert (role.preferred_format.channels, role.preferred_codec) == kept
    leader = _group(*((player, other) if is_leader else (other, player)))
    session = _plays(leader, other if is_leader else player)
    streamed_layout = player.streamed_layout
    call_later = cast("MagicMock", leader.mass.call_later)

    cast("Any", player.mass.streams.audio).get_output_channels.return_value = output_channels
    if playback_quality is not None:
        _set_playback_quality(player, playback_quality)
    await player._apply_preferred_format()

    assert role.preferred_format is not None
    assert (role.preferred_format.channels, role.preferred_codec) == kept
    assert player.streamed_layout == session._member_layout(player.protocol_id) == streamed_layout
    assert player.layout_channel_count() != streamed_layout
    call_later.assert_called_once_with(
        playback._RESTART_CHECK_DELAY_S,
        session._restart_when_due,
        session.playback_task,
        task_id=f"sendspin_layout_{leader.protocol_id}",
    )

    # the start that follows sets the formats of the members before it sends them audio
    session._playback_running = False
    await player._apply_preferred_format()

    assert (role.preferred_format.channels, role.preferred_codec) == at_next_start
    assert player.streamed_layout == player.layout_channel_count()
    call_later.assert_called_once()


@_LAYOUT_CHANGES
async def test_a_client_that_is_sent_no_audio_gets_another_layout_at_once(
    formats: list[SupportedAudioFormat],
    before: tuple[str, str | None],
    output_channels: str,
    playback_quality: str | None,
    kept: tuple[int, AudioCodec],
    at_next_start: tuple[int, AudioCodec],
) -> None:
    """Without a stream to keep, a change of layout sets the format of the client."""
    leader, _ = _member(LAYOUT_CLIENT, player_id="client-1")
    player, role = _member(formats, before[0], playback_quality=before[1])
    await player._apply_preferred_format()
    _group(leader, player)
    # the session of the group plays, to its leader only
    _plays(leader)
    assert role.preferred_format is not None
    assert (role.preferred_format.channels, role.preferred_codec) == kept

    cast("Any", player.mass.streams.audio).get_output_channels.return_value = output_channels
    if playback_quality is not None:
        _set_playback_quality(player, playback_quality)
    await player._apply_preferred_format()

    assert (role.preferred_format.channels, role.preferred_codec) == at_next_start
    assert player.streamed_layout == player.layout_channel_count()
    cast("MagicMock", leader.mass.call_later).assert_not_called()


async def test_a_change_that_keeps_the_layout_sets_the_format_of_a_client_that_plays() -> None:
    """Another codec or sample rate in the same layout is set while the client is sent audio."""
    formats = [*LAYOUT_CLIENT, SupportedAudioFormat(AudioCodec.PCM, 6, 48000, 16)]
    player, role = _member(formats, "5.1")
    await player._apply_preferred_format()
    _plays(_group(player))

    _set_playback_quality(player, "lossless_uncompressed")
    player._session_sample_rate = 48000
    await player._apply_preferred_format()

    assert role.preferred_format is not None
    assert (role.preferred_format.channels, role.preferred_codec) == (6, AudioCodec.PCM)
    assert player.streamed_layout == 6
    cast("MagicMock", player.mass.call_later).assert_not_called()


async def test_a_client_whose_layout_stays_does_not_ask_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a change of layout takes the group and its session to set a format."""
    player, role = _member(LAYOUT_CLIENT, "5.1")
    await player._apply_preferred_format()
    monkeypatch.setattr(SendspinPlayer, "session_players", MagicMock(side_effect=AssertionError))

    player._session_sample_rate = 96000
    await player._apply_preferred_format()

    assert role.preferred_format is not None
    assert (role.preferred_format.channels, role.preferred_format.sample_rate) == (6, 96000)


@pytest.mark.parametrize("session_rate", [None, 44100, 48000, 96000])
@pytest.mark.parametrize("formats", [SIX_FIRST, LAYOUT_CLIENT, ALL_CODECS])
@pytest.mark.parametrize("output_channels", ["stereo", "left"])
async def test_a_client_without_a_layout_is_set_as_it_was(
    formats: list[SupportedAudioFormat], output_channels: str, session_rate: int | None
) -> None:
    """A client that asks for no layout gets the format call it got without layouts."""
    player, role = _member(formats, output_channels)
    player._session_sample_rate = session_rate
    role.set_preferred_format = MagicMock()  # type: ignore[method-assign]
    # and takes no look at its group for it
    cast("Any", player).session_players = MagicMock(side_effect=AssertionError)

    await player._apply_preferred_format()

    role.set_preferred_format.assert_called_once_with(*player._session_format(role, session_rate))
