"""Helpers for Bose soundtouch."""

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

from .client.schema.enums import Key

# errorUpdate codes the speaker sends when a NEXT/PREV press on its remote finds no
# track to skip to (e.g. QPLAY_SKIP_NEXT_FAILED while rendering a single UPnP stream).
SKIP_ERROR_KEYS: dict[str, Key] = {
    "4301": Key.NEXT_TRACK,  # QPLAY_SKIP_NEXT_FAILED
    "4302": Key.PREV_TRACK,  # QPLAY_SKIP_PREV_FAILED
}


def source_id(source: str, source_account: str | None) -> str:
    """Build a stable source id from a SoundTouch source and account."""
    return f"{source}:{source_account}" if source_account else source


def extract_preset_id(message: str) -> int | None:
    """
    Extract a Bose SoundTouch favorite/preset id from a websocket XML message.

    Detects a physical preset button press from the speaker's notification channel.
    """
    try:
        root = DefusedET.fromstring(message)
    except DefusedET.ParseError, DefusedXmlException:
        return None

    preset_id = next(
        (
            element.attrib.get("id")
            for element in root.iter()
            if _local_name(element.tag) == "preset"
        ),
        None,
    )

    try:
        return int(preset_id) if preset_id else None
    except TypeError, ValueError:
        return None


def extract_skip_error(message: str) -> Key | None:
    """
    Extract the skip key that the speaker failed to handle from a websocket XML message.

    A NEXT/PREV press on the physical remote while the speaker renders a single UPnP
    stream has nowhere to skip to, so the speaker reports it as an errorUpdate.

    :param message: The raw websocket XML message.
    :return: Key.NEXT_TRACK or Key.PREV_TRACK for a failed skip, else None.
    """
    if "errorUpdate" not in message:
        return None
    try:
        root = DefusedET.fromstring(message)
    except DefusedET.ParseError, DefusedXmlException:
        return None
    for element in root.iter():
        if _local_name(element.tag) != "error":
            continue
        if skip_key := SKIP_ERROR_KEYS.get(element.attrib.get("value", "")):
            return skip_key
    return None


def _local_name(tag: str) -> str:
    """Return an XML tag name without its namespace prefix."""
    return tag.rsplit("}", 1)[-1]
