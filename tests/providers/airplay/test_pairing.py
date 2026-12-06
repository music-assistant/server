"""Tests for the AirPlay pairing session (cliairplay pair-setup handling)."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.providers.airplay.constants import StreamingProtocol
from music_assistant.providers.airplay.pairing import PAIR_PIN_START_HEADERS, AirPlayPairing

# stderr of a pair-setup run that hit the ATV's pairing rate limit (HAP backoff)
BACKOFF_STDERR = [
    "[01:08:00.786] ap2_hap_create:608 [HAP] Created context without credentials",
    "[01:08:00.786] ap2_hap_pair_setup_pin:1197 [HAP] Starting HomeKit pair-setup (PIN)...",
    "[01:08:00.796] ap2_hap_pair_setup_pin:1215 [HAP] /pair-pin-start -> 200",
    "[01:08:00.927] ap2_hap_pair_setup_pin:1236 [HAP] Pair-setup M2 error tag: 3",
    "Pairing failed.",
]


def _make_pairing() -> AirPlayPairing:
    """Build an AirPlay 2 pairing session without starting anything."""
    return AirPlayPairing(
        address="192.168.68.60",
        name="Apple TV",
        protocol=StreamingProtocol.AIRPLAY2,
        logger=logging.getLogger("test.airplay.pairing"),
        port=7000,
        device_id="ABCDEF0123456789",
    )


def _attach_proc(pairing: AirPlayPairing, **overrides: object) -> MagicMock:
    """Attach a fake live pair-setup process to the pairing session."""
    proc = MagicMock()
    proc.closed = False
    proc.write = AsyncMock()
    proc.read = AsyncMock(return_value=b"")
    proc.wait_with_timeout = AsyncMock(return_value=1)
    proc.kill = AsyncMock()
    for name, value in overrides.items():
        setattr(proc, name, value)
    pairing._pair_proc = proc
    return proc


def test_pair_setup_error_prefers_specific_line_over_trailer() -> None:
    """The generic "Pairing failed." trailer must not hide the specific error line."""
    pairing = _make_pairing()
    pairing._pair_proc_stderr = list(BACKOFF_STDERR)
    assert pairing._pair_setup_error() == "Pair-setup M2 error tag: 3"


def test_pair_setup_error_falls_back_to_trailer() -> None:
    """With no specific line, the generic trailer is still better than nothing."""
    pairing = _make_pairing()
    pairing._pair_proc_stderr = ["Enter the PIN shown on the device: ", "Pairing failed."]
    assert pairing._pair_setup_error() == "Pairing failed."


async def test_backoff_failure_carries_specific_translation() -> None:
    """A device in HAP backoff (error tag 3) surfaces as the pairing_backoff error."""
    pairing = _make_pairing()
    _attach_proc(pairing, write=AsyncMock(side_effect=BrokenPipeError))
    pairing._pair_proc_stderr = list(BACKOFF_STDERR)

    with pytest.raises(PlayerCommandFailed) as excinfo:
        await pairing.finish_pairing(pin="1234")

    assert excinfo.value.translation_key == "pairing_backoff"
    assert "error tag: 3" in str(excinfo.value)


@pytest.mark.parametrize(
    ("tag", "translation_key"),
    [(2, "pairing_wrong_pin"), (3, "pairing_backoff"), (5, "pairing_backoff")],
)
async def test_hap_error_tags_map_to_specific_translations(tag: int, translation_key: str) -> None:
    """Actionable HAP error tags surface as their specific error translation."""
    pairing = _make_pairing()
    _attach_proc(pairing)
    pairing._pair_proc_stderr = [
        f"[10:00:01.000] ap2_hap_pair_setup_pin:1310 [HAP] Pair-setup M4 error tag: {tag}",
        "Pairing failed.",
    ]

    with pytest.raises(PlayerCommandFailed) as excinfo:
        await pairing.finish_pairing(pin="0000")

    assert excinfo.value.translation_key == translation_key


async def test_error_line_glued_to_pin_prompt_still_surfaces() -> None:
    """
    Surface the error even when it arrives glued to the PIN prompt.

    The binary writes its PIN prompt without a newline, so the line-based stderr
    reader glues the prompt to the front of the next line - which on a post-PIN
    failure is the error line itself.
    """
    pairing = _make_pairing()
    _attach_proc(pairing)
    pairing._pair_proc_stderr = [
        "[10:00:00.000] ap2_hap_pair_setup_pin:1272 [HAP] Pair-setup M2 OK - waiting for the PIN entry",
        "Enter the PIN shown on the device: [10:00:05.000] ap2_hap_pair_setup_pin:1313 "
        "[HAP] Pair-setup M4 error tag: 2 (authentication failed - wrong PIN or key mismatch)",
        "Pairing failed.",
    ]

    with pytest.raises(PlayerCommandFailed) as excinfo:
        await pairing.finish_pairing(pin="0000")

    assert excinfo.value.translation_key == "pairing_wrong_pin"
    assert "error tag: 2" in str(excinfo.value)
    assert "M2 OK" not in str(excinfo.value)


async def test_unclassified_failure_uses_generic_pairing_translation() -> None:
    """Failures without a HAP error tag surface as the generic pairing error."""
    pairing = _make_pairing()
    _attach_proc(pairing)
    pairing._pair_proc_stderr = ["Cannot connect to 192.168.68.60:7000"]

    with pytest.raises(PlayerCommandFailed) as excinfo:
        await pairing.finish_pairing(pin="1234")

    assert excinfo.value.translation_key == "pairing_failed"
    assert "Cannot connect" in str(excinfo.value)


async def test_raop_pin_start_sends_receiver_headers() -> None:
    """RAOP pairing names the client on /pair-pin-start so OS 27 receivers show their PIN."""
    pairing = AirPlayPairing(
        address="192.168.68.60",
        name="HomeView",
        protocol=StreamingProtocol.RAOP,
        logger=logging.getLogger("test.airplay.pairing"),
        port=7000,
        device_id="ABCDEF0123456789",
    )
    response = MagicMock(status=200)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=None)
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post = MagicMock(return_value=context)
    pairing._session = session

    assert await pairing.start_pin_pairing()

    session.post.assert_called_once()
    assert session.post.call_args.args[0] == "http://192.168.68.60:7000/pair-pin-start"
    headers = session.post.call_args.kwargs["headers"]
    assert headers == PAIR_PIN_START_HEADERS
    assert headers["X-Apple-Client-Name"] == "Music Assistant"


async def test_pair_setup_names_the_client() -> None:
    """The pair-setup process names Music Assistant, which the receiver shows next to its PIN."""
    pairing = _make_pairing()
    pairing._cli_binary = "cliairplay"
    with patch("music_assistant.providers.airplay.pairing.AsyncProcess") as process_cls:
        process_cls.return_value.start = AsyncMock()
        await pairing._start_pair_setup_process()

    args = process_cls.call_args.args[0]
    assert args[args.index("--client-name") + 1] == "Music Assistant"
