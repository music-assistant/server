"""Tests for telling which Sendspin clients keep their audio at a timed stream/clear."""

from __future__ import annotations

import pytest
from aiosendspin.models.core import DeviceInfo

from music_assistant.providers.sendspin.timed_clear import keeps_audio_at_timed_clear


def _info(
    manufacturer: str | None = None,
    product_name: str | None = None,
    software_version: str | None = None,
) -> DeviceInfo:
    return DeviceInfo(
        product_name=product_name, manufacturer=manufacturer, software_version=software_version
    )


@pytest.mark.parametrize(
    ("device_info", "keeps_audio"),
    [
        # ESPHome reporting its own version
        (_info("ESPHome", "kitchen-speaker", "2026.11.1"), False),
        (_info("ESPHome", "kitchen-speaker", "2025.12.0"), False),
        (_info("ESPHome", "kitchen-speaker", "2026.12.0"), True),
        (_info("ESPHome", "kitchen-speaker", "2027.1.3"), True),
        # a beta or a development build counts as the release it leads up to
        (_info("ESPHome", "kitchen-speaker", "2026.11.0b4"), False),
        (_info("ESPHome", "kitchen-speaker", "2026.12.0b1"), True),
        (_info("ESPHome", "kitchen-speaker", "2026.12.0-dev"), True),
        (_info("ESPHome", "kitchen-speaker", "2026.12.0-dev20261201"), True),
        # a version that does not read as one tells nothing
        (_info("ESPHome", "kitchen-speaker", "custom"), True),
        (_info("ESPHome", "kitchen-speaker", None), True),
        # sendspin-cli reports the version of its client library
        (_info(None, "Linux", "aiosendspin 10.2.2"), False),
        (_info("Acme", "macOS 14.5", "aiosendspin 12.1.0"), False),
        # the Music Assistant mobile app
        (_info("Music Assistant", "Mobile Application", "0.17.0"), False),
        (_info("Music Assistant", "Mobile Application", "0.18.0"), True),
        (_info("Music Assistant", "Mobile Application", "1.0.2"), True),
        # the Music Assistant desktop app reports the name of its player
        (_info("Music Assistant", "Study", "0.8.0"), False),
        (_info(None, "Sendspin for Windows", "1.4.0"), False),
        # anything else is taken to keep its audio
        (_info("Google Inc.", "Web Player", "Mozilla/5.0"), True),
        (_info("sendspin-cpp-cli", "sendspin-cli", "1.0.0"), True),
        (_info(None, "Sendspin for Linux", None), True),
        (_info("Nabu Casa", "Voice PE", "25.11.0"), True),
        (None, True),
    ],
)
def test_clients_known_to_drop_their_audio(
    device_info: DeviceInfo | None, keeps_audio: bool
) -> None:
    """Only the client versions known to drop their audio are told apart from the rest."""
    assert keeps_audio_at_timed_clear(device_info) is keeps_audio


@pytest.mark.parametrize(
    ("hass_sw_version", "keeps_audio"),
    [
        ("2026.11.1 (Nov 20 2026, 12:00:00)", False),
        ("2026.12.0 (Dec 17 2026, 09:30:00)", True),
        ("2026.11.0b4 (Nov 20 2026, 12:00:00)", False),
        # a device with a project of its own
        ("25.11.0 (ESPHome 2026.11.2)", False),
        ("25.12.1 (ESPHome 2026.12.0)", True),
        # a beta or a development build counts as the release it leads up to
        ("26.11.0 (ESPHome 2026.11.0b4)", False),
        ("26.12.0 (ESPHome 2026.12.0b1)", True),
        ("26.12.0 (ESPHome 2026.12.0-dev20261201)", True),
    ],
)
def test_esphome_version_home_assistant_knows_decides(
    hass_sw_version: str, keeps_audio: bool
) -> None:
    """The ESPHome version Home Assistant knows wins over what the device reports."""
    # a project of its own hides the ESPHome version in what the device reports
    assert keeps_audio_at_timed_clear(
        _info("Nabu Casa", "Voice PE", "25.11.0"), hass_sw_version
    ) is (keeps_audio)
    assert keeps_audio_at_timed_clear(None, hass_sw_version) is keeps_audio


def test_unreadable_home_assistant_version_falls_back_to_the_hello() -> None:
    """A version Home Assistant reports in another form leaves the hello to decide."""
    assert not keeps_audio_at_timed_clear(_info("ESPHome", "speaker", "2026.11.1"), "unknown")
    assert keeps_audio_at_timed_clear(_info("ESPHome", "speaker", "2026.12.0"), "unknown")
