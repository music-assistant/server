"""Tests for the Sendspin session sample rate following the first track."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from aiosendspin.models import AudioCodec
from aiosendspin.models.core import ClientStatePayload
from aiosendspin.models.player import PlayerStatePayload, SupportedAudioFormat
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.roles.player.v1 import PlayerPersistentState, PlayerV1Role
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_PLAYBACK_QUALITY, PlaybackQuality
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.models.player import PlayerMedia
from music_assistant.providers.sendspin.multi_channel import SendspinMultiChannelPlayer
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from music_assistant.providers.sendspin.player import SendspinPlayer
from music_assistant.providers.sendspin.provider import SendspinProvider
from music_assistant.providers.squeezelite.bridge_role import SlimprotoBridgeRole
from tests.common import offered_formats, pairs_of_every_codec

PLAYER_ID = "client-1"
MEMBER_ID = "client-2"
FLAC_48K = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=48000, bit_depth=16)
FLAC_44K = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=44100, bit_depth=16)
FLAC_96K = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=96000, bit_depth=24)
OPUS_48K = SupportedAudioFormat(codec=AudioCodec.OPUS, channels=2, sample_rate=48000, bit_depth=16)
PCM_96K = SupportedAudioFormat(codec=AudioCodec.PCM, channels=2, sample_rate=96000, bit_depth=24)
# a member that stays in the group when its leader leaves
_OTHER_MEMBER: tuple[list[SupportedAudioFormat], str | None, SupportedAudioFormat | None] = (
    [FLAC_48K, FLAC_44K],
    None,
    None,
)
# per member, leader first: its formats, its playback quality and the format it asks for
_MEMBER_SET_UPS: dict[
    str, list[tuple[list[SupportedAudioFormat], str | None, SupportedAudioFormat | None]]
] = {
    "48k leader, 44.1/48k member": [
        ([FLAC_48K], None, None),
        ([FLAC_48K, FLAC_44K], None, None),
    ],
    "member asks 48k of 96/48k": [
        ([FLAC_48K], None, None),
        ([FLAC_96K, FLAC_48K], None, FLAC_48K),
    ],
    "member asks 44.1k of 48/44.1k": [
        ([FLAC_48K], None, None),
        ([FLAC_48K, FLAC_44K], None, FLAC_44K),
    ],
    "hi-res member": [
        ([FLAC_48K], None, None),
        ([FLAC_48K, FLAC_96K, FLAC_44K], None, None),
    ],
    "compressed member of 96/48k FLAC and Opus": [
        ([FLAC_48K, FLAC_44K], None, None),
        ([FLAC_96K, FLAC_48K, OPUS_48K], "compressed", None),
    ],
    "uncompressed leader of 48k FLAC and 96k PCM": [
        ([FLAC_48K, PCM_96K], "lossless_uncompressed", None),
        ([FLAC_48K, FLAC_44K], None, None),
    ],
    "lossy leader, hi-res member": [
        ([OPUS_48K, FLAC_44K], None, None),
        ([FLAC_96K, FLAC_48K], None, None),
    ],
}


@pytest.mark.parametrize(
    ("blends_items", "mixes_overlay"), [(False, False), (True, False), (False, True)]
)
async def test_session_that_mixes_audio_plays_in_the_bits_of_its_item(
    monkeypatch: pytest.MonkeyPatch, blends_items: bool, mixes_overlay: bool
) -> None:
    """A session that blends its items or mixes an overlay in has no more bits than its item."""
    flac_24 = SupportedAudioFormat(
        codec=AudioCodec.FLAC, channels=2, sample_rate=44100, bit_depth=24
    )
    player, _ = _player([flac_24, FLAC_44K])
    session = _session(player, sample_rate=44100)
    assert session._item_streamdetails is not None
    # nothing else works on the audio of the item
    session._item_streamdetails.volume_normalization_mode = VolumeNormalizationMode.DISABLED
    monkeypatch.setattr(
        player.mass.streams.audio,
        "_resolve_player_dsp_config",
        lambda _player: MagicMock(enabled=False),
    )
    monkeypatch.setattr(
        player.mass.streams.audio, "resolve_player_dsp_config_id", lambda _player: PLAYER_ID
    )
    cast("MagicMock", player.mass).streams.flow_stream_blends_items.return_value = blends_items
    monkeypatch.setattr(
        "music_assistant.providers.sendspin.playback.overlay_mixed_in",
        lambda *_args, **_kwargs: mixes_overlay,
    )
    media = PlayerMedia(uri="track-1", source_id="queue-1", queue_item_id="item-1")

    session._start_mixes = session._get_start_mixes(media)
    await session._follow_session_sample_rate([PLAYER_ID])

    assert player.session_bit_depth == 16


async def test_session_follows_first_track_rate() -> None:
    """A 44.1 kHz first track plays at 44.1 kHz in the client's own top codec."""
    player, role = _player([FLAC_48K, FLAC_44K])
    session = _session(player, sample_rate=44100)

    await session._follow_session_sample_rate([PLAYER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 44100
    assert role.preferred_codec == AudioCodec.FLAC
    assert role.preferred_format == SendspinAudioFormat(44100, 16, 2)
    # a config update during the session keeps the steered format
    await player._apply_preferred_format()
    assert role.preferred_format == SendspinAudioFormat(44100, 16, 2)


async def test_playback_quality_picks_the_codec_the_session_rate_plays_in() -> None:
    """A level picks its codec out of the client's formats, at the session sample rate."""
    pcm_44k = SupportedAudioFormat(
        codec=AudioCodec.PCM, channels=2, sample_rate=44100, bit_depth=24
    )
    player, role = _player(
        [FLAC_48K, FLAC_44K, PCM_96K, pcm_44k], playback_quality="lossless_uncompressed"
    )
    session = _session(player, sample_rate=44100)

    await session._follow_session_sample_rate([PLAYER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 44100
    assert role.preferred_codec == AudioCodec.PCM
    assert role.preferred_format == SendspinAudioFormat(44100, 24, 2)


async def test_rate_missing_in_top_codec_keeps_client_default() -> None:
    """Without the session rate in its top codec, the client keeps its own default format."""
    player, role = _player([OPUS_48K, FLAC_44K])
    session = _session(player, sample_rate=44100)

    await session._follow_session_sample_rate([PLAYER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 48000
    assert role.preferred_codec == AudioCodec.OPUS
    assert role._state().preferred_format_override is None


def test_supported_rates_follow_the_codec_in_use() -> None:
    """Only rates of the codec of the playback quality, by default the top codec, are reported."""
    by_default, _ = _player([OPUS_48K, FLAC_44K])
    lossless, _ = _player([OPUS_48K, FLAC_44K], playback_quality="lossless_compressed")

    assert by_default.get_supported_sample_rates() == [(48000, 16)]
    assert lossless.get_supported_sample_rates() == [(44100, 16)]


async def test_session_without_queue_item_returns_to_client_default() -> None:
    """A session without a first queue item (e.g. an audio source) uses the client's default."""
    player, role = _player([FLAC_48K, FLAC_44K])
    session = _session(player, sample_rate=44100)
    await session._follow_session_sample_rate([PLAYER_ID])

    session._item_streamdetails = None
    await session._follow_session_sample_rate([PLAYER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 48000
    assert role._state().preferred_format_override is None


async def test_level_the_client_does_not_offer_reports_its_top_codec_rates() -> None:
    """A level whose codec the client does not offer reports the rates of the client's codec."""
    player, _ = _player([FLAC_48K, FLAC_44K], playback_quality="compressed")

    assert player.get_supported_sample_rates() == [(44100, 16), (48000, 16)]


@pytest.mark.parametrize(
    ("formats", "playback_quality", "levels", "default", "pairs"),
    [
        (
            [OPUS_48K, FLAC_44K],
            None,
            [
                (PlaybackQuality.COMPRESSED, ContentType.OPUS),
                (PlaybackQuality.LOSSLESS_COMPRESSED, ContentType.FLAC),
            ],
            PlaybackQuality.COMPRESSED,
            [(48000, 16)],
        ),
        (
            [OPUS_48K, FLAC_44K],
            "lossless_compressed",
            [
                (PlaybackQuality.COMPRESSED, ContentType.OPUS),
                (PlaybackQuality.LOSSLESS_COMPRESSED, ContentType.FLAC),
            ],
            PlaybackQuality.COMPRESSED,
            [(44100, 16)],
        ),
        (
            [FLAC_96K, FLAC_48K, PCM_96K, OPUS_48K],
            "lossless_compressed",
            [
                (PlaybackQuality.LOSSLESS_COMPRESSED, ContentType.FLAC),
                (PlaybackQuality.LOSSLESS_UNCOMPRESSED, ContentType.PCM),
                (PlaybackQuality.COMPRESSED, ContentType.OPUS),
            ],
            PlaybackQuality.LOSSLESS_COMPRESSED,
            [(48000, 16), (96000, 24)],
        ),
        (
            [FLAC_48K, FLAC_44K],
            "compressed",
            [(PlaybackQuality.LOSSLESS_COMPRESSED, ContentType.FLAC)],
            PlaybackQuality.LOSSLESS_COMPRESSED,
            [(44100, 16), (48000, 16)],
        ),
    ],
)
def test_formats_of_a_connected_client(
    formats: list[SupportedAudioFormat],
    playback_quality: str | None,
    levels: list[tuple[PlaybackQuality, ContentType]],
    default: PlaybackQuality,
    pairs: list[tuple[int, int]],
) -> None:
    """A client offers the levels of its codecs, each in the pairs of the codec it is streamed in."""
    player, _ = _player(formats, playback_quality=playback_quality)

    assert offered_formats(player) == {
        "levels": levels,
        "default": default,
        "declares_rates": True,
        "pairs": pairs_of_every_codec(pairs),
    }


def test_formats_of_a_disconnected_client() -> None:
    """A client that is not connected offers no levels, in 44.1 kHz/16 bit."""
    player, _ = _player([FLAC_48K])
    cast("MagicMock", player.api).roles_by_family.return_value = []

    assert offered_formats(player) == {
        "levels": [],
        "default": PlaybackQuality.LOSSLESS_COMPRESSED,
        "declares_rates": True,
        "pairs": pairs_of_every_codec([(44100, 16)]),
    }


@pytest.mark.parametrize(
    ("speaker_formats", "pairs"),
    [
        ([[FLAC_48K], [FLAC_44K, FLAC_96K]], [(44100, 16), (48000, 16), (96000, 24)]),
        ([], [(44100, 16)]),
    ],
)
def test_formats_of_a_multi_channel_player(
    speaker_formats: list[list[SupportedAudioFormat]], pairs: list[tuple[int, int]]
) -> None:
    """A multi channel player plays the pairs its speakers play in the codec they are streamed in."""
    player, _ = _player([FLAC_48K, OPUS_48K])
    multi_channel = SendspinMultiChannelPlayer.__new__(SendspinMultiChannelPlayer)
    multi_channel.__dict__.update(player.__dict__)
    speaker_roles = [
        (f"speaker-{index}", _player(formats, player_id=f"speaker-{index}")[1])
        for index, formats in enumerate(speaker_formats)
    ]

    with patch.object(SendspinMultiChannelPlayer, "_speaker_roles", return_value=speaker_roles):
        assert offered_formats(multi_channel) == {
            "levels": [
                (PlaybackQuality.LOSSLESS_COMPRESSED, ContentType.FLAC),
                (PlaybackQuality.COMPRESSED, ContentType.OPUS),
            ],
            "default": PlaybackQuality.LOSSLESS_COMPRESSED,
            "declares_rates": True,
            "pairs": pairs_of_every_codec(pairs),
        }


async def test_late_joining_member_follows_session_rate() -> None:
    """A member joining a running session is steered to the session's first track rate."""
    leader, _ = _player([FLAC_48K, FLAC_44K])
    member, member_role = _player([FLAC_48K, FLAC_44K], player_id=MEMBER_ID)
    session = _session(leader, sample_rate=44100)
    players = {PLAYER_ID: leader, MEMBER_ID: member}
    cast("MagicMock", leader.mass).players.get_player.side_effect = players.get

    await session.add_member(MEMBER_ID)

    assert member_role.preferred_format == SendspinAudioFormat(44100, 16, 2)


@pytest.mark.parametrize(
    ("session_rate", "item_rate", "expected_rate"),
    [
        # a later item with a lower rate plays in the session's higher rate
        (48000, 44100, 48000),
        # a later item with a higher rate switches the session up to it
        (44100, 96000, 96000),
    ],
)
async def test_a_later_item_switches_the_session_only_up(
    session_rate: int, item_rate: int, expected_rate: int
) -> None:
    """A later item of a session played item by item switches its rate only up."""
    player, role = _player([FLAC_96K, FLAC_48K, FLAC_44K])
    session = await _start_session(player, session_rate)

    session._item_streamdetails = _flow_item("later", item_rate).streamdetails
    sample_rate = await session._later_item_sample_rate(session._item_streamdetails)
    await session._follow_session_sample_rate([PLAYER_ID], later_item=True)

    assert sample_rate == expected_rate
    assert role.preferred_format is not None
    assert role.preferred_format.sample_rate == expected_rate


async def test_a_bridge_keeps_the_session_format_for_a_later_item() -> None:
    """A bridge, which restarts its stream to change formats, keeps it for a later item."""
    player, _ = _player([FLAC_48K, FLAC_44K])
    bridge_role = SlimprotoBridgeRole(client=player.api)
    set_preferred_format = bridge_role.set_preferred_format = MagicMock()  # type: ignore[method-assign]
    cast("MagicMock", player.api).roles_by_family.return_value = [bridge_role]

    await player.follow_session_sample_rate(
        _flow_item("later", 48000).streamdetails, later_item=True
    )

    set_preferred_format.assert_not_called()


async def test_group_session_takes_the_source_rate_a_member_plays() -> None:
    """A 96 kHz track in a group led by a 48 kHz player runs at 96 kHz for its 96 kHz member."""
    leader, leader_role = _player([FLAC_48K])
    member, member_role = _player([FLAC_48K, FLAC_96K], player_id=MEMBER_ID)
    _group(leader, member)
    session = _session(leader, sample_rate=96000)

    await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
    pcm_format, sendspin_format = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 96000
    assert sendspin_format.sample_rate == 96000
    assert member_role.preferred_format == SendspinAudioFormat(96000, 24, 2)
    assert leader_role.preferred_format == SendspinAudioFormat(48000, 16, 2)
    assert session._get_member_sample_rate(MEMBER_ID) == 96000
    assert session._get_member_sample_rate(PLAYER_ID) == 48000


async def test_group_session_follows_a_44k_track_a_member_plays() -> None:
    """A 44.1 kHz track in a group led by a 48 kHz player runs at 44.1 kHz for its 44.1 kHz member."""
    leader, _ = _player([FLAC_48K])
    member, member_role = _player([FLAC_48K, FLAC_44K], player_id=MEMBER_ID)
    _group(leader, member)
    session = _session(leader, sample_rate=44100)

    await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 44100
    assert member_role.preferred_format == SendspinAudioFormat(44100, 16, 2)


async def test_group_of_48k_members_stays_at_48k() -> None:
    """A group whose members only play 48 kHz runs at 48 kHz for 44.1 and 96 kHz tracks."""
    for track_rate in (44100, 96000):
        leader, _ = _player([FLAC_48K])
        member, _ = _player([OPUS_48K], player_id=MEMBER_ID)
        _group(leader, member)
        session = _session(leader, sample_rate=track_rate)

        await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
        pcm_format, _ = session._select_session_pcm_formats()

        assert pcm_format.sample_rate == 48000


async def test_group_session_does_not_go_above_the_track_rate() -> None:
    """A member whose level only plays 96 kHz does not lift a 44.1 kHz track above 48 kHz."""
    leader, _ = _player([FLAC_48K])
    member, member_role = _player(
        [FLAC_48K, PCM_96K], player_id=MEMBER_ID, playback_quality="lossless_uncompressed"
    )
    _group(leader, member)
    session = _session(leader, sample_rate=44100)

    await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert member_role.preferred_format == SendspinAudioFormat(96000, 24, 2)
    assert pcm_format.sample_rate == 48000


async def test_lossy_leader_does_not_cap_the_group() -> None:
    """A leader that plays a lossy codec does not hold a 96 kHz member at 48 kHz."""
    leader, leader_role = _player([OPUS_48K])
    member, _ = _player([FLAC_48K, FLAC_96K], player_id=MEMBER_ID)
    _group(leader, member)
    session = _session(leader, sample_rate=96000)

    await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert leader_role.preferred_codec == AudioCodec.OPUS
    assert pcm_format.sample_rate == 96000


async def test_lossy_member_counts_with_at_most_48k(monkeypatch: pytest.MonkeyPatch) -> None:
    """A member with a lossy codec counts with 48 kHz, whatever rate it plays."""
    leader, _ = _player([FLAC_48K])
    member, _ = _player([FLAC_48K], player_id=MEMBER_ID)
    _group(leader, member)
    session = _session(leader, sample_rate=96000)
    formats = {
        PLAYER_ID: AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100),
        MEMBER_ID: AudioFormat(content_type=ContentType.OPUS, sample_rate=96000),
    }
    monkeypatch.setattr(session, "_get_member_preferred_format", formats.get)

    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 48000


async def test_compressed_leader_does_not_cap_the_group() -> None:
    """A leader set to the compressed level plays Opus at 48 kHz, while the group runs at 96 kHz."""
    leader, leader_role = _player([FLAC_48K, FLAC_96K, OPUS_48K], playback_quality="compressed")
    member, _ = _player([FLAC_48K, FLAC_96K], player_id=MEMBER_ID)
    _group(leader, member)
    session = _session(leader, sample_rate=96000)

    await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert leader_role.preferred_codec == AudioCodec.OPUS
    assert leader_role.preferred_format == SendspinAudioFormat(48000, 16, 2)
    assert pcm_format.sample_rate == 96000


async def test_group_session_without_first_item_keeps_leader_rate() -> None:
    """Without a first item to follow, the group runs at the leader's rate."""
    leader, _ = _player([FLAC_96K, FLAC_48K])
    member, _ = _player([FLAC_48K], player_id=MEMBER_ID)
    _group(leader, member)
    session = _session(leader, sample_rate=44100)
    session._item_streamdetails = None

    await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 96000


async def test_group_client_without_player_role_does_not_count() -> None:
    """A group client that plays no audio leaves the session rate to the members that do."""
    leader, _ = _player([FLAC_48K])
    controller, _ = _player([], player_id=MEMBER_ID)
    cast("MagicMock", controller.api).roles_by_family.return_value = []
    _group(leader, controller)
    session = _session(leader, sample_rate=96000)
    session._pcm_format = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=96000)

    await session._follow_session_sample_rate([PLAYER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 48000


async def test_a_client_that_renders_nothing_does_not_count() -> None:
    """The silent client of a virtual or multi-channel player leaves the rate to its members."""
    leader, _ = _player([FLAC_96K], player_id=PLAYER_ID)
    member, _ = _player([FLAC_48K], player_id=MEMBER_ID)
    _group(leader, member)
    cast("MagicMock", leader.provider).is_silent_client.side_effect = lambda client_id: (
        client_id == PLAYER_ID
    )
    session = _session(leader, sample_rate=96000)

    pcm_format, _ = session._select_session_pcm_formats()

    assert pcm_format.sample_rate == 48000
    assert await session.get_session_sample_rate(session._item_streamdetails) == 48000  # type: ignore[arg-type]


async def test_consecutive_44k_tracks_flow_without_restart() -> None:
    """A group of a 48 kHz leader and a 44.1 kHz member flows from one 44.1 kHz track to the next."""
    leader, _ = _player([FLAC_48K])
    member, _ = _player([FLAC_48K, FLAC_44K], player_id=MEMBER_ID)
    _group(leader, member)

    assert await _flow_items_played(leader, [44100, 44100, 44100]) == ["0", "1", "2"]


async def test_higher_track_rate_a_member_plays_keeps_the_flow() -> None:
    """A 96 kHz track plays on in the flow's first rate, also when a member plays 96 kHz."""
    leader, _ = _player([FLAC_48K])
    member, _ = _player([FLAC_48K, FLAC_44K], player_id=MEMBER_ID)
    hires_member, _ = _player([FLAC_48K, FLAC_96K], player_id="client-3")
    _group(leader, member, hires_member)

    assert await _flow_items_played(leader, [44100, 44100, 96000]) == ["0", "1", "2"]
    assert await _flow_items_played(leader, [48000, 48000, 96000]) == ["0", "1", "2"]


async def test_higher_track_rate_no_member_plays_keeps_the_flow() -> None:
    """A 96 kHz track keeps a 48 kHz flow going when the members play 48 and 44.1 kHz."""
    leader, _ = _player([FLAC_48K])
    member, _ = _player([FLAC_48K, FLAC_44K], player_id=MEMBER_ID)
    _group(leader, member)

    assert await _flow_items_played(leader, [48000, 96000, 44100]) == ["0", "1", "2"]


async def test_96k_track_plays_on_in_a_44k_flow_as_for_a_lone_player() -> None:
    """A 96 kHz track plays on in a 44.1 kHz flow, as for a lone 44.1/48 kHz player."""
    leader, _ = _player([FLAC_48K])
    member, _ = _player([FLAC_48K, FLAC_44K], player_id=MEMBER_ID)
    _group(leader, member)
    lone_player, _ = _player([FLAC_48K, FLAC_44K], player_id="client-3")

    assert await _flow_items_played(leader, [44100, 96000]) == ["0", "1"]
    assert await _flow_items_played(lone_player, [44100, 96000]) == ["0", "1"]
    # a session that starts with that track runs at 48 kHz
    assert (await _start_session(leader, 96000))._pcm_format.sample_rate == 48000
    assert (await _start_session(lone_player, 96000))._pcm_format.sample_rate == 48000


async def test_predicted_rate_is_the_rate_a_session_start_picks() -> None:
    """For every member set-up, the predicted rate is what a session start picks."""
    for name, members in _MEMBER_SET_UPS.items():
        leader = _group_of(members)[0]
        for previous_rate in (44100, 96000):
            for item_rate in (32000, 44100, 48000, 88200, 96000, 192000):
                running = await _start_session(leader, previous_rate)
                item = _flow_item("next", item_rate)

                predicted = await running.get_session_sample_rate(item.streamdetails)
                started = (await _start_session(leader, item_rate))._pcm_format.sample_rate

                assert predicted == started, (name, previous_rate, item_rate)


async def test_session_follows_the_rate_the_audio_arrives_in() -> None:
    """A 96 kHz track that arrives decoded at 48 kHz runs at 48 kHz, and is predicted so."""
    leader, _ = _player([FLAC_48K])
    member, member_role = _player([FLAC_48K, FLAC_96K], player_id=MEMBER_ID)
    _group(leader, member)
    session = await _start_session(leader, 44100)
    item = _flow_item("next", 96000)
    item.streamdetails.decoded_audio_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16
    )

    predicted = await session.get_session_sample_rate(item.streamdetails)
    session._item_streamdetails = item.streamdetails
    await session._follow_session_sample_rate([PLAYER_ID, MEMBER_ID])
    pcm_format, _ = session._select_session_pcm_formats()

    assert member_role.preferred_format == SendspinAudioFormat(96000, 24, 2)
    assert pcm_format.sample_rate == 48000
    assert predicted == 48000


def test_player_role_keeps_the_requested_format() -> None:
    """The player role of the library still keeps the format a client asks for where it is read."""
    _, role = _player([FLAC_96K, FLAC_48K])
    role.on_initial_client_state(ClientStatePayload(player=PlayerStatePayload(format=FLAC_48K)))

    assert role._client_format == FLAC_48K


async def test_unreadable_requested_format_falls_back_to_first_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the format a client asks for, its first choice counts, with one warning."""
    monkeypatch.setattr(SendspinPlayer, "_requested_format_unreadable", False)
    player, role = _player([FLAC_96K, FLAC_48K])
    del role._client_format

    assert player._default_format(role) == FLAC_96K
    assert player._default_format(role) == FLAC_96K
    cast("MagicMock", player.logger).warning.assert_called_once()


async def test_member_asking_48k_keeps_the_flow_at_96k_tracks() -> None:
    """A member that asks for 48 kHz of its 96/48 kHz formats does not restart 96 kHz tracks."""
    leader, _ = _player([FLAC_48K])
    member, member_role = _player([FLAC_96K, FLAC_48K], player_id=MEMBER_ID)
    member_role.on_initial_client_state(
        ClientStatePayload(player=PlayerStatePayload(format=FLAC_48K))
    )
    _group(leader, member)

    assert await _flow_items_played(leader, [48000, 96000, 96000]) == ["0", "1", "2"]
    assert await _flow_items_played(leader, [96000, 96000]) == ["0", "1"]


def _player(
    formats: list[SupportedAudioFormat],
    *,
    player_id: str = PLAYER_ID,
    playback_quality: str | None = None,
) -> tuple[SendspinPlayer, PlayerV1Role]:
    """Build an un-initialized SendspinPlayer around a real player role."""
    client = MagicMock(client_id=player_id)
    client.info.player_support.supported_formats = formats
    client.group.has_active_stream = False
    client.get_or_create_role_state.return_value = PlayerPersistentState()
    role = PlayerV1Role(client)
    role._ensure_preferred_format()
    client.roles_by_family.return_value = [role]
    client.group.clients = [client]

    audio = StreamsAudio(MagicMock())
    audio.mass.config.get_player_dsp_config = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(enabled=False)
    )
    cast("MagicMock", audio.mass).room_correction.playing_profile.return_value = None
    config_values = {CONF_PLAYBACK_QUALITY: playback_quality}
    player = SendspinPlayer.__new__(SendspinPlayer)
    player._protocol_id = player_id
    player._player = None
    # __new__ skips PlayerProtocol.__init__, which is what gives a real player an empty group
    player._attr_group_members = []
    player.api = client
    player.logger = MagicMock()
    player._config = MagicMock()
    player._config.get_value.side_effect = lambda key, default=None: config_values.get(key, default)
    player._provider = MagicMock()
    player._provider.server_api.get_client.return_value = client
    player._provider.is_silent_client.return_value = False
    player._provider.multi_channel_player_of.return_value = None
    player._provider.get_client_session_format = partial(
        SendspinProvider.get_client_session_format, player._provider
    )
    player._provider.get_protocol = lambda pid: player.mass.players.get_player(pid)
    player.mass = MagicMock()
    player.mass.streams.audio = audio
    player.mass.players.get_player.return_value = player
    player.mass.config.get_protocol_value.side_effect = lambda _protocol_id, key, default=None: (
        config_values.get(key, default)
    )
    return player, role


def _group_of(
    members: list[tuple[list[SupportedAudioFormat], str | None, SupportedAudioFormat | None]],
) -> list[SendspinPlayer]:
    """
    Return the players of a new group set up as described, leader first.

    :param members: Per player its formats, its playback quality and the format it asks for.
    """
    players = []
    for index, (formats, playback_quality, requested) in enumerate(members):
        player, role = _player(
            formats, player_id=f"client-{index}", playback_quality=playback_quality
        )
        if requested is not None:
            role.on_initial_client_state(
                ClientStatePayload(player=PlayerStatePayload(format=requested))
            )
        players.append(player)
    _group(*players)
    return players


def _group(*players: SendspinPlayer) -> None:
    """Put the given players in one Sendspin group, led by the first."""
    clients = {player.protocol_id: player.api for player in players}
    players_by_id = {player.protocol_id: player for player in players}
    for player in players:
        cast("MagicMock", player.api).group.clients = list(clients.values())
        cast("MagicMock", player.provider).server_api.get_client.side_effect = clients.get
        cast("MagicMock", player.mass).players.get_player.side_effect = players_by_id.get


async def _flow_items_played(leader: SendspinPlayer, item_rates: list[int]) -> list[str]:
    """
    Return the items the flow stream of a Sendspin session plays before it ends.

    :param leader: The player that leads the group the flow stream plays on.
    :param item_rates: The sample rates of the queue items, from the first on.
    """
    items = [_flow_item(str(index), rate) for index, rate in enumerate(item_rates)]
    session = await _start_session(leader, item_rates[0])

    async def _load_next(_queue_id: str, current_id: str) -> Any:
        if (index := int(current_id) + 1) < len(items):
            return items[index]
        raise QueueEmpty

    async def _one_chunk(*_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        yield b"\x00" * 8

    audio = StreamsAudio(MagicMock())
    queue_data = SimpleNamespace(session_id="session-1", flow_mode_stream_log=[])
    mass = cast("MagicMock", audio.mass)
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.load_next_queue_item = _load_next
    mass.player_queues.get_active_queue.return_value = None
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 0
    audio.get_queue_item_stream = _one_chunk  # type: ignore[method-assign]
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    async for _chunk in audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", items[0]), session._pcm_format, session_id="session-1"
    ):
        pass
    return [entry.queue_item_id for entry in queue_data.flow_mode_stream_log]


async def _start_session(leader: SendspinPlayer, sample_rate: int) -> SendspinPlaybackSession:
    """
    Start the Sendspin session of a leader for a first item of a sample rate, as playback does.

    :param leader: The player that leads the group.
    :param sample_rate: The sample rate of the first item.
    """
    session = SendspinPlaybackSession(leader)
    session._item_streamdetails = _flow_item("first", sample_rate).streamdetails
    await session._follow_session_sample_rate(
        [client.client_id for client in leader.api.group.clients]
    )
    session._pcm_format, session._sendspin_pcm_format = session._select_session_pcm_formats()
    leader.playback_session = session
    return session


def _flow_item(item_id: str, sample_rate: int) -> SimpleNamespace:
    """Return a queue item of a track with the given sample rate."""
    return SimpleNamespace(
        queue_item_id=item_id,
        name=item_id,
        media_type=MediaType.TRACK,
        duration=300,
        extra_attributes={},
        streamdetails=StreamDetails(
            provider="test",
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.FLAC, sample_rate=sample_rate, bit_depth=16
            ),
            media_type=MediaType.TRACK,
            duration=300,
        ),
    )


def _session(player: SendspinPlayer, *, sample_rate: int) -> SendspinPlaybackSession:
    """Return a playback session whose first queue item has the given sample rate."""
    streamdetails = StreamDetails(
        provider="test",
        item_id="1",
        audio_format=AudioFormat(
            content_type=ContentType.FLAC, sample_rate=sample_rate, bit_depth=16
        ),
        media_type=MediaType.TRACK,
    )
    cast("MagicMock", player.mass).player_queues.get_item.return_value = MagicMock(
        streamdetails=streamdetails
    )
    session = SendspinPlaybackSession(player)
    media = PlayerMedia(uri="track-1", source_id="queue-1", queue_item_id="item-1")
    session._item_streamdetails = session._get_item_streamdetails(media)
    return session
