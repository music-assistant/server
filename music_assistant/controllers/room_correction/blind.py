"""A blind listening block: a fixed pair of sounds judged over labelled trials."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    import random

# preference trials, then hidden trials in which both labels play the same sound
BLIND_TRIALS: Final = (8, 1)
BLIND_MIN_LISTEN_SECONDS: Final = 5.0
# how long a label switch waits to be told when it is heard before the next one may start
BLIND_HEARD_WAIT_SECONDS: Final = 5.0
# the errors of the blind commands, translated under "errors" in strings.json
BLIND_ERRORS: Final = {
    "listen_longer": "Listen to both sounds a little longer first.",
    "between_tracks": (
        "The player plays the end of a track and takes no other sound for it. "
        "Try again once the next track plays."
    ),
    "restarting_player": (
        "This player pauses the music to change its sound, so it cannot compare sounds blind."
    ),
}
LABELS = ("1", "2")
ANSWERS = ("1", "2", "same")
# two-sided binomial p a preference must reach, and the share of "same" answers above which a
# block shows no preference, whatever the picks
VERDICT_MAX_P = 0.05
VERDICT_MAX_SAME_SHARE = 0.4


@dataclass(frozen=True)
class Trial:
    """One trial: "preference", or "identical" when both labels play the same sound."""

    kind: str
    # the index of the sound each label plays, label 1 first
    sounds: tuple[int, int]


def build_trials(preference: int, identical: int, rng: random.Random) -> list[Trial]:
    """
    Return the trials of a block in random order.

    Each sound plays as label 1 in half the preference trials. An identical trial is never the
    first.

    :param preference: The number of trials that compare the two sounds, even.
    :param identical: The number of trials in which both labels play the same sound.
    :param rng: The random source.
    """
    orders = [(0, 1), (1, 0)] * (preference // 2)
    rng.shuffle(orders)
    trials = [Trial("preference", order) for order in orders]
    for _ in range(identical):
        sound = rng.randrange(2)
        trials.insert(rng.randint(1, len(trials)), Trial("identical", (sound, sound)))
    return trials


@dataclass
class BlindBlock:
    """The trials of a block, what was played in the running one and the answers so far."""

    block_id: str
    # per sound: variant and options
    sounds: list[dict[str, Any]]
    trials: list[Trial]
    min_listen_s: float
    index: int = 0
    playing_label: str | None = None
    answers: list[str] = field(default_factory=list)
    # set once the block is stopped
    result: dict[str, Any] | None = None
    # the loop time the playing label is heard from
    _heard_at: float = 0.0
    # the loop time the playing label counts from, None while the player does not play
    _playing_since: float | None = None
    # the longest each label played without a switch in the running trial, in seconds
    _listened: dict[str, float] = field(default_factory=dict)

    @property
    def done(self) -> bool:
        """Return True once every trial is answered."""
        return self.index >= len(self.trials)

    @property
    def running(self) -> bool:
        """Return True while trials wait for an answer and the block is not stopped."""
        return self.result is None and not self.done

    def sound(self, label: str) -> int:
        """Return the index of the sound a label plays in the running trial."""
        return self.trials[self.index].sounds[LABELS.index(label)]

    def play(self, label: str, now: float, audible: bool) -> None:
        """
        Note that a label started playing.

        :param label: "1" or "2".
        :param now: The loop time the player is expected to play it.
        :param audible: Whether the player plays, a label is not listened to in silence.
        """
        self._end_stretch(now)
        self.playing_label = label
        self._heard_at = now
        self._playing_since = now if audible else None

    def set_audible(self, audible: bool, now: float) -> None:
        """
        Count the playing label from now on, or stop counting it.

        :param audible: Whether the player plays.
        :param now: The loop time.
        """
        if not audible:
            self._end_stretch(now)
            self._playing_since = None
        elif self._playing_since is None and self.playing_label is not None:
            # a label that is not heard yet is not listened to either
            self._playing_since = max(now, self._heard_at)

    def listened_at(self) -> float | None:
        """
        Return the loop time from which each label played `min_listen_s` without a switch.

        None while that takes another label switch in this trial, or the player to play.
        """
        playing = self.playing_label
        if (
            playing is None
            or self._playing_since is None
            or any(
                self._listened.get(label, 0.0) < self.min_listen_s
                for label in LABELS
                if label != playing
            )
        ):
            return None
        if self._listened.get(playing, 0.0) >= self.min_listen_s:
            return self._playing_since
        return self._playing_since + self.min_listen_s

    def answer(self, answer: str) -> None:
        """
        Record the answer to the running trial and move to the next.

        :param answer: "1", "2" or "same".
        """
        self.answers.append(answer)
        self.index += 1
        self.playing_label = None
        self._playing_since = None
        self._listened = {}

    def stop(self) -> None:
        """Stop the block and reveal which sound each answer picked, with the verdict."""
        picks = [0, 0]
        same = 0
        identical = {"trials": 0, "same": 0}
        for trial, answer in zip(self.trials, self.answers, strict=False):
            if trial.kind == "identical":
                identical["trials"] += 1
                identical["same"] += answer == "same"
            elif answer == "same":
                same += 1
            else:
                picks[trial.sounds[LABELS.index(answer)]] += 1
        decisive = sum(picks)
        best = 0 if picks[0] >= picks[1] else 1
        # the winner is picked from the answers, so either sound could have been it
        p = min(1.0, 2 * _at_least_by_chance(picks[best], decisive)) if decisive else None
        if not self.done:
            verdict = "incomplete"
        elif (
            p is not None
            and p <= VERDICT_MAX_P
            and same < VERDICT_MAX_SAME_SHARE * (decisive + same)
        ):
            verdict = "prefers"
        else:
            verdict = "no_preference"
        self.result = {
            "sounds": [
                {"variant": sound["variant"], "options": sound["options"]} for sound in self.sounds
            ],
            "picks": picks,
            "same": same,
            "identical": identical,
            "p": None if p is None else round(p, 4),
            "verdict": verdict,
            "preferred": best if verdict == "prefers" else None,
            "trials": [
                {"kind": trial.kind, "sounds": list(trial.sounds), "answer": answer}
                for trial, answer in zip(self.trials, self.answers, strict=False)
            ],
        }
        self.playing_label = None

    def to_dict(self) -> dict[str, Any]:
        """Return the block as clients get it, without which sound a label plays."""
        return {
            "block_id": self.block_id,
            "trial_index": self.index,
            "block_size": len(self.trials),
            "playing_label": self.playing_label,
            "min_listen_s": self.min_listen_s,
            "done": self.done,
            "result": self.result,
        }

    def _end_stretch(self, now: float) -> None:
        """Count how long the playing label played since its switch."""
        if self.playing_label is not None and self._playing_since is not None:
            self._listened[self.playing_label] = max(
                self._listened.get(self.playing_label, 0.0), now - self._playing_since
            )


def _at_least_by_chance(picks: int, trials: int) -> float:
    """Return the chance of at least this many picks of one sound when both are alike."""
    return sum(math.comb(trials, k) for k in range(picks, trials + 1)) / (1 << trials)
