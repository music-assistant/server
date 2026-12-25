"""Stateless helpers for a search that forgives spelling errors and numbers written differently."""

from __future__ import annotations

import re
from itertools import accumulate, islice
from typing import TYPE_CHECKING, Final, NamedTuple

from music_assistant_models.helpers import create_safe_string
from music_assistant_models.unique_list import UniqueList
from rapidfuzz import fuzz

from music_assistant.controllers.music.helpers import MIN_FTS_TERM_LENGTH
from music_assistant.helpers.compare import compare_strings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from music_assistant_models.media_items import ItemMapping, MediaItemType

# how many names (those sharing the most distinctive trigrams first) are scored per search
FUZZY_CANDIDATE_LIMIT: Final[int] = 500
# every trigram adds to the lookup time, and the start of a long query finds its names as well
FUZZY_TRIGRAM_LIMIT: Final[int] = 24
# how many artists may contribute their albums or tracks to a tolerant search
FUZZY_ARTIST_LIMIT: Final[int] = 25
# how many albums or tracks of those artists are scored for an "artist - title" search
FUZZY_ARTIST_ITEM_LIMIT: Final[int] = 25000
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
# the words ignore case for ASCII letters only: "İ" is not the "i" of a number word
_ANY_NUMBER_WORD: Final[str] = rf"(?ai:{'|'.join((*_NUMBER_WORDS, 'hundred', 'thousand'))})\b"
_AFTER_HUNDRED_OR_THOUSAND: Final[str] = r"(?:(?<=(?ai:hundred))|(?<=(?ai:thousand)))"
# number words in a row; " - " separates artist and title, so it ends the number.
# No more than 16 words: the value of a longer run would not fit in digits
_SPOKEN_NUMBER: Final[re.Pattern[str]] = re.compile(
    rf"\b{_ANY_NUMBER_WORD}"
    rf"(?:(?:{_AFTER_HUNDRED_OR_THOUSAND}\s+(?ai:and))?(?:\s+|-){_ANY_NUMBER_WORD}){{0,15}}"
)
_SMALL_DIGITS: Final[re.Pattern[str]] = re.compile(r"\b(?:[1-9][0-9]|[0-9])\b")
_NUMBER_OR_WORD: Final[re.Pattern[str]] = re.compile(r"[0-9]+|[a-z]+")
_NON_ASCII: Final[re.Pattern[str]] = re.compile(r"[^\x00-\x7f]")


def number_variants(search_query: str) -> list[str]:
    """
    Return the query with its (English) numbers written the other way.

    Number words become digits ("blink one eighty two" gives "blink 182") and numbers below
    100 become words ("21 pilots" gives "twenty one pilots"). A notation that matches the
    same names as the query itself is left out, and so is one that turns an artist or title
    into one or two digits ("one" as "1").

    :param search_query: The search query as typed or spoken.
    """
    variants = {create_safe_string(search_query, True, True): search_query}
    query_parts = search_query.split(" - ", 1)
    for variant in (
        _SPOKEN_NUMBER.sub(_spoken_to_digits, search_query),
        _SMALL_DIGITS.sub(_digits_to_words, search_query),
    ):
        # one or two digits are a part of far too many names
        if any(
            part != query_part and len(create_safe_string(part, True, True)) < MIN_FTS_TERM_LENGTH
            for part, query_part in zip(variant.split(" - ", 1), query_parts, strict=False)
        ):
            continue
        variants.setdefault(create_safe_string(variant, True, True), variant)
    return list(variants.values())[1:]


def fuzzy_search_terms(search_query: str) -> list[str]:
    """
    Return the normalized forms of a query (as is and with its numbers written the other way).

    :param search_query: The search query as typed or spoken.
    :return: No terms for a query without a letter or digit.
    """
    terms = (
        create_safe_string(query, True, True)
        for query in (search_query, *number_variants(search_query))
    )
    return [term for term in terms if term]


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


def rank_fuzzy_matches(search_query: str, candidates: Iterable[tuple[int, str, str]]) -> list[int]:
    """
    Return the ids of the candidates whose name, or a part of it, is close to a search query.

    A number counts in digits or in words, and another number at the place of the match makes
    another name: "the one" is not "The 1975", "part 4" is not "Part Fourteen" and "symphony
    no. 4" is not the fourth part of "Symphony No. 41". A name without a number there matches.

    :param search_query: The search query, or its artist or title part.
    :param candidates: The item id, normalized name and name of each candidate.
    :return: The matching ids, best match first.
    """
    search_terms = fuzzy_search_terms(search_query)
    query_numbers = _read_numbers(search_query)
    ranking: dict[int, float] = {}
    for item_id, normalized_name, name in candidates:
        score, whole_name_score = max(
            (_similarity(term, normalized_name) for term in search_terms), default=(0.0, 0.0)
        )
        if score >= FUZZY_SCORE_CUTOFF and _numbers_match(query_numbers, name):
            # a name that is close as a whole goes before one that holds a close part
            ranking[item_id] = score + whole_name_score
    return sorted(ranking, key=lambda item_id: ranking[item_id], reverse=True)


def is_near_exact_match(item: MediaItemType | ItemMapping, search_query: str) -> bool:
    """
    Return whether the name of an item is a (near) exact match for the search query.

    The name may differ by a spelling error, not by a number. For an "artist - title" query
    it may also be the title, when one of the artists of the item matches the artist.

    :param item: The item to judge.
    :param search_query: Search query.
    """
    return _matches_query(item, search_query, _is_near_exact_name)


def sort_search_result[SortItemT: MediaItemType | ItemMapping](
    search_query: str,
    items: Sequence[SortItemT],
) -> UniqueList[SortItemT]:
    """
    Sort search results: the items whose name is the search query go first.

    An exact match goes before a near exact one (a spelling error), and both go before the
    matches for the query with its numbers written the other way. Library items lead among
    equal matches. All other items keep their order.

    :param search_query: Search query.
    :param items: The items to sort, as their sources ordered them.
    """
    queries = (search_query, *number_variants(search_query))

    def match_rank(item: SortItemT) -> tuple[int, bool]:
        for index, query in enumerate(queries):
            if _matches_query(item, query, _is_exact_name):
                return (index * 2, item.provider != "library")
            if is_near_exact_match(item, query):
                return (index * 2 + 1, item.provider != "library")
        return (len(queries) * 2, False)

    # search results are already sorted by (streaming) providers on relevance, so we only
    # put the (near) exact name matches on top: the sort is stable, the rest keeps its order.
    # combine it all with uniquelist, so this will deduplicated by default
    return UniqueList(sorted(items, key=match_rank))


def _matches_query(
    item: MediaItemType | ItemMapping,
    search_query: str,
    names_match: Callable[[str, str], bool],
) -> bool:
    """Return whether an item matches a query by its name, or by its name and one of its artists."""
    if names_match(item.name, search_query):
        return True
    # extract the artist and title part in case the
    # query is formatted as "artist - title"
    artist_part, separator, title_part = search_query.partition(" - ")
    if not separator or not names_match(item.name, title_part):
        return False
    # the item name matches the title part only,
    # so the artist part must match one of the item artists
    return any(names_match(artist.name, artist_part) for artist in getattr(item, "artists", []))


def _is_exact_name(name: str, search_query: str) -> bool:
    """Return whether a name is the search query, apart from case, accents and punctuation."""
    return create_safe_string(name) == create_safe_string(search_query)


def _is_near_exact_name(name: str, search_query: str) -> bool:
    """Return whether a name is the search query apart from a spelling error."""
    if not compare_strings(name, search_query, strict=False):
        return False
    # a name with another number is as close in letters, and yet another name
    return _digits(name) == _digits(search_query)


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


class _Number(NamedTuple):
    """A number in a text."""

    digits: str
    # where it starts in the letters and digits of the text
    start: int
    # only spaces or signs keep it apart from the number before it ("7/11", "1, 2 Step")
    follows_number: bool


def _read_numbers(text: str) -> tuple[str, list[_Number]]:
    """Return the letters and digits of a text, its number words as digits, and its numbers."""
    # a number word counts the way the search name spells it ("ØNE" as "one")
    ascii_text = _NON_ASCII.sub(lambda letter: create_safe_string(letter[0], False) or " ", text)
    letters_and_digits = ""
    numbers: list[_Number] = []
    follows_number = False
    for part in _NUMBER_OR_WORD.findall(_SPOKEN_NUMBER.sub(_spoken_to_digits, ascii_text).lower()):
        is_number = part.isdecimal()
        if is_number:
            numbers.append(_Number(part, len(letters_and_digits), follows_number))
        follows_number = is_number
        letters_and_digits += part
    return letters_and_digits, numbers


def _digits(text: str) -> str:
    """Return the numbers of a text as one row of digits."""
    return "".join(number.digits.lstrip("0") or "0" for number in _read_numbers(text)[1])


def _numbers_match(query: tuple[str, list[_Number]], name: str) -> bool:
    """Return whether a name has the numbers of a query (as read) where it matches that query."""
    query_text, query_numbers = query
    if not query_numbers:
        return True
    name_text, name_numbers = _read_numbers(name)
    if not name_numbers:
        return True
    # where the query lies in the name; the padding lets it hang over an edge of the name
    padding = " " * (len(query_text) - 1)
    alignment = fuzz.partial_ratio_alignment(query_text, f"{padding}{name_text}{padding}")
    assert alignment is not None  # for type checking
    name_offset = alignment.dest_start - alignment.src_start - len(padding)
    # a spelling error moves a number by a few letters at most
    reach = 1 + len(query_text) * (100 - FUZZY_SCORE_CUTOFF) // 100
    query_index = name_index = 0
    while query_index < len(query_numbers):
        number = query_numbers[query_index]
        place = number.start + name_offset
        nearby = [
            index
            for index, name_number in enumerate(name_numbers[name_index:], start=name_index)
            if name_number.start - reach < place + len(number.digits)
            and place < name_number.start + len(name_number.digits) + reach
        ]
        if not nearby:
            # the name has no number here, as "OneRepublic" has none for "one republic"
            query_index += 1
            continue
        # another number nearby belongs to another part of the name ("14" in "No. 14, Op. 27")
        name_index = min(nearby, key=lambda index: abs(name_numbers[index].start - place))
        query_spellings = _spellings(query_numbers, query_index)
        name_spellings = _spellings(name_numbers, name_index)
        spelling = next((digits for digits in query_spellings if digits in name_spellings), None)
        if spelling is None:
            return False
        query_index += query_spellings.index(spelling) + 1
        name_index += name_spellings.index(spelling) + 1
    return True


def _spellings(numbers: Sequence[_Number], first: int) -> list[str]:
    """Return the digits of a number, on its own and read as one with those that follow it."""
    in_a_row = [numbers[first].digits]
    for number in numbers[first + 1 :]:
        if not number.follows_number:
            break
        in_a_row.append(number.digits)
    # "one two step" is "1, 2 Step" and "four forty four" is "4:44"; a leading zero says nothing
    return [digits.lstrip("0") for digits in accumulate(in_a_row)]


def _spoken_to_digits(spoken_number: re.Match[str]) -> str:
    """Return a run of number words as digits, "one eighty two" and "nineteen eighty four" too."""
    numbers: list[int] = []
    # the next word adds to the last number when it is below this, otherwise it follows it
    room = 0
    for word in re.findall(r"[a-z]+", spoken_number[0].lower()):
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
