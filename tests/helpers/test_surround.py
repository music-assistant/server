"""Channel layout decisions for a player that plays more than stereo."""

from music_assistant.helpers.surround import (
    analysis_channels,
    conform_filter,
    fold_to_stereo_pcm,
)


def test_conform_filter_folds_with_the_scaled_stereo_mix() -> None:
    """The fold to two channels stays ahead of a mono pan. Stereo is left alone."""
    assert conform_filter(6, 2) == "aresample=ochl=stereo:rematrix_maxval=1"
    assert conform_filter(6, 1) == "aresample=ochl=stereo:rematrix_maxval=1"
    assert conform_filter(1, 2) == "pan=stereo|c0=c0|c1=c0"
    assert conform_filter(2, 2) is None
    # four channels sit between stereo and 5.1, and fold the same way
    assert conform_filter(4, 2) == "aresample=ochl=stereo:rematrix_maxval=1"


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
