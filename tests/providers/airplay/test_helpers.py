"""Unit tests for AirPlay provider helpers."""

import plistlib
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientError
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia, PlayerSource
from music_assistant_models.player_queue import PlayerQueue
from pyatv.auth.hap_pairing import AuthenticationType, parse_credentials

from music_assistant.helpers.timeline_clock import TimelineClock, rate_term_ns
from music_assistant.providers.airplay.constants import (
    AIRPLAY_DISCOVERY_TYPE,
    RAOP_DISCOVERY_TYPE,
    AirPlayRemoteCommand,
)
from music_assistant.providers.airplay.helpers import (
    _CLI_BINARY_CHECK_TIMEOUT,
    ReceiverInfo,
    SetKind,
    SetMembership,
    airplay_volume_to_samsung_level,
    cli_clock_args,
    cli_clock_time,
    convert_airplay_volume,
    convert_hap_credentials,
    default_buffer_depth,
    get_cli_binary,
    get_decoded_property,
    get_model_info,
    is_apple_device,
    is_apple_tv,
    is_homepod,
    is_homeview,
    is_samsung,
    level_to_stored_volume,
    parse_set_membership,
    probe_receiver_info,
    samsung_level_to_airplay_volume,
    serialize_txt_records,
    stored_volume_to_level,
    supported_remote_commands,
    supports_airplay2,
    supports_companion_pairing,
)

ALAC_44100_24 = 1 << 19
ALAC_48000_24 = 1 << 21


def test_cli_clock_time_ignores_wall_clock_steps() -> None:
    """A wall clock step does not move the cliairplay timeline."""
    clock = TimelineClock()
    with patch("music_assistant.helpers.timeline_clock.raw_clock_ns", return_value=4 * 10**14):
        before = cli_clock_time(clock)
        with (
            patch("time.time", return_value=time.time() + 3600),
            patch("time.time_ns", return_value=time.time_ns() + 3600 * 10**9),
        ):
            during = cli_clock_time(clock)

    assert during == before


def test_cli_clock_time_starts_at_unix_time() -> None:
    """The cliairplay timeline reads as unix time when the clock is created."""
    with (
        patch("music_assistant.helpers.timeline_clock.raw_clock_ns", return_value=4 * 10**14),
        patch("time.time_ns", return_value=1_700_000_000 * 10**9),
    ):
        assert cli_clock_time(TimelineClock()) == 1_700_000_000


@pytest.mark.parametrize("rate_ppb", [0, 857_000, -857_000, 2_000_000])
def test_cli_clock_args_give_cliairplay_the_same_timeline(rate_ppb: int) -> None:
    """From its arguments, cliairplay computes the very time cli_clock_time reads."""
    clock = TimelineClock()
    with patch("music_assistant.helpers.timeline_clock.raw_clock_ns", return_value=4 * 10**14):
        clock.set_rate(rate_ppb)
    args = cli_clock_args(clock)
    offset_ns = int(args[args.index("--clock-offset-ns") + 1])
    assert int(args[args.index("--clock-rate-ppb") + 1]) == rate_ppb

    for raw_ns in (4 * 10**14, 4 * 10**14 + 123_456_789, 2 * 10**15 + 1):
        with patch("music_assistant.helpers.timeline_clock.raw_clock_ns", return_value=raw_ns):
            timeline_unix_ns = clock.now_ns() + clock.unix_offset_ns
            unix_now = cli_clock_time(clock)
        # host_clock_now_ns() of cliairplay: the raw clock plus the offset and the rate term
        assert raw_ns + offset_ns + rate_term_ns(raw_ns, rate_ppb) == timeline_unix_ns
        assert unix_now == timeline_unix_ns / 1e9


@pytest.mark.parametrize(
    ("airplay_percentage", "level"),
    [
        (0, 0),
        (5, 1),
        (10, 1),
        (15, 2),
        (20, 3),
        (25, 4),
        (30, 6),
        (40, 10),
        (50, 15),
        (58, 21),
        (60, 23),
        (70, 33),
        (100, 100),
    ],
)
def test_airplay_volume_to_samsung_level_is_what_the_device_shows(
    airplay_percentage: int, level: int
) -> None:
    """The level is the one measured on a Samsung receiver, per percentage of the dB scale."""
    airplay_volume = (airplay_percentage - 100) * 0.3

    assert convert_airplay_volume(airplay_volume) == airplay_percentage
    assert airplay_volume_to_samsung_level(airplay_volume) == level


@pytest.mark.parametrize(
    ("level", "airplay_volume"), [(0, -30.0), (10, -17.82), (20, -12.94), (100, 0.0)]
)
def test_samsung_level_to_airplay_volume_is_what_the_device_reports(
    level: int, airplay_volume: float
) -> None:
    """The AirPlay volume of a level is the one a Samsung receiver reports at that level."""
    assert samsung_level_to_airplay_volume(level) == pytest.approx(airplay_volume, abs=0.01)


def test_samsung_volume_conversions_are_each_others_inverse() -> None:
    """Every level survives the way to the AirPlay scale of a Samsung receiver and back."""
    for level in range(101):
        assert airplay_volume_to_samsung_level(samsung_level_to_airplay_volume(level)) == level


@pytest.mark.parametrize(("airplay_volume", "level"), [(-144.0, 0), (3.0, 100)])
def test_airplay_volume_to_samsung_level_stays_on_the_scale(
    airplay_volume: float, level: int
) -> None:
    """A volume outside of the AirPlay scale is the nearest end of the level range."""
    assert airplay_volume_to_samsung_level(airplay_volume) == level


@pytest.mark.parametrize(
    ("manufacturer", "expected"),
    [("Samsung", True), ("SAMSUNG", True), ("Samsung Electronics", True), ("Sonos", False)],
)
def test_is_samsung(manufacturer: str, expected: bool) -> None:
    """A Samsung receiver is recognised by its manufacturer, in any case."""
    assert is_samsung(manufacturer) is expected


@pytest.mark.parametrize("manufacturer", ["Samsung", "Acme"])
def test_every_level_comes_back_from_the_stored_volume(manufacturer: str) -> None:
    """A stored level is read back as the same level, also from a scale of its own."""
    for level in range(101):
        stored_volume = level_to_stored_volume(manufacturer, level)
        assert 0 <= stored_volume <= 100
        assert stored_volume_to_level(manufacturer, stored_volume) == level


def test_a_receiver_on_the_even_scale_stores_the_level_itself() -> None:
    """The stored volume of a receiver without a scale of its own is its whole level."""
    stored_volume = level_to_stored_volume("Acme", 57)

    assert stored_volume == 57
    assert isinstance(stored_volume, int)


def test_get_decoded_property_matches_case_insensitively() -> None:
    """TXT record keys resolve regardless of the casing advertised on the wire."""
    discovery_info = MagicMock()
    discovery_info.decoded_properties = {"rpFl": "0x367A2", "SystemBuildVersion": "21K69"}

    assert get_decoded_property(discovery_info, "rpFl") == "0x367A2"
    assert get_decoded_property(discovery_info, "rpfl") == "0x367A2"
    assert get_decoded_property(discovery_info, "systembuildversion") == "21K69"
    assert get_decoded_property(discovery_info, "missing") is None


@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        # Apple TV advertises its flags under the mixed-case wire key "rpFl"
        ({"rpFl": "0x367A2"}, True),
        # HomePod: PIN pairing not supported
        ({"rpFl": "0x62792"}, False),
        # pairing explicitly disabled
        ({"rpFl": "0x367A6"}, False),
        ({"rpFl": "invalid"}, False),
        ({}, False),
    ],
)
def test_supports_companion_pairing(properties: dict[str, str], expected: bool) -> None:
    """Companion PIN pairing support is read from the wire-cased rpFl flags."""
    discovery_info = MagicMock()
    discovery_info.decoded_properties = properties
    assert supports_companion_pairing(discovery_info) is expected


def test_supports_companion_pairing_without_service() -> None:
    """A device without a Companion service is never pairable."""
    assert supports_companion_pairing(None) is False


@pytest.mark.parametrize(
    ("features_value", "expected"),
    [
        # Apple TV 4K: UnifiedMediaControl (38) and CoreUtils (48) set
        ("0x4A7FDFD5,0x3C177FDE", True),
        # Sonos: UnifiedMediaControl set
        ("0x445F8A00,0x1C340", True),
        # legacy RAOP-only receiver (single low field, bits 38/48 unreachable)
        ("0x5A7FFFF7", False),
        # high field present but neither AirPlay 2 bit set
        ("0xFFFFFFFF,0x2", False),
        # bit 48 (CoreUtils) alone is enough
        ("0x0,0x10000", True),
        # missing/garbage values never claim support
        (None, False),
        ("", False),
        ("not-a-number", False),
    ],
)
def test_supports_airplay2(features_value: str | None, expected: bool) -> None:
    """AirPlay 2 support is detected from the UnifiedMediaControl/CoreUtils feature bits."""
    assert supports_airplay2(features_value) is expected


def test_serialize_txt_records() -> None:
    """TXT records serialize to space-separated k=v pairs, skipping unsafe entries."""
    discovery_info = MagicMock()
    discovery_info.decoded_properties = {
        "features": "0x5A7FFFF7,0x1E",
        "flags": "0x4",
        "deviceid": "AA:BB:CC:DD:EE:FF",
        "manufacturer": "Acme, Inc.",  # value contains a space: skipped
        "odd key": "value",  # key contains a space: skipped
        "empty": None,  # zeroconf may decode a valueless entry as None: skipped
    }
    txt = serialize_txt_records(discovery_info)
    pairs = txt.split(" ")
    assert "features=0x5A7FFFF7,0x1E" in pairs
    assert "flags=0x4" in pairs
    assert "deviceid=AA:BB:CC:DD:EE:FF" in pairs
    assert len(pairs) == 3


@pytest.mark.parametrize(
    ("system", "machine", "expected_name"),
    [
        ("Linux", "arm64", "cliairplay-linux-aarch64"),
        ("Linux", "amd64", "cliairplay-linux-x86_64"),
        ("Darwin", "aarch64", "cliairplay-macos-arm64"),
        ("Darwin", "x86_64", "cliairplay-macos-x86_64"),
    ],
)
async def test_get_cli_binary_uses_release_asset_name(
    system: str,
    machine: str,
    expected_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Resolve platform aliases to the filename installed by development setup.

    The runtime lookup must use the exact release asset name for every supported alias.
    """
    check_output = AsyncMock(return_value=(0, b"cliairplay v0.1.0 check"))
    monkeypatch.setattr("music_assistant.providers.airplay.helpers.platform.system", lambda: system)
    monkeypatch.setattr(
        "music_assistant.providers.airplay.helpers.platform.machine", lambda: machine
    )
    monkeypatch.setattr("music_assistant.providers.airplay.helpers.check_output", check_output)

    result = await get_cli_binary()

    assert result.endswith(f"/bin/{expected_name}")
    check_output.assert_awaited_once_with(result, "--check", timeout=_CLI_BINARY_CHECK_TIMEOUT)


async def test_get_cli_binary_raises_when_check_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A binary that never answers --check surfaces as RuntimeError, not a hang."""
    check_output = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(
        "music_assistant.providers.airplay.helpers.platform.system", lambda: "Darwin"
    )
    monkeypatch.setattr(
        "music_assistant.providers.airplay.helpers.platform.machine", lambda: "aarch64"
    )
    monkeypatch.setattr("music_assistant.providers.airplay.helpers.check_output", check_output)

    with pytest.raises(RuntimeError, match="did not respond to --check"):
        await get_cli_binary()


@pytest.mark.parametrize(
    ("info", "expected_hires"),
    [
        # Apple TV: 24-bit listed for the buffered stream only
        (
            {
                "supportedAudioFormatsExtended": {
                    "audioStream": [11, 18, 22, 24],
                    "bufferStream": [19, 21, 22, 23],
                }
            },
            True,
        ),
        # Sonos: 16-bit only on both streams
        (
            {
                "supportedAudioFormatsExtended": {
                    "audioStream": [18, 22],
                    "bufferStream": [18, 22],
                }
            },
            False,
        ),
        # Mac: legacy mask for the realtime stream, extended table for the buffered one
        (
            {
                "supportedFormats": {"audioStream": 0x1440800},
                "supportedAudioFormatsExtended": {"bufferStream": [21, 22, 23]},
            },
            True,
        ),
        # receivers that publish no format tables at all
        ({"deviceid": "AA:BB:CC:DD:EE:FF"}, False),
    ],
)
async def test_probe_receiver_info_formats(info: dict[str, Any], expected_hires: bool) -> None:
    """The advertised formats are read from the union of both /info stream tables."""
    mass = _mass_serving_info(info)

    receiver = await probe_receiver_info(mass, "10.0.0.5", 7000)

    assert bool(receiver.audio_formats & (ALAC_44100_24 | ALAC_48000_24)) is expected_hires
    mass.http_session.get.assert_called_once()
    assert mass.http_session.get.call_args.args[0] == "http://10.0.0.5:7000/info"


@pytest.mark.parametrize(
    ("info", "lists_aac"),
    [
        # Sonos: AAC at 44.1 kHz for both streams
        (
            {"supportedAudioFormatsExtended": {"audioStream": [18, 22], "bufferStream": [18, 22]}},
            True,
        ),
        ({"supportedFormats": {"bufferStream": 1 << 22}}, True),
        # a realtime stream carries no AAC, whatever the receiver lists for it
        ({"supportedAudioFormatsExtended": {"audioStream": [22], "bufferStream": [21]}}, False),
        # AAC at 48 kHz only, which is not the rate it is sent in
        ({"supportedAudioFormatsExtended": {"bufferStream": [21, 23]}}, False),
        ({}, False),
    ],
)
async def test_probe_receiver_info_lists_aac(info: dict[str, Any], lists_aac: bool) -> None:
    """A receiver lists AAC when its buffered stream takes it at 44.1 kHz."""
    receiver = await probe_receiver_info(_mass_serving_info(info), "10.0.0.5", 7000)

    assert receiver.lists_aac is lists_aac


async def test_probe_receiver_info_reads_the_device_id_from_the_same_answer() -> None:
    """One /info answer tells both who the receiver is and the formats it advertises."""
    mass = _mass_serving_info(
        {
            "deviceID": "AA:BB:CC:DD:EE:FF",
            "supportedAudioFormatsExtended": {"bufferStream": [21]},
        }
    )

    receiver = await probe_receiver_info(mass, "10.0.0.5", 7000)

    assert receiver == ReceiverInfo(device_id="AA:BB:CC:DD:EE:FF", audio_formats=ALAC_48000_24)
    mass.http_session.get.assert_called_once()


@pytest.mark.parametrize(
    "device_id",
    [
        # no deviceID at all
        None,
        "00:00:00:00:00:00",
        "FF:FF:FF:FF:FF:FF",
        "not-a-mac-address",
        "AA:BB:CC:DD:EE",
        0xAABBCCDDEEFF,
    ],
)
async def test_probe_receiver_info_without_a_valid_device_id(device_id: Any) -> None:
    """A receiver that names no valid MAC address as its id does not say who it is."""
    info: dict[str, Any] = {"supportedAudioFormatsExtended": {"bufferStream": [21]}}
    if device_id is not None:
        info["deviceID"] = device_id
    mass = _mass_serving_info(info)

    receiver = await probe_receiver_info(mass, "10.0.0.5", 7000)

    assert receiver == ReceiverInfo(device_id=None, audio_formats=ALAC_48000_24)


async def test_probe_receiver_info_ipv6_address() -> None:
    """An IPv6 receiver address is bracketed for the request URL."""
    mass = _mass_serving_info({})

    await probe_receiver_info(mass, "fe80::1", 7000)

    assert mass.http_session.get.call_args.args[0] == "http://[fe80::1]:7000/info"


@pytest.mark.parametrize(
    "response",
    [
        ClientError("unreachable"),
        TimeoutError,
        b"not-a-plist",
        plistlib.dumps(["AA:BB:CC:DD:EE:FF"], fmt=plistlib.FMT_BINARY),
        403,
        404,
    ],
)
async def test_probe_receiver_info_failures(response: Any) -> None:
    """An unreachable, refusing or nonsensical receiver tells nothing instead of raising."""
    if isinstance(response, int):
        # the body of a refused request names an id and formats, which must not be taken
        mass = _mass_serving_info(
            {"deviceID": "AA:BB:CC:DD:EE:FF", "supportedFormats": {"audioStream": 1 << 21}},
            status=response,
        )
    elif isinstance(response, bytes):
        mass = _mass_serving_info({})
        mass.http_session.get.return_value.__aenter__.return_value.read = AsyncMock(
            return_value=response
        )
    else:
        mass = MagicMock()
        mass.http_session.get = MagicMock(side_effect=response)

    assert await probe_receiver_info(mass, "10.0.0.5", 7000) == ReceiverInfo(
        device_id=None, audio_formats=0
    )


def _mass_serving_info(info: dict[str, Any], status: int = 200) -> MagicMock:
    """Build a mass mock whose http session serves the given /info plist."""
    response = MagicMock()
    response.status = status
    response.read = AsyncMock(return_value=plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    mass = MagicMock()
    mass.http_session.get = MagicMock(return_value=context)
    return mass


def test_default_buffer_depth_family_table() -> None:
    """
    Every family defaults to Automatic since buffered became the auto-route.

    The LinkPlay generations that used to need a deepened realtime queue
    (WiiM 1750 ms, Edifier MS50A 2500 ms) manage their own buffer on the
    buffered stream; the per-player depth setting remains as the manual
    override for field reports.
    """
    assert (
        default_buffer_depth("Linkplay Technology Inc.", "WiiM Pro Receiver", "p20.4.8.814756") == 0
    )
    assert default_buffer_depth("Edifier Inc", "Edifier MS50A", "p20.Linkplay.4.6.430230") == 0
    assert default_buffer_depth("Sonos", "Era 100", "p20.96.0-79160") == 0
    assert default_buffer_depth("Apple Inc.", "AppleTV11,1", None) == 0


def test_home_accessory_is_recognised_as_apple_receiver() -> None:
    """HomeAccessory models (Apple HomeView) are Apple receivers but not Apple TVs."""
    info = MagicMock()
    info.decoded_properties = {"model": "HomeAccessory17,1"}
    manufacturer, model = get_model_info(info)
    assert (manufacturer, model) == ("Apple", "HomeView")
    assert is_apple_device(manufacturer, model)
    assert not is_apple_tv(manufacturer, model)
    assert is_homeview(manufacturer, model)
    assert not is_homepod(manufacturer, model)


_DACP_ID = "0123456789ABCDEF"
_ACCESSORY_ID = "2e388006-13ba-4041-9a67-25dd4a43d536"


def test_a_streaming_pairing_converts_to_pyatv_credentials() -> None:
    """The keys of a cliairplay pairing become the HAP credentials pyatv connects with."""
    controller_key = Ed25519PrivateKey.generate()
    controller_public = controller_key.public_key().public_bytes_raw()
    accessory_ltpk = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    airplay_credentials = (
        controller_key.private_bytes_raw() + controller_public + accessory_ltpk
    ).hex()

    converted = convert_hap_credentials(airplay_credentials, _DACP_ID, _ACCESSORY_ID)

    assert converted is not None
    credentials = parse_credentials(converted)
    assert credentials.type == AuthenticationType.HAP
    assert credentials.ltpk == accessory_ltpk
    # pyatv signs pair-verify with the key it builds from the ltsk
    signing_key = Ed25519PrivateKey.from_private_bytes(credentials.ltsk)
    assert signing_key.public_key().public_bytes_raw() == controller_public
    assert credentials.atv_id == _ACCESSORY_ID.encode()
    assert credentials.client_id == _DACP_ID.encode()


@pytest.mark.parametrize(
    ("airplay_credentials", "controller_id", "accessory_id"),
    [
        ("ab" * 95, _DACP_ID, _ACCESSORY_ID),
        ("ab" * 97, _DACP_ID, _ACCESSORY_ID),
        ("zz" * 96, _DACP_ID, _ACCESSORY_ID),
        ("ab" * 96, "", _ACCESSORY_ID),
        ("ab" * 96, _DACP_ID, ""),
    ],
    ids=["short", "long", "not-hex", "no-controller-id", "no-accessory-id"],
)
def test_malformed_streaming_credentials_convert_to_nothing(
    airplay_credentials: str, controller_id: str, accessory_id: str
) -> None:
    """Credentials that are not a cliairplay pairing give no pyatv credentials."""
    assert convert_hap_credentials(airplay_credentials, controller_id, accessory_id) is None


# The TXT keys of an Apple TV and its HomePod, idle and while senders play to the set
# (ids made up); gid, pgid, igl, gcgl and pgcgl change with a session.
_SET_ID = "3F2A9C1E-7B44-4D0E-9A61-2C8D5E7F1A30"
_SET_KEYS = {"psgid": _SET_ID, "psgsz": "2", "psgtp": "1", "pgm": "3", "gpn": "Study"}
_APPLE_TV_IDLE = {"gid": _SET_ID, "igl": "1", "gcgl": "1", "flags": "0x644", "pgmid": "0"}
_HOMEPOD_IDLE = {"gid": _SET_ID, "pgid": _SET_ID, "igl": "0", "flags": "0xa0c04", "pgmid": "1"}
_OUR_GROUP = "6D0A1F2B-3C4D-4E5F-8A9B-0C1D2E3F4A5B"
_APPLE_SENDER_GROUP = "9E8D7C6B-5A49-4382-9170-6F5E4D3C2B1A"


def _txt_record(service_type: str, properties: dict[str, str]) -> MagicMock:
    """Return a record of the given type that carries the given TXT keys."""
    return MagicMock(type=service_type, decoded_properties=properties)


@pytest.mark.parametrize(
    ("properties", "position"),
    [
        (_APPLE_TV_IDLE, 0),
        (_HOMEPOD_IDLE, 1),
        # our session to the HomePod
        ({**_HOMEPOD_IDLE, "gid": _OUR_GROUP, "pgid": _OUR_GROUP, "flags": "0x1a0c04"}, 1),
        # an Apple sender playing to the room
        (
            {**_APPLE_TV_IDLE, "gid": _APPLE_SENDER_GROUP, "pgid": _APPLE_SENDER_GROUP, "igl": "0"},
            0,
        ),
        ({**_HOMEPOD_IDLE, "gid": _APPLE_SENDER_GROUP, "pgid": _APPLE_SENDER_GROUP}, 1),
    ],
)
def test_the_set_of_a_device_stays_the_same_whoever_plays_to_it(
    properties: dict[str, str], position: int
) -> None:
    """The set is read from the keys that stay put, whatever session the devices are in."""
    record = _txt_record(AIRPLAY_DISCOVERY_TYPE, {**_SET_KEYS, **properties})

    assert parse_set_membership(record) == SetMembership(_SET_ID, position, 2, "Study")


@pytest.mark.parametrize(
    "record",
    [
        # an Apple TV without a set, and a speaker of another brand
        _txt_record(AIRPLAY_DISCOVERY_TYPE, {"flags": "0x644", "model": "AppleTV14,1"}),
        _txt_record(AIRPLAY_DISCOVERY_TYPE, {"gid": "AA:BB:CC:00:22:01", "manufacturer": "Sonos"}),
        # the RAOP record, the same keys under another type, a set of another kind
        _txt_record(RAOP_DISCOVERY_TYPE, {**_SET_KEYS, **_HOMEPOD_IDLE}),
        _txt_record(AIRPLAY_DISCOVERY_TYPE, {**_SET_KEYS, **_HOMEPOD_IDLE, "psgtp": "2"}),
        _txt_record(AIRPLAY_DISCOVERY_TYPE, {**_SET_KEYS, "pgmid": "x"}),
        None,
    ],
)
def test_a_device_outside_a_set_has_no_place_in_one(record: MagicMock | None) -> None:
    """Only an _airplay record with the keys of an Apple TV's set names a place in one."""
    assert parse_set_membership(record) is None


# The TXT keys of a stereo pair of HomePods without an Apple TV (ids made up): both carry
# the id of the pair, and while nobody plays to it the group id has its idle pair form.
_PAIR_ID = "7C1E5A20-3B4D-4F6A-9E8C-1D2F3A4B5C6D"
_PAIR_KEYS = {"tsid": _PAIR_ID, "gpn": "Loft", "igl": "1", "gcgl": "1"}


@pytest.mark.parametrize(
    ("group_id", "position"),
    [
        (f"{_PAIR_ID}+0+5A1B2C3D-0000-4000-8000-000000000001", 0),
        (f"{_PAIR_ID.lower()}+1+5A1B2C3D-0000-4000-8000-000000000002", 1),
        # settled, both HomePods read the same group id
        (f"{_PAIR_ID}+0+B3C4D5E6-0000-4000-8000-0000000000AA", 0),
        # a form a HomePod can show while its pair settles
        (f"{_PAIR_ID}+1", None),
        # while a sender plays to the pair, its group id is the one of that session
        (_OUR_GROUP, None),
        (f"{_OUR_GROUP}+5A1B2C3D-0000-4000-8000-000000000002", None),
        (f"{_OUR_GROUP}+1+5A1B2C3D-0000-4000-8000-000000000002", None),
        (None, None),
    ],
)
def test_a_homepod_of_a_pair_is_in_its_idle_pair_form_only_with_that_group_id(
    group_id: str | None, position: int | None
) -> None:
    """A pair is keyed on its id; the position only tells whether the group id has that form."""
    properties = dict(_PAIR_KEYS)
    if group_id is not None:
        properties["gid"] = group_id
    record = _txt_record(AIRPLAY_DISCOVERY_TYPE, properties)

    assert parse_set_membership(record) == SetMembership(
        _PAIR_ID, position, 2, "Loft", SetKind.STEREO_PAIR
    )


def test_a_homepod_of_a_pair_that_an_apple_tv_uses_belongs_to_its_set() -> None:
    """A HomePod in both a pair and the set of an Apple TV plays in the set of the Apple TV."""
    record = _txt_record(
        AIRPLAY_DISCOVERY_TYPE,
        {**_SET_KEYS, **_HOMEPOD_IDLE, "psgsz": "3", "tsid": _PAIR_ID},
    )

    assert parse_set_membership(record) == SetMembership(_SET_ID, 1, 3, "Study")


_TRACK = PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK, duration=180)
_RADIO = PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO)
_ALL_COMMANDS = [
    AirPlayRemoteCommand.PLAY,
    AirPlayRemoteCommand.PAUSE,
    AirPlayRemoteCommand.NEXT,
    AirPlayRemoteCommand.PREVIOUS,
    AirPlayRemoteCommand.SEEK,
    AirPlayRemoteCommand.SHUFFLE,
    AirPlayRemoteCommand.REPEAT,
]


def _queue(items: int = 3, *, is_dynamic: bool = False) -> PlayerQueue:
    """Return a queue that plays, holding the given number of items."""
    return PlayerQueue(
        queue_id="queue",
        active=True,
        display_name="Queue",
        available=True,
        items=items,
        is_dynamic=is_dynamic,
    )


@pytest.mark.parametrize(
    ("playing", "media", "commands"),
    [
        (_queue(), _TRACK, _ALL_COMMANDS),
        (None, None, _ALL_COMMANDS[:5]),
        (
            _queue(),
            PlayerMedia(uri="library://track/2", media_type=MediaType.TRACK),
            [command for command in _ALL_COMMANDS if command != AirPlayRemoteCommand.SEEK],
        ),
        (
            _queue(items=1),
            _TRACK,
            [
                AirPlayRemoteCommand.PLAY,
                AirPlayRemoteCommand.PAUSE,
                AirPlayRemoteCommand.SEEK,
                AirPlayRemoteCommand.SHUFFLE,
                AirPlayRemoteCommand.REPEAT,
            ],
        ),
        (
            _queue(),
            _RADIO,
            [
                AirPlayRemoteCommand.PLAY,
                AirPlayRemoteCommand.STOP,
                AirPlayRemoteCommand.NEXT,
                AirPlayRemoteCommand.PREVIOUS,
            ],
        ),
        (_queue(items=1), _RADIO, [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.STOP]),
        (
            _queue(),
            PlayerMedia(uri="spotify_connect://source", media_type=MediaType.AUDIO_SOURCE),
            _ALL_COMMANDS[:4],
        ),
        (_queue(is_dynamic=True), _TRACK, _ALL_COMMANDS[:5]),
    ],
    ids=[
        "queue",
        "nothing_known",
        "track_of_unknown_length",
        "single_track",
        "radio_stations",
        "single_radio_station",
        "audio_source",
        "dynamic_queue",
    ],
)
def test_a_queue_offers_what_it_can_do(
    playing: PlayerQueue | None, media: PlayerMedia | None, commands: list[AirPlayRemoteCommand]
) -> None:
    """
    A queue offers next and previous with more than one item, and seek within a known length.

    Shuffle and repeat are left out for a stream without an end and for a queue that orders
    itself, and radio stops.
    """
    assert supported_remote_commands(playing, media) == commands


def test_a_receiver_that_keeps_its_first_list_gets_next_and_previous() -> None:
    """A receiver that keeps the first list of its session gets them also for a single item."""
    assert supported_remote_commands(_queue(items=1), _RADIO, keeps_first_list=True) == [
        AirPlayRemoteCommand.PLAY,
        AirPlayRemoteCommand.STOP,
        AirPlayRemoteCommand.NEXT,
        AirPlayRemoteCommand.PREVIOUS,
    ]


@pytest.mark.parametrize(
    ("source", "media", "commands"),
    [
        (
            PlayerSource(id="input", name="Turntable"),
            None,
            [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.STOP],
        ),
        (
            PlayerSource(id="input", name="TV", passive=True),
            None,
            [AirPlayRemoteCommand.STOP],
        ),
        (
            PlayerSource(
                id="app",
                name="App",
                can_play_pause=True,
                can_seek=True,
                can_next_previous=True,
                can_shuffle=True,
                can_repeat=True,
            ),
            _TRACK,
            _ALL_COMMANDS,
        ),
        (
            PlayerSource(id="app", name="App", passive=True, can_play_pause=True),
            _RADIO,
            [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.STOP],
        ),
    ],
    ids=["live_input", "passive_input", "app_that_does_everything", "radio_in_an_app"],
)
def test_a_source_offers_what_it_supports(
    source: PlayerSource, media: PlayerMedia | None, commands: list[AirPlayRemoteCommand]
) -> None:
    """A source offers only what it can do, and stop where it cannot be paused."""
    assert supported_remote_commands(source, media) == commands
