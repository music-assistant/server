"""Building MPD filter expressions."""

from __future__ import annotations


def quote_value(value: str) -> str:
    """
    Return a value quoted for use in an MPD filter expression or command.

    :param value: The value, e.g. an artist name with quotes in it.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("'", "\\'")
    return f'"{escaped}"'


def tag_equals(tag: str, value: str) -> str:
    """
    Return the filter expression that matches songs whose tag equals a value.

    :param tag: The MPD tag, e.g. "album" or "file".
    :param value: The value the tag must have.
    """
    return f"({tag} == {quote_value(value)})"


def tag_contains(tag: str, value: str) -> str:
    """
    Return the filter expression that matches songs whose tag contains a value.

    Sent with the search command, it ignores case.

    :param tag: The MPD tag, or "any" for every tag.
    :param value: The text the tag must contain.
    """
    return f"({tag} contains {quote_value(value)})"


def all_of(*expressions: str) -> str:
    """
    Return the filter expression that matches songs matching all given expressions.

    :param expressions: The filter expressions.
    """
    if len(expressions) == 1:
        return expressions[0]
    return f"({' AND '.join(expressions)})"
