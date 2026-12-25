"""Stateless helpers for the tolerant (spelling errors, written out numbers) library search."""

from __future__ import annotations

import re
from itertools import islice
from typing import TYPE_CHECKING, Final

from music_assistant_models.helpers import create_safe_string
from rapidfuzz import fuzz

from music_assistant.controllers.music.helpers import MIN_FTS_TERM_LENGTH

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# how many names (those sharing the most distinctive trigrams first) are scored per search
FUZZY_CANDIDATE_LIMIT: Final[int] = 500
# every trigram adds to the lookup time, and the start of a long query finds its names as well
FUZZY_TRIGRAM_LIMIT: Final[int] = 24
# how many artists may contribute their albums or tracks to a tolerant search
FUZZY_ARTIST_LIMIT: Final[int] = 25
# how many albums or tracks of those artists are scored for an "artist - title" search
FUZZY_ARTIST_ITEM_LIMIT: Final[int] = 5000
# similarity (0 to 100) from which a name matches: one wrong letter in seven passes,
# while a name that only covers a part of the query stays well below it
FUZZY_SCORE_CUTOFF: Final[int] = 85
# in a shorter term a single edit makes a different word ("muse" and "mouse")
MIN_FUZZY_TERM_LENGTH: Final[int] = 5
# a name may lack this many letters of a term ("and" for "&"), a word such as "live" is more
FUZZY_MISSING_LETTERS_LIMIT: Final[int] = 3

_SMALL_NUMBERS: Final[tuple[str, ...]] = (
    *("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"),
    *("ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen"),
    *("seventeen", "eighteen", "nineteen"),
)
_TENS: Final = ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_NUMBER_WORDS: Final[dict[str, int]] = {
    **{word: value for value, word in enumerate(_SMALL_NUMBERS)},
    **{word: value * 10 for value, word in enumerate(_TENS, start=2)},
}
_ANY_NUMBER_WORD: Final[str] = rf"(?:{'|'.join((*_NUMBER_WORDS, 'hundred', 'thousand'))})\b"
# number words in a row (in lower case); " - " separates artist and title, so it ends the number
_SPOKEN_NUMBER: Final[re.Pattern[str]] = re.compile(
    rf"\b{_ANY_NUMBER_WORD}"
    rf"(?:(?:(?<=hundred)\s+and|(?<=thousand)\s+and)?(?:\s+|-){_ANY_NUMBER_WORD})*"
)
_SMALL_DIGITS: Final[re.Pattern[str]] = re.compile(r"\b(?:[1-9][0-9]|[0-9])\b")


def is_literal_match(search_query: str, name: str) -> bool:
    """
    Return whether a name holds the search query as written, apart from case and punctuation.

    :param search_query: The search query as typed or spoken.
    :param name: The name of the item that was found.
    """
    return create_safe_string(search_query, True, True) in create_safe_string(name, True, True)


def number_variants(search_query: str) -> list[str]:
    """
    Return the query, in lower case, with its (English) numbers written the other way.

    Number words become digits ("blink one eighty two" gives "blink 182") and numbers below
    100 become words ("21 pilots" gives "twenty one pilots"). A notation that matches the
    same names as the query itself is left out, and so is one that turns an artist or title
    into one or two digits ("one" as "1").

    :param search_query: The search query as typed or spoken.
    """
    variants = {create_safe_string(search_query, True, True): search_query}
    search_query = search_query.lower()
    query_parts = search_query.split(" - ")
    for variant in (
        _SPOKEN_NUMBER.sub(_spoken_to_digits, search_query),
        _SMALL_DIGITS.sub(_digits_to_words, search_query),
    ):
        # one or two digits are a part of far too many names
        if any(
            part != query_part and len(create_safe_string(part, True, True)) < MIN_FTS_TERM_LENGTH
            for part, query_part in zip(variant.split(" - "), query_parts, strict=False)
        ):
            continue
        variants.setdefault(create_safe_string(variant, True, True), variant)
    return list(variants.values())[1:]


def fuzzy_search_terms(search_query: str) -> list[str]:
    """
    Return the normalized forms of a query (as is and with its numbers written the other way).

    :param search_query: The search query as typed or spoken.
    """
    return [
        create_safe_string(query, True, True)
        for query in (search_query, *number_variants(search_query))
    ]


def trigram_match_expression(search_terms: Iterable[str]) -> str | None:
    """
    Return the FTS5 MATCH expression for names that share any trigram with the search terms.

    :param search_terms: The normalized search terms.
    :return: None when no term is long enough to hold a trigram.
    """
    trigrams = dict.fromkeys(
        term[start : start + MIN_FTS_TERM_LENGTH]
        for term in search_terms
        for start in range(len(term) - MIN_FTS_TERM_LENGTH + 1)
    )
    return " OR ".join(f'"{trigram}"' for trigram in islice(trigrams, FUZZY_TRIGRAM_LIMIT)) or None


def rank_fuzzy_matches(
    search_terms: Sequence[str], candidates: Iterable[tuple[int, str]]
) -> list[int]:
    """
    Return the ids of the candidates whose name, or a part of it, is close to a search term.

    :param search_terms: The normalized search terms, a candidate has to match any of them.
    :param candidates: The item id and normalized name of each candidate.
    :return: The matching ids, best match first.
    """
    ranking: dict[int, float] = {}
    for item_id, name in candidates:
        score, whole_name_score = max(_similarity(term, name) for term in search_terms)
        if score >= FUZZY_SCORE_CUTOFF:
            # a name that is close as a whole goes before one that holds a close part
            ranking[item_id] = score + whole_name_score
    return sorted(ranking, key=lambda item_id: ranking[item_id], reverse=True)


def _similarity(term: str, name: str) -> tuple[float, float]:
    """Return how well a term matches (a part of) a name, and how well the whole name."""
    whole_name = fuzz.ratio(term, name)
    if len(term) < MIN_FUZZY_TERM_LENGTH:
        return (100.0 if term in name else 0.0, whole_name)
    if len(name) < len(term):
        # partial_ratio would find the name inside the term, "Pink" for "pink floid"
        lacks_a_word = len(term) - len(name) > FUZZY_MISSING_LETTERS_LIMIT
        return (0.0 if lacks_a_word else whole_name, whole_name)
    # partial_ratio scores a window that hangs over an edge of the name on the letters it holds
    # only ("train" on the "rain" of "Rainbow"); the padding makes such a window a full one
    padding = " " * (len(term) - 1)
    return (max(whole_name, fuzz.partial_ratio(term, f"{padding}{name}{padding}")), whole_name)


def _spoken_to_digits(spoken_number: re.Match[str]) -> str:
    """Return a run of number words as digits, "one eighty two" and "nineteen eighty four" too."""
    numbers: list[int] = []
    # the next word adds to the last number when it is below this, otherwise it follows it
    room = 0
    for word in re.findall(r"[a-z]+", spoken_number[0]):
        if word == "and":
            continue
        if word in ("hundred", "thousand"):
            numbers = numbers or [1]
            if word == "hundred":
                room = 100
                # only the part below a hundred counts in hundreds ("one thousand two hundred")
                numbers[-1] += numbers[-1] % 100 * 99
            else:
                room = 1000
                numbers[-1] *= 1000
            continue
        value = _NUMBER_WORDS[word]
        if 0 < value < room:
            numbers[-1] += value
        else:
            numbers.append(value)
        room = 10 if value >= 20 else 0
    return "".join(str(number) for number in numbers)


def _digits_to_words(digits: re.Match[str]) -> str:
    """Return a number below 100 as words."""
    number = int(digits[0])
    if number < len(_SMALL_NUMBERS):
        return _SMALL_NUMBERS[number]
    tens, units = divmod(number, 10)
    return f"{_TENS[tens - 2]} {_SMALL_NUMBERS[units]}" if units else _TENS[tens - 2]
