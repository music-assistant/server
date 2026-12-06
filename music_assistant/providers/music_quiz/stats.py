"""End-of-game statistics and awards for the Music Quiz provider."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict

from music_assistant.providers.music_quiz.answer_types.base import QuizAnswerOutcome
from music_assistant.providers.music_quiz.models import (
    MusicQuizFastestAnswer,
    MusicQuizPlayer,
    MusicQuizRoundResult,
)

MIN_STREAK_AWARD = 2
# max share of the round's answer window left for a closest call
CLOSEST_CALL_MAX_SHARE = 0.2


class MusicQuizPlayerStats(TypedDict):
    """A player's statistics over a finished game."""

    rounds_played: int
    rounds_correct: int
    fastest_seconds: float | None
    longest_streak: int


class MusicQuizAward(TypedDict):
    """An end-of-game award, shared by every player tied for it."""

    kind: str
    names: list[str]
    value: float


@dataclass(frozen=True, slots=True)
class MusicQuizStats:
    """Statistics of a finished game."""

    # keyed by player_id; the state builders place these under the player's name
    players: dict[str, MusicQuizPlayerStats]
    awards: list[MusicQuizAward]


def build_game_stats(
    players: Sequence[MusicQuizPlayer],
    round_outcomes: Sequence[Mapping[str, QuizAnswerOutcome]],
    answer_windows: Sequence[float],
) -> MusicQuizStats:
    """
    Build the per-player statistics and the awards of a finished game.

    :param players: Players in the order they are listed in the public state.
    :param round_outcomes: Main-answer outcomes keyed by player_id, one mapping per revealed
        round in round order.
    :param answer_windows: Answer window in seconds of each round, aligned with round_outcomes.
    """
    player_stats = {player.player_id: _player_stats(player, round_outcomes) for player in players}
    correct_outcomes = [
        (player, outcome)
        for outcomes in round_outcomes
        for player in players
        if (outcome := outcomes.get(player.player_id)) and outcome.correct
    ]
    closest_calls = [
        (player, outcome)
        for outcomes, answer_window in zip(round_outcomes, answer_windows, strict=True)
        for player in players
        if (outcome := outcomes.get(player.player_id))
        and outcome.correct
        and outcome.seconds_to_spare <= CLOSEST_CALL_MAX_SHARE * answer_window
    ]
    awards = [
        award
        for award in (
            _lowest_award("fastest", players, correct_outcomes, lambda outcome: outcome.seconds),
            _highest_award(
                "most_correct",
                players,
                lambda player: player_stats[player.player_id]["rounds_correct"],
                minimum=1,
            ),
            _highest_award(
                "streak",
                players,
                lambda player: player_stats[player.player_id]["longest_streak"],
                minimum=MIN_STREAK_AWARD,
            ),
            _lowest_award(
                "closest_call",
                players,
                closest_calls,
                lambda outcome: max(outcome.seconds_to_spare, 0.0),
            ),
        )
        if award is not None
    ]
    return MusicQuizStats(players=player_stats, awards=awards)


def round_fastest(
    players: Sequence[MusicQuizPlayer],
    outcomes: Mapping[str, QuizAnswerOutcome],
) -> MusicQuizFastestAnswer | None:
    """
    Return the quickest correct answer of a revealed round, or None when nobody was correct.

    :param players: Players in the order they are listed in the public state.
    :param outcomes: The round's main-answer outcomes keyed by player_id.
    """
    correct = [
        (player, outcome)
        for player in players
        if (outcome := outcomes.get(player.player_id)) and outcome.correct
    ]
    if not correct:
        return None
    player, outcome = min(correct, key=lambda item: item[1].seconds)
    return {"name": player.name, "seconds": outcome.seconds}


def round_result(
    players: Sequence[MusicQuizPlayer],
    outcomes: Mapping[str, QuizAnswerOutcome],
) -> MusicQuizRoundResult:
    """
    Return how many of a revealed round's players answered correctly.

    :param players: Players taking part in the round.
    :param outcomes: The round's main-answer outcomes keyed by player_id.
    """
    correct = sum(
        1 for player in players if (outcome := outcomes.get(player.player_id)) and outcome.correct
    )
    return {"correct": correct, "total": len(players)}


def _player_stats(
    player: MusicQuizPlayer,
    round_outcomes: Sequence[Mapping[str, QuizAnswerOutcome]],
) -> MusicQuizPlayerStats:
    """Return one player's statistics over the rounds they could answer."""
    rounds_correct = 0
    streak = 0
    longest_streak = 0
    fastest_seconds: float | None = None
    for outcomes in round_outcomes[player.active_from_round :]:
        outcome = outcomes.get(player.player_id)
        if outcome is None or not outcome.correct:
            streak = 0
            continue
        rounds_correct += 1
        streak += 1
        longest_streak = max(longest_streak, streak)
        if fastest_seconds is None or outcome.seconds < fastest_seconds:
            fastest_seconds = outcome.seconds
    return {
        "rounds_played": len(round_outcomes[player.active_from_round :]),
        "rounds_correct": rounds_correct,
        "fastest_seconds": fastest_seconds,
        "longest_streak": longest_streak,
    }


def _lowest_award(
    kind: str,
    players: Sequence[MusicQuizPlayer],
    correct_outcomes: Sequence[tuple[MusicQuizPlayer, QuizAnswerOutcome]],
    measure: Callable[[QuizAnswerOutcome], float],
) -> MusicQuizAward | None:
    """Return the award for the lowest measured correct answer, shared on a tie."""
    if not correct_outcomes:
        return None
    value = min(measure(outcome) for _, outcome in correct_outcomes)
    winners = {
        player.player_id for player, outcome in correct_outcomes if measure(outcome) == value
    }
    names = [player.name for player in players if player.player_id in winners]
    return {"kind": kind, "names": names, "value": value}


def _highest_award(
    kind: str,
    players: Sequence[MusicQuizPlayer],
    measure: Callable[[MusicQuizPlayer], int],
    *,
    minimum: int,
) -> MusicQuizAward | None:
    """Return the award for the highest measured player, shared on a tie."""
    value = max((measure(player) for player in players), default=0)
    if value < minimum:
        return None
    names = [player.name for player in players if measure(player) == value]
    return {"kind": kind, "names": names, "value": value}
