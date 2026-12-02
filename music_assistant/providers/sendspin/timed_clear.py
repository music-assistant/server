"""
Which Sendspin clients keep their buffered audio at a timed stream/clear.

The server can replace the audio it sent ahead from a point in time on (stream/clear with
`from_timestamp`), and a client is to keep what it buffered before that point. A client that
does not know the field drops all its audio instead, which is heard as a gap. Nothing in
the protocol tells them apart, so the versions known to drop it are listed here; every
other client is taken to keep it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from aiosendspin.models.core import DeviceInfo

# The first ESPHome release whose Sendspin client keeps its audio.
_ESPHOME_FIXED_IN: Final = (2026, 12, 0)
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# Home Assistant reports the firmware of a device with a project of its own as
# "<project version> (ESPHome <version>)".
_HASS_PROJECT_ESPHOME_VERSION = re.compile(r"\(ESPHome ([^)\s]+)\)")


@dataclass(frozen=True)
class _DropsAudio:
    """
    Clients that drop all their audio at a timed clear, by what they report in their hello.

    A field left None matches every client.
    """

    manufacturer: str | None = None
    product_name: str | None = None
    # what the reported software version starts with
    software_version_prefix: str | None = None
    # the first version that keeps its audio, None when no version does
    fixed_in: tuple[int, int, int] | None = None


# The first entry a client matches decides.
_DROPS_AUDIO: Final = (
    # ESPHome that reports its own version (a device without a project of its own)
    _DropsAudio(manufacturer="ESPHome", fixed_in=_ESPHOME_FIXED_IN),
    # sendspin-cli, which reports the version of its client library
    _DropsAudio(software_version_prefix="aiosendspin "),
    # the Music Assistant mobile app
    _DropsAudio(
        manufacturer="Music Assistant", product_name="Mobile Application", fixed_in=(0, 18, 0)
    ),
    # the Music Assistant desktop app
    _DropsAudio(manufacturer="Music Assistant"),
    _DropsAudio(product_name="Sendspin for Windows"),
)


def keeps_audio_at_timed_clear(
    device_info: DeviceInfo | None, hass_sw_version: str | None = None
) -> bool:
    """
    Return whether a client keeps the audio it buffered before a timed stream/clear.

    :param device_info: What the client reports about itself in its hello, if anything.
    :param hass_sw_version: The firmware version Home Assistant knows for the device when
        it is an ESPHome device there, which also tells the ESPHome version of a device
        that reports the version of its own project.
    """
    if hass_sw_version is not None and (esphome_version := _esphome_version(hass_sw_version)):
        return esphome_version >= _ESPHOME_FIXED_IN
    if device_info is None:
        return True
    for entry in _DROPS_AUDIO:
        if entry.manufacturer is not None and entry.manufacturer != device_info.manufacturer:
            continue
        if entry.product_name is not None and entry.product_name != device_info.product_name:
            continue
        software_version = device_info.software_version or ""
        if entry.software_version_prefix is not None and not software_version.startswith(
            entry.software_version_prefix
        ):
            continue
        if entry.fixed_in is None:
            return False
        # a version that does not read as a release (a development build) is taken to keep it
        version = _parse_version(software_version)
        return version is None or version >= entry.fixed_in
    return True


def _esphome_version(hass_sw_version: str) -> tuple[int, int, int] | None:
    """
    Return the ESPHome release in the firmware version Home Assistant knows for a device.

    :param hass_sw_version: "<ESPHome version> (<compilation time>)", or
        "<project version> (ESPHome <version>)" for a device with a project of its own.
    """
    if match := _HASS_PROJECT_ESPHOME_VERSION.search(hass_sw_version):
        return _parse_version(match.group(1))
    return _parse_version(hass_sw_version.split(" ", maxsplit=1)[0])


def _parse_version(version: str) -> tuple[int, int, int] | None:
    """Return a release version as numbers, None for anything else (such as a development build)."""
    if match := _VERSION.fullmatch(version):
        return int(match.group(1)), int(match.group(2)), int(match.group(3))
    return None
