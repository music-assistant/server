"""Channel layout decisions for a player that plays more than stereo."""

from unittest.mock import MagicMock

from aiosendspin.models import AudioCodec
from aiosendspin.models.player import SupportedAudioFormat
from music_assistant_models.enums import ContentType

from music_assistant.helpers.surround import (
    analysis_channels,
    buffer_channels,
    channel_order_filter,
    channel_tone_entries,
    conform_filter,
    fold_to_stereo_pcm,
    group_channel_count,
    mapped_wire_index,
    output_channel_count,
    protocol_channel_count,
    stereo_upmix_filters,
    stream_channels,
    tone_pcm,
)
from music_assistant.models.player_protocol import PlayableFormat
from music_assistant.providers.sendspin.playback import _session_pcm_formats
from music_assistant.providers.sendspin.player import SendspinPlayer


def _format(rate: int, channels: int, bit_depth: int = 24) -> SupportedAudioFormat:
    return SupportedAudioFormat(
        codec=AudioCodec.FLAC, channels=channels, sample_rate=rate, bit_depth=bit_depth
    )


def _asked(formats: list[SupportedAudioFormat], wanted: int, session_rate: int) -> tuple[int, int]:
    """Return the channel count and sample rate `_session_format` asks the client to play."""
    player = MagicMock()
    player._codec_formats.return_value = formats
    player._stream_formats.return_value = formats
    player.surround_session_channels.return_value = wanted
    player.surround_group_channels.return_value = wanted
    player._uses_surround_session_format.return_value = True
    player._default_format.return_value = formats[0]
    audio_format, _codec = SendspinPlayer._session_format(player, MagicMock(), session_rate)
    assert audio_format is not None
    return audio_format.channels, audio_format.sample_rate


def test_output_channel_count_takes_the_widest_layout_the_player_offers() -> None:
    """
    A stored layout plays the widest offered layout that does not exceed it.

    Seven-one on a player that offers eight stays eight. Six, between stereo and
    eight, is what that player plays when eight was not offered. Five-one on a
    player that offers four plays four. A layout the player did not offer at all
    stays stereo.
    """
    assert output_channel_count("off", [2, 6]) == 2
    assert output_channel_count("5.1", [2]) == 2
    assert output_channel_count("7.1", [2, 6, 8]) == 8
    assert output_channel_count("7.1", [2, 6]) == 6
    assert output_channel_count("7.1", [2, 4, 6]) == 6
    assert output_channel_count("5.1", [2, 6]) == 6
    assert output_channel_count("5.1", [2, 4]) == 4
    assert output_channel_count("4.0", [2, 4]) == 4
    assert output_channel_count("4.0", [2, 6]) == 2


def test_protocol_channel_count_follows_the_codec_the_player_streams() -> None:
    """
    A lossless codec that lists six channels plays 5.1.

    Opus sits between that lossless stream and a stereo player. The same player
    lists six-channel FLAC, and a compressed session still opens at two channels.
    """
    player = MagicMock()
    player.group_members = ["client-1"]
    player.protocol_id = "client-1"
    player.playable_formats = [
        PlayableFormat(ContentType.FLAC, (48000,), (16,), channels=(2, 6)),
        PlayableFormat(ContentType.OPUS, (48000,), (16,), channels=(2,)),
    ]
    mass = MagicMock()
    mass.config.get_protocol_value.return_value = "5.1"
    player.output_codec = ContentType.FLAC
    assert protocol_channel_count(mass, player) == 6
    player.group_members = ["client-1", "client-2"]
    assert protocol_channel_count(mass, player) == 6
    player.output_codec = ContentType.OPUS
    assert protocol_channel_count(mass, player) == 2


def test_a_group_stream_takes_the_widest_member() -> None:
    """
    A stereo member does not narrow a group that also has a 5.1 player.

    Four sits between stereo and 5.1. The shared count is six, which is the
    width the stereo member is downmixed from on the next read.
    """
    surround = MagicMock()
    surround.protocol_id = "surround"
    surround.player = None
    surround.group_members = ["surround", "stereo"]
    surround.output_codec = ContentType.FLAC
    surround.playable_formats = [
        PlayableFormat(ContentType.FLAC, (48000,), (16,), channels=(2, 4, 6))
    ]
    stereo = MagicMock()
    stereo.protocol_id = "stereo"
    stereo.player = None
    stereo.group_members = []
    stereo.output_codec = ContentType.FLAC
    stereo.playable_formats = [PlayableFormat(ContentType.FLAC, (48000,), (16,), channels=(2,))]
    mass = MagicMock()
    mass.config.get_protocol_value.side_effect = lambda protocol_id, _key, default=None: (
        "5.1" if protocol_id == "surround" else default
    )
    mass.players.get_output_protocol.side_effect = lambda member_id: {
        "surround": surround,
        "stereo": stereo,
    }.get(member_id)
    assert group_channel_count(mass, surround) == 6
    surround.playable_formats = [PlayableFormat(ContentType.FLAC, (48000,), (16,), channels=(2, 4))]
    mass.config.get_protocol_value.side_effect = lambda protocol_id, _key, default=None: (
        "4.0" if protocol_id == "surround" else default
    )
    assert group_channel_count(mass, surround) == 4


def test_stream_width_is_the_player_layout_for_a_narrower_source() -> None:
    """
    A surround player is opened at its layout, including for a source between the widths.

    One channel is below stereo. Four is between stereo and 5.1. Both are opened
    at six on a 5.1 player, which is the width the next read of that stream uses.
    A stereo player keeps a mono source at one channel.
    """
    assert stream_channels(1, 2) == 1
    assert stream_channels(6, 2) == 2
    assert stream_channels(1, 6) == 6
    assert stream_channels(4, 6) == 6
    assert stream_channels(6, 6) == 6
    assert stream_channels(8, 6) == 6
    assert stream_channels(4, 4) == 4
    assert stream_channels(6, 8) == 8


def test_buffer_width_for_a_layout_and_the_count_between_stereo_and_it() -> None:
    """
    A source wider than stereo is stored at the player's layout.

    Four channels sits between stereo and 5.1. The buffer is six wide, which is
    what the stream reads next, so the width does not change for that track.
    """
    assert buffer_channels(2, 6) == 2
    assert buffer_channels(1, 6) == 1
    assert buffer_channels(6, 2) == 2
    assert buffer_channels(4, 6) == 6
    assert buffer_channels(5, 6) == 6
    assert buffer_channels(6, 6) == 6
    assert buffer_channels(6, 8) == 8
    assert buffer_channels(8, 6) == 6
    assert buffer_channels(7, 8) == 8
    assert buffer_channels(4, 4) == 4


def test_conform_filter_folds_with_the_scaled_stereo_mix_and_widens_into_the_layout() -> None:
    """The fold to two channels stays ahead of a mono pan, and a widen names the layout."""
    assert conform_filter(6, 2) == "aresample=ochl=stereo:rematrix_maxval=1"
    assert conform_filter(6, 1) == "aresample=ochl=stereo:rematrix_maxval=1"
    assert conform_filter(1, 2) == "pan=stereo|c0=c0|c1=c0"
    assert conform_filter(2, 2) is None
    assert conform_filter(6, 6) is None
    # four channels into a 5.1 stream: the read from a buffer that stored the
    # source at the player's width, or a quad file widened on the way out
    assert conform_filter(4, 6) == "aresample=ochl=5.1:rematrix_maxval=1"
    assert conform_filter(2, 6) == "aresample=ochl=5.1:rematrix_maxval=1"
    assert conform_filter(1, 6) == "pan=stereo|c0=c0|c1=c0,aresample=ochl=5.1:rematrix_maxval=1"
    assert conform_filter(8, 6) == "aresample=ochl=5.1:rematrix_maxval=1"
    assert conform_filter(6, 8) == "aresample=ochl=7.1:rematrix_maxval=1"
    assert conform_filter(2, 4) == "aresample=ochl=quad:rematrix_maxval=1"


def test_stereo_upmix_copies_each_side_and_leaves_a_wider_source_alone() -> None:
    """
    Left speakers copy front left and right speakers copy front right.

    Centre off is the default. Centre on is the next start of that setting.
    A four-channel source sits past stereo, so it gets no upmix filters.
    """
    assert stereo_upmix_filters(6, 6) == []
    assert stereo_upmix_filters(4, 6) == []
    assert stereo_upmix_filters(2, 2) == []
    assert stereo_upmix_filters(2, 4) == ["pan=quad|FL=FL|FR=FR|BL=FL|BR=FR"]
    assert stereo_upmix_filters(2, 6) == [
        "pan=5.1|FL=FL|FR=FR|FC=0*FL|LFE=0.5*FL+0.5*FR|BL=FL|BR=FR",
        "lowpass=f=80:c=LFE",
    ]
    assert stereo_upmix_filters(2, 6, lfe=False) == [
        "pan=5.1|FL=FL|FR=FR|FC=0*FL|LFE=0*FL|BL=FL|BR=FR",
    ]
    assert stereo_upmix_filters(2, 6, centre=True, lfe_hz=120) == [
        "pan=5.1|FL=FL|FR=FR|FC=0.5*FL+0.5*FR|LFE=0.5*FL+0.5*FR|BL=FL|BR=FR",
        "lowpass=f=120:c=LFE",
    ]
    assert stereo_upmix_filters(2, 8, centre=True) == [
        "pan=7.1|FL=FL|FR=FR|FC=0.5*FL+0.5*FR|LFE=0.5*FL+0.5*FR|BL=FL|BR=FR|SL=FL|SR=FR",
        "lowpass=f=80:c=LFE",
    ]
    # a cutoff outside the setting's range is the value the low-pass is given next
    assert stereo_upmix_filters(2, 6, lfe_hz=10)[-1] == "lowpass=f=40:c=LFE"
    assert stereo_upmix_filters(2, 6, lfe_hz=500)[-1] == "lowpass=f=200:c=LFE"
    assert stereo_upmix_filters(1, 6)[0] == "pan=stereo|c0=c0|c1=c0"


def test_channel_order_is_identity_until_alsa_is_selected() -> None:
    """FLAC order needs no pan. ALSA 5.1 moves centre and LFE after the rear pair."""
    assert channel_order_filter(6, "flac") is None
    assert channel_order_filter(4, "alsa") is None
    assert channel_order_filter(6, "alsa") == "pan=6c|c0=c0|c1=c1|c2=c4|c3=c5|c4=c2|c5=c3"
    assert (
        channel_order_filter(8, "alsa") == "pan=8c|c0=c0|c1=c1|c2=c4|c3=c5|c4=c2|c5=c3|c6=c6|c7=c7"
    )


def test_session_pcm_keeps_its_width_for_the_next_item() -> None:
    """
    A later item is opened at the channel count the session already plays.

    Four is the width between stereo and 5.1. The next sample rate is given that
    same count, which is what the client is sent for the rest of the session.
    """
    pcm, wire = _session_pcm_formats(48000, 6)
    assert pcm.channels == 6
    assert wire.channels == 6
    later, later_wire = _session_pcm_formats(96000, pcm.channels)
    assert later.sample_rate == 96000
    assert later.channels == 6
    assert later_wire.channels == 6
    quad, quad_wire = _session_pcm_formats(44100, 4)
    again, _ = _session_pcm_formats(48000, quad.channels)
    assert quad_wire.channels == 4
    assert again.channels == 4
    stereo, _ = _session_pcm_formats(48000)
    assert stereo.channels == 2


def test_the_client_format_stays_wide_when_the_session_rate_is_stereo() -> None:
    """
    The format the client plays stays wide when its session rate only lists stereo.

    Six channels at that rate is the match, and it wins over a deeper stereo format.
    Four channels, the width between stereo and 5.1, is what the client is sent when
    that is the nearest wide format. Two wide rates pick the nearer one. Surround off
    still takes the stereo format at the session rate, not the wider one beside it.
    """
    stereo_48 = _format(48000, 2, 16)
    stereo_96 = _format(96000, 2, 24)
    assert _asked([stereo_48, stereo_96, _format(48000, 6)], 6, 96000) == (6, 48000)
    assert _asked([stereo_48, stereo_96, _format(96000, 6, 16)], 6, 96000) == (6, 96000)
    assert _asked([stereo_48, stereo_96, _format(44100, 4)], 4, 96000) == (4, 44100)
    assert _asked([stereo_48, _format(44100, 6, 16), _format(192000, 6, 24)], 6, 48000) == (
        6,
        44100,
    )
    assert _asked([stereo_48, _format(96000, 2, 16), _format(96000, 6, 24)], 2, 96000) == (
        2,
        96000,
    )
    # Six channels sit between stereo and a surround request. Surround off still
    # asks for stereo when the client lists six channels first.
    wide_first = [_format(48000, 6), stereo_48, _format(96000, 6, 24), stereo_96]
    assert _asked(wide_first, 2, 96000) == (2, 96000)
    # The rate of that first listed format is the next start. Leaving the format
    # unset would let the client play six channels while the session is stereo.
    assert _asked(wide_first, 2, 48000) == (2, 48000)
    # Four channels sit between stereo and 5.1. Surround off asks for stereo there too.
    assert _asked(
        [_format(48000, 4), stereo_48, _format(96000, 4), stereo_96],
        2,
        48000,
    ) == (2, 48000)
    player = MagicMock()
    player._stream_formats.return_value = wide_first
    player.surround_session_channels.return_value = 2
    player.surround_group_channels.return_value = 2
    player._uses_surround_session_format.return_value = True
    player._default_format.return_value = wide_first[0]
    player._session_format = SendspinPlayer._session_format.__get__(player, SendspinPlayer)
    played, _codec = SendspinPlayer._played_session_format(player, MagicMock(), 48000)
    assert played is not None
    assert (played.channels, played.sample_rate) == (2, 48000)


def test_a_stereo_member_of_a_wide_group_is_asked_for_stereo() -> None:
    """
    A stereo client grouped with a 5.1 player is asked for two channels.

    The client also offers six. Leaving the format unset would let it play that
    default, and the downmix of the session would not be what it receives.
    """
    player = MagicMock()
    formats = [_format(48000, 6), _format(48000, 1, 24), _format(48000, 2, 16)]
    player._codec_formats.return_value = formats
    player._stream_formats.return_value = formats
    player.surround_session_channels.return_value = 2
    player.surround_group_channels.return_value = 6
    player._uses_surround_session_format.return_value = True
    player._default_format.return_value = formats[0]
    audio_format, _codec = SendspinPlayer._session_format(player, MagicMock(), 48000)
    assert audio_format is not None
    assert audio_format.channels == 2


def _channel(pcm: bytes, channels: int, index: int, sample_bytes: int) -> list[int]:
    """Return the samples of one interleaved channel."""
    frames = len(pcm) // (channels * sample_bytes)
    out: list[int] = []
    for frame in range(frames):
        start = frame * channels * sample_bytes + index * sample_bytes
        out.append(int.from_bytes(pcm[start : start + sample_bytes], "little", signed=True))
    return out


def test_a_tone_sounds_on_one_output() -> None:
    """A tone writes one wire and leaves the others at zero."""
    pcm = tone_pcm(6, 2, 48000, 2, seconds=0.05)
    centre = _channel(pcm, 6, 2, 2)
    assert any(sample != 0 for sample in centre)
    for index in (0, 1, 3, 4, 5):
        assert _channel(pcm, 6, index, 2) == [0] * len(centre)


def test_a_tone_burst_leaves_a_gap_and_the_subwoofer_is_low() -> None:
    """
    The noise burst has a silent gap, and the subwoofer burst repeats at 60 Hz.

    44.1 kHz is the rate between the 48 kHz tone and the next rate a client offers.
    Four-byte samples are the width above the 16-bit tone.
    """
    rate = 44100
    on = int(rate * 0.14)
    pcm = tone_pcm(1, 0, rate, 2, seconds=0.14 + 0.10 + 0.02)
    noise = _channel(pcm, 1, 0, 2)
    assert any(sample != 0 for sample in noise[:on])
    assert noise[on : on + 100] == [0] * 100
    bass = _channel(tone_pcm(1, 0, rate, 4, bass=True, seconds=0.14), 1, 0, 4)
    period = round(rate / 60)
    start = period
    first = bass[start : start + period]
    second = bass[start + period : start + 2 * period]
    same = sum(left * right for left, right in zip(first, second, strict=True))
    assert same > 0.9 * sum(sample * sample for sample in first)


def test_the_tone_follows_the_channel_order() -> None:
    """
    ALSA order puts the centre on the wire the output pan uses.

    Four channels have no ALSA permutation, so the back left stays where the
    file puts it. That is the width between stereo and 5.1.
    """
    assert mapped_wire_index(6, 2, "alsa") == 4
    assert mapped_wire_index(6, 2, "flac") == 2
    assert mapped_wire_index(4, 2, "alsa") == 2
    assert mapped_wire_index(8, 6, "alsa") == 6
    alsa = tone_pcm(6, mapped_wire_index(6, 2, "alsa"), 48000, 2, seconds=0.02)
    assert any(sample != 0 for sample in _channel(alsa, 6, 4, 2))
    assert _channel(alsa, 6, 2, 2) == [0] * (len(alsa) // 12)


def test_the_tone_buttons_follow_the_saved_layout() -> None:
    """Four channels offer the quad speakers. Six adds the centre. Eight adds the sides."""
    assert channel_tone_entries(2) == []
    quad = [entry.action for entry in channel_tone_entries(4)]
    assert quad == [
        "play_channel_tone_FL",
        "play_channel_tone_FR",
        "play_channel_tone_BL",
        "play_channel_tone_BR",
    ]
    six = [entry.action for entry in channel_tone_entries(6)]
    assert "play_channel_tone_FC" in six
    assert "play_channel_tone_SL" not in six
    assert channel_tone_entries(6)[0].depends_on_value_not == "off"
    assert "play_channel_tone_SL" in [entry.action for entry in channel_tone_entries(8)]


def test_analysis_folds_a_surround_buffer_to_stereo() -> None:
    """
    Analysis of a surround buffer is stereo, with the clip-safe centre gain.

    Four channels sit between stereo and 5.1. A centre impulse of 5.1 lands on
    both stereo channels at the measured gain. Stereo audio is returned as it is.
    """
    assert analysis_channels(2) == 2
    assert analysis_channels(4) == 2
    assert analysis_channels(6) == 2
    stereo = (1000).to_bytes(2, "little", signed=True) * 2
    assert fold_to_stereo_pcm(stereo, 2, 2) == stereo
    centre = (0).to_bytes(2, "little", signed=True) * 2 + (32767).to_bytes(2, "little", signed=True)
    centre += (0).to_bytes(2, "little", signed=True) * 3
    folded = fold_to_stereo_pcm(centre, 6, 2)
    left = int.from_bytes(folded[0:2], "little", signed=True)
    right = int.from_bytes(folded[2:4], "little", signed=True)
    assert abs(left - right) <= 1
    assert abs(left - int(32767 * 0.29289323)) <= 2
    quad = fold_to_stereo_pcm(
        (20000).to_bytes(2, "little", signed=True) + (0).to_bytes(2, "little", signed=True) * 3,
        4,
        2,
    )
    assert int.from_bytes(quad[0:2], "little", signed=True) != 0
    assert int.from_bytes(quad[2:4], "little", signed=True) == 0
