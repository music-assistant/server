"""Tests for the Music Quiz end-of-game statistics."""

from __future__ import annotations

from music_assistant.providers.music_quiz.answer_types.base import QuizAnswerOutcome
from music_assistant.providers.music_quiz.models import MusicQuizPlayer
from music_assistant.providers.music_quiz.stats import (
    build_game_stats,
    round_fastest,
    round_result,
)


def _player(name: str, active_from_round: int = 0) -> MusicQuizPlayer:
    """Return a player whose player_id is their lowercase name."""
    return MusicQuizPlayer(
        player_id=name.lower(),
        name=name,
        joined_at=0,
        active_from_round=active_from_round,
    )


def _correct(seconds: float, seconds_to_spare: float = 10.0) -> QuizAnswerOutcome:
    """Return a correct outcome."""
    return QuizAnswerOutcome(correct=True, seconds=seconds, seconds_to_spare=seconds_to_spare)


def _wrong(seconds: float = 1.0) -> QuizAnswerOutcome:
    """Return a wrong outcome."""
    return QuizAnswerOutcome(correct=False, seconds=seconds, seconds_to_spare=10.0)


def test_stats_count_rounds_from_join_and_build_awards() -> None:
    """Count each player's rounds from their join round and award the game's best."""
    players = [_player("Alice"), _player("Bob", active_from_round=2), _player("Carol")]
    round_outcomes = [
        {"alice": _correct(5.0), "carol": _wrong(0.5)},
        {"alice": _wrong(), "carol": _wrong()},
        {"alice": _correct(3.0, seconds_to_spare=20.0), "bob": _correct(6.0, 1.5)},
        {"alice": _correct(4.0), "carol": _correct(8.0, seconds_to_spare=-0.2)},
    ]

    stats = build_game_stats(players, round_outcomes, [30.0] * 4)

    assert stats.players == {
        "alice": {
            "rounds_played": 4,
            "rounds_correct": 3,
            "fastest_seconds": 3.0,
            "longest_streak": 2,
        },
        "bob": {
            "rounds_played": 2,
            "rounds_correct": 1,
            "fastest_seconds": 6.0,
            "longest_streak": 1,
        },
        "carol": {
            "rounds_played": 4,
            "rounds_correct": 1,
            "fastest_seconds": 8.0,
            "longest_streak": 1,
        },
    }
    assert stats.awards == [
        {"kind": "fastest", "names": ["Alice"], "value": 3.0},
        {"kind": "most_correct", "names": ["Alice"], "value": 3},
        {"kind": "streak", "names": ["Alice"], "value": 2},
        {"kind": "closest_call", "names": ["Carol"], "value": 0.0},
    ]


def test_round_fastest_names_the_quickest_correct_answer() -> None:
    """Name the quickest correct answer of a round, or nobody when all were wrong."""
    players = [_player("Alice"), _player("Bob")]

    assert round_fastest(players, {"alice": _correct(5.0), "bob": _correct(3.0)}) == {
        "name": "Bob",
        "seconds": 3.0,
    }
    assert round_fastest(players, {"alice": _wrong(0.5)}) is None


def test_round_result_counts_correct_players_out_of_all_taking_part() -> None:
    """Count wrong and unanswered players toward the total but not as correct."""
    players = [_player("Alice"), _player("Bob"), _player("Carol")]

    assert round_result(players, {"alice": _correct(5.0), "bob": _wrong()}) == {
        "correct": 1,
        "total": 3,
    }


def test_tied_players_share_awards_in_player_order() -> None:
    """Name every tied player, in the order of the players list."""
    players = [_player("Alice"), _player("Bob")]
    round_outcomes = [
        {"bob": _correct(2.0, 4.0), "alice": _correct(3.0, 4.0)},
        {"bob": _correct(5.0), "alice": _correct(2.0)},
    ]

    stats = build_game_stats(players, round_outcomes, [30.0, 30.0])

    assert stats.awards == [
        {"kind": "fastest", "names": ["Alice", "Bob"], "value": 2.0},
        {"kind": "most_correct", "names": ["Alice", "Bob"], "value": 2},
        {"kind": "streak", "names": ["Alice", "Bob"], "value": 2},
        {"kind": "closest_call", "names": ["Alice", "Bob"], "value": 4.0},
    ]


def test_awards_nobody_qualifies_for_are_left_out() -> None:
    """Leave out every award when nobody answered correctly, and the streak below two."""
    players = [_player("Alice"), _player("Bob")]

    nobody_correct = build_game_stats(players, [{"alice": _wrong()}, {}], [30.0, 30.0])
    no_streak = build_game_stats(
        players, [{"alice": _correct(2.0)}, {"alice": _wrong()}], [60.0, 60.0]
    )

    assert nobody_correct.awards == []
    assert nobody_correct.players["bob"]["fastest_seconds"] is None
    assert [award["kind"] for award in no_streak.awards] == [
        "fastest",
        "most_correct",
        "closest_call",
    ]


def test_closest_call_is_measured_against_its_own_round_window() -> None:
    """Award the closest call only to answers with at most 20% of their round's window left."""
    players = [_player("Alice"), _player("Bob")]
    round_outcomes = [
        {"alice": _correct(5.0, seconds_to_spare=6.1)},
        {"bob": _correct(4.0, seconds_to_spare=7.9)},
    ]

    stats = build_game_stats(players, round_outcomes, [30.0, 40.0])

    # Alice is just outside 20% of 30s, Bob just inside 20% of 40s
    assert stats.awards[-1] == {"kind": "closest_call", "names": ["Bob"], "value": 7.9}
