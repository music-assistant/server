"""
Convert the rating in the tags of a file, or on the scale of a media server, to stars.

Every tag format has its own scale, and some programs write a scale of their own into it. The
functions here return the stars of a value, 0.5 to 5.0 in half-star steps, or None when the
value says that the item is not rated.
"""

from __future__ import annotations

import math

MAX_STARS = 5

# the highest ID3 POPM byte of each number of stars. The programs that write it disagree:
# Windows (1, 64, 128, 196, 255), MediaMonkey and MusicBee (13, 23, 54, 64, 118, 128, 186, 196,
# 242, 255), Picard and Traktor (51, 102, 153, 204, 255), Banshee and Strawberry (1, 64, 128,
# 192, 255). These bounds read all of them; 1 is one star because Windows writes it for that.
_POPM_BOUNDS: tuple[tuple[int, float | None], ...] = (
    (0, None),
    (1, 1.0),
    (22, 0.5),
    (52, 1.0),
    (63, 1.5),
    (109, 2.0),
    (127, 2.5),
    (169, 3.0),
    (191, 3.5),
    (218, 4.0),
    (247, 4.5),
    (255, 5.0),
)

# the highest WM/SharedUserRating of each number of stars, for the values of Windows
# (1, 25, 50, 75, 99) and those of Picard (19, 39, 59, 79, 99)
_WMA_BOUNDS: tuple[tuple[int, float | None], ...] = (
    (0, None),
    (22, 1.0),
    (42, 2.0),
    (66, 3.0),
    (86, 4.0),
    (99, 5.0),
)


def stars_from_popm(value: int) -> float | None:
    """
    Return the stars of an ID3 POPM rating.

    :param value: The rating byte (0-255).
    """
    return _stars_within(value, _POPM_BOUNDS)


def stars_from_wma(value: str | None) -> float | None:
    """
    Return the stars of a WMA (WM/SharedUserRating) rating.

    :param value: The value of the tag (0-99), or None when the file has none.
    """
    return _stars_within(_parse_number(value), _WMA_BOUNDS)


def stars_from_number(value: str | None) -> float | None:
    """
    Return the stars of a rating written as a plain number.

    :param value: The value of the tag, in stars (up to 5) or as a percentage (up to 100), or
        None when the file has none.
    """
    number = _parse_number(value)
    if number > 100:
        return None
    return _to_half_stars(number if number <= MAX_STARS else number / 100 * MAX_STARS)


def stars_from_fraction(value: str | None) -> float | None:
    """
    Return the stars of a rating written as a fraction.

    :param value: The value of the tag (0.0-1.0), or None when the file has none.
    """
    number = _parse_number(value)
    return _to_half_stars(number * MAX_STARS) if number <= 1 else None


def stars_from_scale(value: float | None, highest: float) -> float | None:
    """
    Return the stars of a rating on a scale that starts at 0 (not rated).

    :param value: The rating, or None when there is none.
    :param highest: The highest value of the scale, which stands for five stars.
    """
    if value is None or value > highest:
        return None
    return _to_half_stars(value * MAX_STARS / highest)
def normalize_rating(value: float | None) -> float | None:
    """
    Return a user-supplied rating in half-star steps, or None when unrated.

    Ratings round to the nearest half star and clamp to the 0.5-5 star scale;
    zero (or less) means the rating is cleared.
    """
    if value is None or value <= 0:
        return None
    return max(0.5, min(MAX_STARS, math.floor(value * 2 + 0.5) / 2))


def _parse_number(value: str | None) -> float:
    """Return the number in a tag value, 0 (not rated) when it holds none."""
    try:
        number = float(value or 0)
    except ValueError:
        return 0
    return number if math.isfinite(number) else 0


def _stars_within(value: float, bounds: tuple[tuple[int, float | None], ...]) -> float | None:
    """Return the stars of the first bound the value does not exceed."""
    return next((stars for highest, stars in bounds if value <= highest), None)


def _to_half_stars(stars: float) -> float | None:
    """Return the stars rounded to the nearest half star, None when there are none."""
    if stars <= 0:
        return None
    return max(0.5, math.floor(stars * 2 + 0.5) / 2)
