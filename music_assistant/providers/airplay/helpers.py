"""Various helpers/utilities for the AirPlay provider."""

from __future__ import annotations

import logging
import math
import os
import platform
import plistlib
import re
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, ClientTimeout
from music_assistant_models.enums import ContentType, MediaType, RepeatMode
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerSource

from music_assistant.constants import CONF_SYNC_ADJUST
from music_assistant.helpers.process import check_output
from music_assistant.helpers.util import format_ip_for_url, is_valid_mac_address

from .constants import (
    AIRPLAY_AAC_BIT_RATE,
    AIRPLAY_AAC_FORMAT,
    AIRPLAY_BUFFER_DEPTH_DEFAULTS,
    AIRPLAY_DISCOVERY_TYPE,
    AIRPLAY_VOLUME_DB_PER_POINT,
    AirPlayRemoteCommand,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import PlayerConfig
    from music_assistant_models.player import PlayerMedia
    from music_assistant_models.player_queue import PlayerQueue
    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant.helpers.timeline_clock import TimelineClock
    from music_assistant.mass import MusicAssistant

_LOGGER = logging.getLogger(__name__)
_COMPANION_PAIRING_DISABLED = 0x04
_COMPANION_PAIRING_WITH_PIN = 0x4000
# Bound the binary's `--check` probe. It normally answers instantly, but the first
# execution of a freshly-fetched binary can stall (e.g. macOS Gatekeeper verification
# of an unsigned download), and a wedged binary would otherwise block provider load or
# a stream start indefinitely.
_CLI_BINARY_CHECK_TIMEOUT = 15.0
# Bound the /info probe: it runs in the discovery path, and a receiver
# that is slow to answer must not hold up player registration.
_INFO_PROBE_TIMEOUT = 5.0
# Samsung receivers read an AirPlay volume as linear amplitude: their level 0 is the
# amplitude of -30 dB, the bottom of the AirPlay scale, and their level 100 that of 0 dB.
_SAMSUNG_MIN_AMPLITUDE = 10 ** (-30 / 20)
_PCM_SAMPLE_SIZES: dict[ContentType, int] = {
    ContentType.PCM_S16LE: 2,
    ContentType.PCM_S24LE: 3,
    ContentType.PCM_S32LE: 4,
    ContentType.PCM_F32LE: 4,
}


def cli_clock_time(clock: TimelineClock) -> float:
    """
    Return now on the cliairplay timeline, in unix-epoch seconds.

    :param clock: The timeline clock of the server.
    """
    return (clock.now_ns() + clock.unix_offset_ns) / 1e9


def cli_clock_args(clock: TimelineClock) -> list[str]:
    """
    Return the cliairplay arguments that put a process on the cliairplay timeline.

    Every cliairplay process gets them, so the whole group plays on the timeline clock of
    the server and host clock slews and steps move nothing. A process keeps the rate it
    was started with.

    :param clock: The timeline clock of the server.
    """
    return [
        "--clock-offset-ns",
        str(clock.offset_ns + clock.unix_offset_ns),
        "--clock-rate-ppb",
        str(clock.rate_ppb),
    ]


def get_sync_offset_ms(config: PlayerConfig) -> int:
    """
    Return how much later than the group an AirPlay player is commanded to play, in ms.

    The sync adjust setting is the extra latency of the device's audio chain, so a
    positive setting makes the player play earlier and returns a negative offset.

    :param config: The config of the AirPlay player.
    """
    sync_adjust = config.get_value(CONF_SYNC_ADJUST, 0)
    return -sync_adjust if isinstance(sync_adjust, int) else 0


def convert_airplay_volume(value: float) -> int:
    """Remap AirPlay dB volume (-30..0) to 0..100 scale."""
    airplay_min = -30.0
    airplay_max = 0.0
    value = max(airplay_min, min(airplay_max, value))
    portion = (value - airplay_min) * 100.0 / (airplay_max - airplay_min)
    return max(0, min(100, round(portion)))


def samsung_level_to_airplay_volume(level: int) -> float:
    """
    Return the AirPlay volume (dB) that a Samsung receiver plays at the given level.

    :param level: The level of the device, 0 to 100.
    """
    portion = max(0, min(100, level)) / 100
    return 20 * math.log10(_SAMSUNG_MIN_AMPLITUDE + portion * (1 - _SAMSUNG_MIN_AMPLITUDE))


def airplay_volume_to_samsung_level(value: float) -> int:
    """
    Return the level (0 to 100) a Samsung receiver is at for the given AirPlay volume.

    :param value: The AirPlay volume in dB.
    """
    portion = (10 ** (value / 20) - _SAMSUNG_MIN_AMPLITUDE) / (1 - _SAMSUNG_MIN_AMPLITUDE)
    return max(0, min(100, round(portion * 100)))


def get_model_info(info: AsyncServiceInfo) -> tuple[str, str]:  # noqa: PLR0911, C901
    """Return Manufacturer and Model name from mdns info."""
    manufacturer = info.decoded_properties.get("manufacturer")
    model = info.decoded_properties.get("model")
    if manufacturer and model:
        return (manufacturer, model)
    # try parse from am property
    if am_property := info.decoded_properties.get("am"):
        model = am_property

    if not model:
        model = "Unknown"

    # parse apple model names
    if model == "AudioAccessory6,1":
        return ("Apple", "HomePod 2")
    if model in ("AudioAccessory5,1", "AudioAccessorySingle5,1"):
        return ("Apple", "HomePod Mini")
    if model == "AppleTV1,1":
        return ("Apple", "Apple TV Gen1")
    if model == "AppleTV2,1":
        return ("Apple", "Apple TV Gen2")
    if model in ("AppleTV3,1", "AppleTV3,2"):
        return ("Apple", "Apple TV Gen3")
    if model == "AppleTV5,3":
        return ("Apple", "Apple TV Gen4")
    if model == "AppleTV6,2":
        return ("Apple", "Apple TV 4K")
    if model == "AppleTV11,1":
        return ("Apple", "Apple TV 4K Gen2")
    if model == "AppleTV14,1":
        return ("Apple", "Apple TV 4K Gen3")
    if model.startswith("HomeAccessory"):
        return ("Apple", "HomeView")
    if model == "UPL-AMP":
        return ("Ubiquiti Inc.", "UPL-AMP")
    if "AirPort" in model:
        return ("Apple", "AirPort Express")
    if "AudioAccessory" in model:
        return ("Apple", "HomePod")
    if "AppleTV" in model:
        model = "Apple TV"
        manufacturer = "Apple"
    # Detect Mac devices (Mac mini, MacBook, iMac, etc.)
    # Model identifiers like: Mac16,11, MacBookPro18,3, iMac21,1
    if model.startswith(("Mac", "iMac")):
        # Parse Mac model to friendly name
        if model.startswith("MacBookPro"):
            return ("Apple", f"MacBook Pro ({model})")
        if model.startswith("MacBookAir"):
            return ("Apple", f"MacBook Air ({model})")
        if model.startswith("MacBook"):
            return ("Apple", f"MacBook ({model})")
        if model.startswith("iMac"):
            return ("Apple", f"iMac ({model})")
        if model.startswith("Macmini"):
            return ("Apple", f"Mac mini ({model})")
        if model.startswith("MacPro"):
            return ("Apple", f"Mac Pro ({model})")
        if model.startswith("MacStudio"):
            return ("Apple", f"Mac Studio ({model})")
        # Generic Mac device (e.g. Mac16,11 for Mac mini M4)
        return ("Apple", f"Mac ({model})")

    return (manufacturer or "AirPlay", model)


def parse_airplay_features(features_value: str | None) -> int:
    """Return an AirPlay features bitmask, or zero for an invalid value."""
    if not features_value:
        return 0
    try:
        parts = features_value.split(",")
        features = int(parts[0], 16)
        if len(parts) > 1:
            features |= int(parts[1], 16) << 32
    except TypeError, ValueError:
        return 0
    return features


def supports_airplay2(features_value: str | None) -> bool:
    """
    Check if a device advertises AirPlay 2 support in its features bitmask.

    :param features_value: Raw features value from the mDNS TXT records
        (``features`` on the _airplay service or ``ft`` on the _raop service),
        formatted as ``0xLOW`` or ``0xLOW,0xHIGH``.
    """
    features = parse_airplay_features(features_value)
    # SupportsUnifiedMediaControl (bit 38) / SupportsCoreUtilsPairingAndEncryption
    # (bit 48): either one means the device speaks AirPlay 2. This mirrors the
    # test the cliairplay binary uses for its automatic route selection.
    return bool((features >> 38) & 1 or (features >> 48) & 1)


def is_apple_device(manufacturer: str, model: str) -> bool:
    """
    Check if a device is a (standalone) Apple device with native AirPlay support.

    Apple devices (HomePod, HomeView, Apple TV) have native AirPlay support
    and a control plane of their own, so their AirPlay protocol is the native one.
    We don't include MacBooks etc. here as they are not standalone devices
    and may also be used for other protocols.
    """
    return manufacturer.lower().startswith("apple") and (
        any(name in model.lower() for name in ("homepod", "homeview", "apple tv"))
    )


def is_macos_device(manufacturer: str, model: str) -> bool:
    """Return whether an AirPlay device identifies as a Mac."""
    return manufacturer.lower().startswith("apple") and model.lower().startswith(("mac", "imac"))


def is_apple_tv(manufacturer: str, model: str) -> bool:
    """
    Check if a device identifies as an Apple TV (and not a HomePod).

    Only Apple TVs run the tvOS dashboard app, so this narrows :func:`is_apple_device`
    to the Apple TV family. The model strings come from :func:`get_model_info`
    (e.g. "Apple TV 4K", "Apple TV Gen4").
    """
    return manufacturer.lower().startswith("apple") and "apple tv" in model.lower()


def is_homepod(manufacturer: str, model: str) -> bool:
    """Check if a device identifies as a HomePod."""
    return manufacturer.lower().startswith("apple") and "homepod" in model.lower()


def is_homeview(manufacturer: str, model: str) -> bool:
    """Check if a device identifies as a HomeView."""
    return manufacturer.lower().startswith("apple") and "homeview" in model.lower()


def is_samsung(manufacturer: str) -> bool:
    """Check if a device identifies as a Samsung receiver."""
    return manufacturer.lower().startswith("samsung")


def level_to_stored_volume(manufacturer: str, level: int) -> float:
    """
    Return the value to store for a level of a receiver, on the even AirPlay scale.

    :param manufacturer: Device manufacturer from discovery.
    :param level: The level of the receiver, 0 to 100.
    """
    if is_samsung(manufacturer):
        # two decimals, as whole points are too coarse to give every level back
        return round(100 + samsung_level_to_airplay_volume(level) / AIRPLAY_VOLUME_DB_PER_POINT, 2)
    return level


def stored_volume_to_level(manufacturer: str, stored_volume: float) -> int:
    """
    Return the level (0 to 100) of a receiver for a value stored on the even AirPlay scale.

    :param manufacturer: Device manufacturer from discovery.
    :param stored_volume: The stored value.
    """
    if is_samsung(manufacturer):
        return airplay_volume_to_samsung_level((stored_volume - 100) * AIRPLAY_VOLUME_DB_PER_POINT)
    return int(stored_volume)


def default_hires_enabled(manufacturer: str, model: str) -> bool:
    """
    Return whether 24-bit playback should be enabled by default for a device.

    :param manufacturer: Device manufacturer from discovery.
    :param model: Device model from discovery.
    """
    # HomePods are WiFi-only receivers on the realtime (UDP) stream, whose
    # 24-bit audio packets regularly exceed the network MTU; on a lossy WiFi
    # link that surfaces as intermittent crackling, so they default to 16-bit.
    return not is_homepod(manufacturer, model)


def default_buffer_depth(manufacturer: str, model: str, fv: str | None) -> int:
    """
    Return the default receiver buffer depth in ms for a device, 0 for automatic.

    :param manufacturer: Device manufacturer from discovery.
    :param model: Device model from discovery.
    :param fv: The device's _airplay fv (firmware) TXT record, when known.
    """
    for manufacturer_match, model_match, fv_match, depth_ms in AIRPLAY_BUFFER_DEPTH_DEFAULTS:
        # fnmatchcase with both sides lowered: plain fnmatch only normalizes
        # case on case-insensitive platforms, so a capitalized table row would
        # match on macOS and silently fail on Linux.
        if (
            fnmatchcase(manufacturer.lower(), manufacturer_match.lower())
            and fnmatchcase(model.lower(), model_match.lower())
            and fnmatchcase((fv or "").lower(), fv_match.lower())
        ):
            return depth_ms
    return 0


def get_decoded_property(discovery_info: AsyncServiceInfo, key: str) -> str | None:
    """
    Return an mDNS TXT property value by case-insensitive key.

    TXT record keys are case-insensitive (RFC 6763) and zeroconf preserves the
    casing as advertised on the wire, which differs per device (e.g. Companion
    services advertise ``rpFl``, MRP services ``SystemBuildVersion``).

    :param discovery_info: The mDNS service info to read the property from.
    :param key: The TXT record key to look up (any casing).
    """
    decoded_properties = discovery_info.decoded_properties
    if (value := decoded_properties.get(key)) is not None:
        return value
    folded_key = key.casefold()
    for prop_key, prop_value in decoded_properties.items():
        if prop_key.casefold() == folded_key:
            return prop_value
    return None


class SetKind(StrEnum):
    """The kind of set of AirPlay devices that plays as one player."""

    # an Apple TV with one HomePod or a stereo pair of them as its speakers
    HOME_THEATER = "home_theater"
    # a stereo pair of HomePods without an Apple TV
    STEREO_PAIR = "stereo_pair"


@dataclass(frozen=True)
class SetMembership:
    """The place of an AirPlay device in a set of devices that plays as one player."""

    # id of the set, shared by all of its devices
    set_id: str
    # 0 for the device that carries the set, above 0 for one of its speakers. A record of a
    # stereo pair tells no role: there it is the digit of the idle pair form of its group id,
    # None while a sender plays to the pair
    position: int | None
    # number of devices in the set, the one that carries it included
    size: int
    # name of the room the set is in
    name: str | None
    kind: SetKind = SetKind.HOME_THEATER


def parse_set_membership(discovery_info: AsyncServiceInfo | None) -> SetMembership | None:
    """
    Return the place of a device in a set of devices that plays as one player, None outside one.

    That is the home theater set of an Apple TV, read from the keys that stay the same while
    any sender plays to it, or a stereo pair of HomePods. A HomePod in both belongs to the
    set of its Apple TV.

    :param discovery_info: The _airplay._tcp record of the device.
    """
    if discovery_info is None or discovery_info.type != AIRPLAY_DISCOVERY_TYPE:
        return None
    set_id = get_decoded_property(discovery_info, "psgid")
    if not set_id or get_decoded_property(discovery_info, "psgtp") != "1":
        return _parse_stereo_pair(discovery_info)
    try:
        position = int(get_decoded_property(discovery_info, "pgmid") or "")
    except ValueError:
        return None
    try:
        size = int(get_decoded_property(discovery_info, "psgsz") or 0)
    except ValueError:
        size = 0
    return SetMembership(
        set_id=set_id.upper(),
        position=position,
        size=size,
        name=get_decoded_property(discovery_info, "gpn") or None,
    )


def supports_companion_pairing(discovery_info: AsyncServiceInfo | None) -> bool:
    """Return whether a Companion service supports PIN pairing."""
    if discovery_info is None:
        return False
    raw_flags = get_decoded_property(discovery_info, "rpFl")
    if raw_flags is None:
        return False
    try:
        flags = int(raw_flags, 16)
    except TypeError, ValueError:
        return False
    return bool(flags & _COMPANION_PAIRING_WITH_PIN) and not bool(
        flags & _COMPANION_PAIRING_DISABLED
    )


def supports_mrp_tunnel(discovery_info: AsyncServiceInfo | None) -> bool:
    """Return whether an AirPlay service advertises tunneled MRP control."""
    if discovery_info is None:
        return False
    features = parse_airplay_features(
        discovery_info.decoded_properties.get("features")
        or discovery_info.decoded_properties.get("ft")
    )
    return bool((features >> 58) & 1)


def supports_transient_mrp(discovery_info: AsyncServiceInfo | None) -> bool:
    """Return whether an AirPlay MRP tunnel supports transient authentication."""
    if not supports_mrp_tunnel(discovery_info):
        return False
    assert discovery_info is not None
    features = parse_airplay_features(
        discovery_info.decoded_properties.get("features")
        or discovery_info.decoded_properties.get("ft")
    )
    return bool((features >> 43) & 1 or (features >> 48) & 1)


def supports_mrp_service(discovery_info: AsyncServiceInfo | None) -> bool:
    """Return whether a native MRP service is usable."""
    if discovery_info is None or discovery_info.port is None:
        return False
    build = get_decoded_property(discovery_info, "SystemBuildVersion") or ""
    match = re.match(r"^(\d+)[A-Z]", build)
    return match is None or int(match.group(1)) < 19


def convert_hap_credentials(
    airplay_credentials: str, controller_id: str, accessory_id: str
) -> str | None:
    """
    Return the credentials of a cliairplay streaming pairing in pyatv's HAP format.

    :param airplay_credentials: The credentials cliairplay's pair-setup produced: 192 hex
        characters holding the controller's Ed25519 key (seed, then public key) followed
        by the accessory's long-term public key.
    :param controller_id: The identifier the controller paired with (the DACP id).
    :param accessory_id: The HAP pairing identifier of the accessory.
    :return: The ``ltpk:ltsk:atv_id:client_id`` string pyatv connects with, None for
        malformed input.
    """
    try:
        raw = bytes.fromhex(airplay_credentials)
    except ValueError:
        return None
    if len(raw) != 96 or not controller_id or not accessory_id:
        return None
    return ":".join(
        part.hex() for part in (raw[64:], raw[:32], accessory_id.encode(), controller_id.encode())
    )


@dataclass(frozen=True)
class ReceiverInfo:
    """What an AirPlay receiver says about itself in its /info response."""

    # the device id it answers with, None when it does not say who it is
    device_id: str | None = None
    # the audio formats it advertises, as a bitmask; zero when it publishes no format tables
    audio_formats: int = 0
    # whether it lists AAC for its buffered stream, the only one that carries it
    lists_aac: bool = False


async def probe_receiver_info(mass: MusicAssistant, host: str, port: int) -> ReceiverInfo:
    """
    Return what the AirPlay receiver at an address says about itself.

    The device id is None when the receiver does not say who it is: it does not answer,
    refuses (as Apple devices do), answers with no valid plist or names no valid device id.

    :param mass: The MusicAssistant instance.
    :param host: Address of the receiver.
    :param port: Port of the receiver's _airplay._tcp service.
    """
    # The /info response is served unauthenticated, so this needs no pairing or credentials.
    url = f"http://{format_ip_for_url(host)}:{port}/info"
    try:
        async with mass.http_session.get(
            url, timeout=ClientTimeout(total=_INFO_PROBE_TIMEOUT)
        ) as resp:
            if resp.status != 200:
                return ReceiverInfo()
            info = plistlib.loads(await resp.read())
    except ClientError, TimeoutError, plistlib.InvalidFileException, ValueError:
        return ReceiverInfo()
    if not isinstance(info, dict):
        return ReceiverInfo()
    # the same id the device advertises as deviceid in its _airplay._tcp record
    device_id = info.get("deviceID")
    buffered_formats = _parse_format_table(info, "bufferStream")
    return ReceiverInfo(
        device_id=device_id
        if isinstance(device_id, str) and is_valid_mac_address(device_id)
        else None,
        audio_formats=_parse_format_table(info, "audioStream") | buffered_formats,
        lists_aac=bool(buffered_formats & AIRPLAY_AAC_FORMAT),
    )


async def get_cli_binary() -> str:
    """
    Find the cliairplay binary for the current platform.

    :raises RuntimeError: If the binary cannot be found.
    """
    system = platform.system()
    architecture = platform.machine()
    binary_name = _get_cli_binary_name(system, architecture)
    if binary_name is None:
        msg = f"Unsupported cliairplay platform: {system.lower()}/{architecture.lower()}"
        raise RuntimeError(msg)
    base_path = os.path.join(os.path.dirname(__file__), "bin")
    binary_path = os.path.join(base_path, binary_name)

    try:
        returncode, output = await check_output(
            binary_path, "--check", timeout=_CLI_BINARY_CHECK_TIMEOUT
        )
        output_str = output.strip().decode()
        if returncode == 0 and "cliairplay" in output_str and "check" in output_str:
            return binary_path
    except TimeoutError:
        msg = (
            f"{binary_name} did not respond to --check within "
            f"{_CLI_BINARY_CHECK_TIMEOUT:.0f}s (first-run verification or a wedged binary)"
        )
        raise RuntimeError(msg) from None
    except OSError:
        pass

    msg = f"Unable to locate {binary_name} for {system.lower()}/{architecture.lower()}"
    raise RuntimeError(msg)


def get_protocol_id(device_id: str) -> str:
    """
    Return the protocol id of an AirPlay device.

    :param device_id: The deviceid of its _airplay record, or the MAC address its RAOP
        instance name starts with.
    """
    return f"ap{device_id.replace(':', '').lower()}"


def is_airplay_record_of(discovery_info: AsyncServiceInfo, protocol_id: str) -> bool:
    """
    Return whether an _airplay record is advertised by the device with this protocol id.

    :param discovery_info: The _airplay record.
    :param protocol_id: The protocol id of the device.
    """
    device_id = discovery_info.decoded_properties.get("deviceid")
    return device_id is not None and get_protocol_id(device_id) == protocol_id


def player_id_to_mac_address(player_id: str) -> str:
    """Convert a player_id to a MAC address-like string."""
    # the player_id is the mac address prefixed with "ap"
    hex_str = player_id.replace("ap", "").upper()
    return ":".join(hex_str[i : i + 2] for i in range(0, 12, 2))


def generate_active_remote_id(mac_address: str) -> str:
    """
    Generate an Active-Remote ID for DACP communication.

    The Active-Remote ID is used to match DACP callbacks from devices to the
    correct stream. This function generates a consistent ID based on the
    player_id (=macaddress, =device id), converted to uint32).

    :return: Active-Remote ID as decimal string.
    """
    # Convert MAC address format to uint32
    # Remove colons: "AA:BB:CC:DD:EE:FF" -> "AABBCCDDEEFF"
    hex_str = mac_address.replace(":", "").upper()
    # Parse as uint64 and truncate to uint32 (lower 32 bits)
    device_id_u64 = int(hex_str, 16)
    device_id_u32 = device_id_u64 & 0xFFFFFFFF
    return str(device_id_u32)


def serialize_txt_records(discovery_info: AsyncServiceInfo) -> str:
    """
    Serialize mDNS TXT records for cliairplay's --txt argument.

    The binary receives the full _airplay._tcp TXT as a single
    space-separated "key=value key=value ..." argument and uses it for
    automatic route selection (RAOP vs AirPlay 2, native vs RAOP-compat,
    PTP vs NTP). Pairs containing whitespace are skipped as the binary
    splits the blob on spaces.

    :param discovery_info: The _airplay._tcp discovery info of the device.
    """
    pairs: list[str] = []
    for key, value in discovery_info.decoded_properties.items():
        if value is None:
            continue
        if any(char.isspace() for char in key) or any(char.isspace() for char in value):
            continue
        pairs.append(f"{key}={value}")
    return " ".join(pairs)


def cli_frame_size(pcm_format: AudioFormat) -> int:
    """
    Return the size in bytes of one frame of the PCM the cliairplay binary is fed.

    :param pcm_format: The PCM format fed to the binary's stdin.
    """
    # at 24-bit the binary is fed s32le, so the size follows the content type, not the bit depth
    sample_size = _PCM_SAMPLE_SIZES.get(pcm_format.content_type, pcm_format.bit_depth // 8)
    return sample_size * pcm_format.channels


def get_final_output_format(audio_format: AudioFormat, codec: ContentType) -> AudioFormat:
    """
    Return the format the cliairplay binary sends to the receiver.

    :param audio_format: The PCM format fed to the binary's stdin.
    :param codec: The codec the binary encodes it in, ALAC or AAC.
    """
    return AudioFormat(
        content_type=codec,
        sample_rate=audio_format.sample_rate,
        bit_depth=audio_format.bit_depth,
        channels=audio_format.channels,
        bit_rate=AIRPLAY_AAC_BIT_RATE if codec == ContentType.AAC else None,
    )


@dataclass(frozen=True)
class RemoteControls:
    """The controls a receiver offers for what plays."""

    commands: list[AirPlayRemoteCommand]
    # the state its shuffle and repeat buttons show
    shuffle_enabled: bool = False
    repeat_mode: RepeatMode = RepeatMode.OFF


def supported_remote_commands(
    playing: PlayerQueue | PlayerSource | None,
    media: PlayerMedia | None,
    *,
    keeps_first_list: bool = False,
) -> list[AirPlayRemoteCommand]:
    """
    Return the commands a receiver can offer for what plays.

    A queue offers next and previous when it holds more than one item, or always to a receiver
    that keeps its first list; seek only within an item with a known length; and shuffle and
    repeat unless it plays radio or an audio source or orders itself (a dynamic queue). A
    source offers what it supports. Where what plays cannot be paused, stop takes the place of
    pause: a receiver shows one of the two.

    :param playing: The queue that plays, else the source that plays; None when that is not
        known, which offers what a queue does, without shuffle and repeat.
    :param media: The media that plays.
    :param keeps_first_list: Whether the receiver shows the commands of the first list it gets
        for its whole session, also for what plays later in it (an Apple TV's own Now Playing
        panel).
    """
    # radio has nothing to resume where it was paused
    radio = media is not None and media.media_type == MediaType.RADIO
    if not isinstance(playing, PlayerSource):
        commands = [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP if radio else AirPlayRemoteCommand.PAUSE,
        ]
        if playing is None or playing.items > 1 or keeps_first_list:
            commands += [AirPlayRemoteCommand.NEXT, AirPlayRemoteCommand.PREVIOUS]
        if media is None or media.duration:
            commands.append(AirPlayRemoteCommand.SEEK)
        # a stream without an end, or a queue that orders itself, has no order to change
        endless = media is not None and media.media_type in (
            MediaType.RADIO,
            MediaType.AUDIO_SOURCE,
        )
        if playing is not None and not playing.is_dynamic and not endless:
            commands += [AirPlayRemoteCommand.SHUFFLE, AirPlayRemoteCommand.REPEAT]
        return commands
    can_pause = playing.can_play_pause and not radio
    supported = {
        # a stopped player starts a source that cannot pause again, unless only its device can
        AirPlayRemoteCommand.PLAY: playing.can_play_pause or not playing.passive,
        AirPlayRemoteCommand.PAUSE: can_pause,
        AirPlayRemoteCommand.STOP: not can_pause,
        AirPlayRemoteCommand.NEXT: playing.can_next_previous,
        AirPlayRemoteCommand.PREVIOUS: playing.can_next_previous,
        AirPlayRemoteCommand.SEEK: playing.can_seek,
        AirPlayRemoteCommand.SHUFFLE: playing.can_shuffle,
        AirPlayRemoteCommand.REPEAT: playing.can_repeat,
    }
    return [command for command, is_supported in supported.items() if is_supported]


def _parse_format_table(info: dict[str, Any], stream: str) -> int:
    """
    Return the audio formats a receiver's /info response lists for a stream, as a bitmask.

    :param info: The parsed /info response.
    :param stream: The stream: audioStream (realtime) or bufferStream (buffered).
    """
    # Each stream advertises its formats either as a list of bit indices in
    # supportedAudioFormatsExtended, or as a plain mask in the older
    # supportedFormats. A device can use a different shape per stream.
    extended = info.get("supportedAudioFormatsExtended")
    legacy = info.get("supportedFormats")
    formats = 0
    if isinstance(extended, dict) and isinstance(bits := extended.get(stream), list):
        for bit in bits:
            if isinstance(bit, int) and 0 <= bit < 64:
                formats |= 1 << bit
    elif isinstance(legacy, dict) and isinstance(mask := legacy.get(stream), int):
        formats = mask
    return formats


def _get_cli_binary_name(system: str, machine: str) -> str | None:
    """Return the cliairplay release asset name for a platform."""
    normalized_system = system.lower().replace("darwin", "macos")
    normalized_machine = machine.lower()

    if normalized_machine in ("amd64", "x86_64"):
        architecture = "x86_64"
    elif normalized_machine in ("aarch64", "arm64"):
        architecture = "arm64" if normalized_system == "macos" else "aarch64"
    else:
        return None
    if normalized_system not in ("linux", "macos"):
        return None
    return f"cliairplay-{normalized_system}-{architecture}"


def _parse_stereo_pair(discovery_info: AsyncServiceInfo) -> SetMembership | None:
    """
    Return the membership of a HomePod in a stereo pair, None outside one.

    Both speakers carry the id of the pair. While nobody plays to the pair, the group id has
    its idle pair form ``<pair id>+<digit>+<id>``, which tells no role: both HomePods of a
    settled pair read the same one. The position only tells whether the record is in that form.

    :param discovery_info: The _airplay._tcp record of the device.
    """
    if not (pair_id := get_decoded_property(discovery_info, "tsid")):
        return None
    pair_id = pair_id.upper()
    group_id = (get_decoded_property(discovery_info, "gid") or "").upper().split("+")
    position = (
        int(group_id[1])
        if len(group_id) == 3 and group_id[0] == pair_id and group_id[1].isdigit()
        else None
    )
    return SetMembership(
        set_id=pair_id,
        position=position,
        size=2,
        name=get_decoded_property(discovery_info, "gpn") or None,
        kind=SetKind.STEREO_PAIR,
    )
