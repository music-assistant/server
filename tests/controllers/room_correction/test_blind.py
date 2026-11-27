"""Tests for the trials and the verdict of a blind listening block."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

import pytest

from music_assistant.controllers.room_correction.blind import BlindBlock, Trial, build_trials

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.mark.parametrize(("preference", "identical"), [(8, 1), (20, 2)])
def test_each_sound_is_label_1_in_half_the_trials_and_no_block_starts_identical(
    preference: int, identical: int
) -> None:
    """The labels are balanced per sound and the hidden identical trial is never the first."""
    for seed in range(200):
        trials = build_trials(preference, identical, random.Random(seed))  # noqa: S311 - test data

        compared = [trial for trial in trials if trial.kind == "preference"]
        assert len(compared) == preference
        assert sum(trial.sounds[0] == 0 for trial in compared) == preference // 2
        assert [trial.sounds[0] == trial.sounds[1] for trial in trials].count(True) == identical
        assert trials[0].kind == "preference"


def _picks_sound_0(trial: Trial, _index: int) -> str:
    """Pick the label that plays sound 0, "same" on an identical trial."""
    if trial.kind == "identical":
        return "same"
    return "1" if trial.sounds[0] == 0 else "2"


def _picks_label_1(_trial: Trial, _index: int) -> str:
    """Pick label 1 whatever it plays."""
    return "1"


def _same_in_8_else_sound_0(trial: Trial, index: int) -> str:
    """Hear no difference in the first 8 trials, then pick sound 0."""
    return "same" if index < 8 else _picks_sound_0(trial, index)


@pytest.mark.parametrize(
    ("preference", "identical", "answered", "pick", "verdict", "preferred"),
    [
        (8, 1, 9, _picks_sound_0, "prefers", 0),
        (8, 1, 9, _picks_label_1, "no_preference", None),
        (20, 2, 22, _same_in_8_else_sound_0, "no_preference", None),
        (8, 1, 5, _picks_sound_0, "incomplete", None),
    ],
)
def test_verdict_counts_picks_per_sound(
    preference: int,
    identical: int,
    answered: int,
    pick: Callable[[Trial, int], str],
    verdict: str,
    preferred: int | None,
) -> None:
    """A sound picked whatever its label wins, label bias, ties or an early stop do not."""
    sounds = [{"variant": "parametric", "options": {}}, {"variant": "detailed", "options": {}}]
    trials = build_trials(preference, identical, random.Random(1))  # noqa: S311 - test data
    block = BlindBlock("b", sounds, trials, 0.0)
    for index in range(answered):
        block.answer(pick(block.trials[index], index))

    block.stop()

    assert block.result is not None
    assert (block.result["verdict"], block.result["preferred"]) == (verdict, preferred)


def test_seven_picks_of_eight_are_no_preference() -> None:
    """Either sound could have won, so 7 to 1 is as likely by chance as 0.07 and decides nothing."""
    sounds = [{"variant": "parametric", "options": {}}, {"variant": "detailed", "options": {}}]
    block = BlindBlock("b", sounds, [Trial("preference", (0, 1))] * 8, 0.0)
    for answer in ("2", *["1"] * 7):
        block.answer(answer)

    block.stop()

    assert block.result is not None
    assert (block.result["picks"], block.result["p"]) == ([7, 1], 0.0703)
    assert (block.result["verdict"], block.result["preferred"]) == ("no_preference", None)


def test_listening_time_is_the_longest_stretch_of_a_label_not_their_sum() -> None:
    """Switching back and forth quickly never adds up to having listened to a label."""
    block = BlindBlock("b", [], [Trial("preference", (0, 1))], 5.0)

    for label, at in (("1", 0.0), ("2", 3.0), ("1", 6.0), ("2", 9.0)):
        block.play(label, at, audible=True)
    hopped = block.listened_at()
    block.play("1", 14.0, audible=True)

    assert hopped is None
    assert block.listened_at() == 19.0


def test_label_paused_before_it_is_heard_counts_from_when_it_is_heard() -> None:
    """A pause while the switch to a label is on its way starts its listening time no earlier."""
    block = BlindBlock("b", [], [Trial("preference", (0, 1))], 5.0)
    block.play("1", -6.0, audible=True)
    block.play("2", 10.0, audible=True)

    block.set_audible(False, 1.0)
    block.set_audible(True, 2.0)

    assert block.listened_at() == 15.0
