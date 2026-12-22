"""Channel layout decisions for a player that plays more than stereo."""

from unittest.mock import MagicMock

from music_assistant_models.enums import ContentType

from music_assistant.helpers.surround import (
    analysis_channels,
    buffer_channels,
    conform_filter,
    fold_to_stereo_pcm,
    output_channel_count,
    protocol_channel_count,
    stream_channels,
)
from music_assistant.models.player_protocol import PlayableFormat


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
    player.output_codec = ContentType.OPUS
    assert protocol_channel_count(mass, player) == 2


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
