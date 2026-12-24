"""Collects the personal data of an install that its diagnostics may not hold."""

from __future__ import annotations

import ipaddress
import re
from collections import defaultdict
from itertools import chain
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote, urlparse

from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    CONF_CORE,
    CONF_PLAYER_PROTOCOLS,
    CONF_PLAYERS,
    CONF_PROVIDERS,
    CONF_STORAGE_SHARES,
)
from music_assistant.helpers.diagnostics import PersonalData, get_placeholder
from music_assistant.helpers.json import JSON_DECODE_EXCEPTIONS, json_loads

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol

# names that say nothing about a user, and that logged texts and placeholders are full of
GENERIC_NAMES: Final = frozenset(
    {
        "account",
        "admin",
        "administrator",
        "album",
        "all",
        "app",
        "artist",
        "audio",
        "default",
        "device",
        "entity",
        "group",
        "guest",
        "hass",
        "home",
        "home assistant",
        "homeassistant",
        "host",
        "library",
        "local",
        "localhost",
        "mac",
        "main",
        "mass",
        "media",
        "music",
        "music assistant",
        "music-assistant",
        "music_assistant",
        "musicassistant",
        "none",
        "path",
        "player",
        "playlist",
        "podcast",
        "provider",
        "public",
        "queue",
        "radio",
        "root",
        "server",
        "share",
        "speaker",
        "stream",
        "supervisor",
        "system",
        "test",
        "track",
        "tv",
        "unknown",
        "user",
        "web",
    }
)
# the settings whose value is private, by how their key ends: the ones that grant access, and
# the ones that name an account or a place
SECRET_KEY_PATTERN: Final = re.compile(
    r"(?:password|passphrase|secret|token|cookies?|credentials?|key|auth|authorization|"
    r"identity|(?:^|_)(?:pin|code))$",
    re.IGNORECASE,
)
ACCOUNT_KEY_PATTERN: Final = re.compile(
    r"(?:account|user|username|email|mail|email_address|login|name|share|folder|host|server|"
    r"url|city|(?:^|_)id)$",
    re.IGNORECASE,
)
MIN_NAME_LENGTH: Final = 2
MIN_ACCOUNT_LENGTH: Final = 3
MIN_SECRET_LENGTH: Final = 4
# a host name with a dot, such as "music.example.net"; its last part never starts with a digit,
# as that of a version does
HOST_NAME_PATTERN: Final = re.compile(
    r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z][a-z0-9-]*", re.IGNORECASE
)
# the URLs that hold a server, unlike the URI of a media item, as in "library://playlist/1"
NETWORK_URL_PATTERN: Final = re.compile(
    r"(?:https?|wss?|socks\w*|tcp|udp|rtsp|rtmps?|mqtts?|smb|cifs|nfs|afp|s?ftps?|webdavs?)://",
    re.IGNORECASE,
)
ENTITY_ID_PATTERN: Final = re.compile(r"([a-z_]+)\.([a-z0-9_]+)")
# the account or server in the default name of a provider, as in "Spotify [account]"
PROVIDER_ACCOUNT_PATTERN: Final = re.compile(r".*\[(.+)\]")
# the players, the entities that control them and the users that come and go in a log; a rotated
# log can hold the removal of one without its arrival
LOGGED_NAME_PATTERN: Final = re.compile(
    r"\] (?:(?:(?:Player \(type \w+\) added|PlayerControl registered): [^/\r\n]+/|"
    r"Player(?:Control)? removed: )(?P<player>[^\r\n]+?)(?: \((?P<entity>\w+\.\w+)\))?|"
    r"(?:WebSocket client authenticated as|Ingress user authenticated:) (?P<user>[^\r\n]+)|"
    r"User (?P<display_name>[^\r\n]+) requested playback\.)$",
    re.MULTILINE,
)


async def get_personal_data(mass: MusicAssistant, log: str = "") -> PersonalData:
    """
    Return the names, folders and secrets of this install.

    These are the names of players, users and providers, the servers and folders in use, and
    the passwords, tokens and accounts the providers were set up with.

    :param mass: The MusicAssistant instance.
    :param log: A log of this install, to also return the names it holds of players and users
        that are gone since.
    """
    logged_names: dict[str, set[str]] = defaultdict(set)
    for match in LOGGED_NAME_PATTERN.finditer(log):
        for kind, name in match.groupdict().items():
            if name:
                logged_names[kind].add(name)
    names: dict[str, str] = {}
    folders: set[str] = set()
    secret_values: dict[str, str] = {}
    _add_entities(mass, names, logged_names["entity"])
    _add_settings(mass, names, folders, secret_values)
    for location in mass.storage.get_locations():
        if location.managed:
            _add_folder(folders, location.path)
        if location.share and location.share.startswith("/"):
            _add_folder(folders, location.share)
        else:
            _add_account(names, "share", location.share)
            if location.share and location.server:
                _add_folder(folders, f"//{location.server}/{location.share}")
        _add_account(names, "share", location.share_name)
        _add_account(names, "user", location.username)
        if not _add_host(names, location.server):
            _add_account(names, "host", location.server)
    for key, value in _iter_values(mass, mass.config.get(CONF_STORAGE_SHARES, {})):
        if SECRET_KEY_PATTERN.search(key):
            _add_secret(secret_values, key, value)
    for user in await mass.webserver.auth.list_users():
        _add_account(names, "user", user.username)
        _add_account(names, "user", user.display_name)
    for name in logged_names["user"] | logged_names["display_name"]:
        _add_account(names, "user", name)
    # the names last, as the name of a player or provider says more than that of an account
    _add_player_names(mass, names, logged_names["player"])
    _add_provider_names(mass, names)
    # an account or player named after a provider is not personal, and logs are full of those
    provider_types = {
        name.casefold()
        for manifest in mass.get_provider_manifests()
        for name in (manifest.domain, manifest.name)
    }
    names = {name: value for name, value in names.items() if name.casefold() not in provider_types}
    return PersonalData(names, folders, secret_values)


def _add_player_names(
    mass: MusicAssistant, names: dict[str, str], other_names: Iterable[str]
) -> None:
    """Add the names of all players and their devices, also of those that are gone."""
    devices: list[Player | PlayerProtocol] = [
        *mass.players.iter_players(return_unavailable=True, return_disabled=True),
        *mass.players.iter_protocols(),
    ]
    device_names: list[str | None] = [*(device.name for device in devices), *other_names]
    # a device named after its make or model has no personal name
    models = "\n".join(
        f"{device.device_info.manufacturer} {device.device_info.model}" for device in devices
    )
    for raw_conf in _iter_raw_configs(mass, CONF_PLAYERS, CONF_PLAYER_PROTOCOLS):
        device_names += (raw_conf.get("name"), raw_conf.get("default_name"))
    for name in device_names:
        if not isinstance(name, str) or len(name) < MIN_NAME_LENGTH or _is_generic(name):
            continue
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", models, re.IGNORECASE):
            continue
        placeholder = get_placeholder("player", name)
        names[name] = placeholder
        # the forms in which host names and entity ids hold a name of more than one word
        words = re.findall(r"\w+", name.lower())
        if len(words) > 1:
            names["-".join(words)] = placeholder
            names["_".join(words)] = placeholder


def _add_provider_names(mass: MusicAssistant, names: dict[str, str]) -> None:
    """Add the names of all providers, replaced by the id that the report lists them by."""
    for raw_conf in _iter_raw_configs(mass, CONF_PROVIDERS):
        for name in (raw_conf.get("name"), raw_conf.get("default_name")):
            if not isinstance(name, str) or _is_generic(name):
                continue
            if len(name) >= MIN_NAME_LENGTH:
                names[name] = f"<{raw_conf.get('instance_id', 'provider')}>"
            if account := PROVIDER_ACCOUNT_PATTERN.fullmatch(name):
                _add_account(names, "account", account.group(1))


def _add_entities(
    mass: MusicAssistant, names: dict[str, str], other_entity_ids: Iterable[str]
) -> None:
    """Add the Home Assistant entities that the players are controlled with."""
    settings = _iter_settings(mass, CONF_PLAYERS, CONF_PLAYER_PROTOCOLS)
    for value in chain((value for _, value in settings), other_entity_ids):
        if entity_id := ENTITY_ID_PATTERN.fullmatch(value):
            domain, name = entity_id.groups()
            names[value] = f"{domain}.{get_placeholder('entity', name)}"


def _add_settings(
    mass: MusicAssistant,
    names: dict[str, str],
    folders: set[str],
    secret_values: dict[str, str],
) -> None:
    """Add what the settings and the setup of the core modules, providers and players hold."""
    for key, value in _iter_settings(mass, CONF_PLAYERS, CONF_PLAYER_PROTOCOLS):
        if SECRET_KEY_PATTERN.search(key):
            _add_secret(secret_values, key, value)
    for key, value in _iter_settings(mass, CONF_CORE, CONF_PROVIDERS):
        if SECRET_KEY_PATTERN.search(key):
            _add_secret(secret_values, key, value)
            continue
        if value.startswith("/"):
            _add_folder(folders, value)
            continue
        if "://" in value:
            if not NETWORK_URL_PATTERN.match(value):
                continue
            _add_url_folder(folders, value)
        if not _add_host(names, value) and ACCOUNT_KEY_PATTERN.search(key):
            _add_account(names, "account", value)


def _add_secret(secret_values: dict[str, str], key: str, value: str) -> None:
    """Add a password, token or other secret, also in the form a URL holds it."""
    if len(value) >= MIN_SECRET_LENGTH and not _is_generic(value):
        secret_values[value] = secret_values[quote(value, safe="")] = f"<redacted-{key}>"


def _add_folder(folders: set[str], path: str) -> None:
    """Add a folder, unless it is the root of the filesystem."""
    if folder := path.rstrip("/"):
        folders.add(folder)


def _add_url_folder(folders: set[str], url: str) -> None:
    """Add the folder a URL points at, as that of a music server or a private feed."""
    base_url = url.partition("?")[0].rstrip("/")
    try:
        has_path = urlparse(base_url).path != ""
    except ValueError:
        # what is no valid URL has no host to take out, so it goes as a whole
        has_path = True
    if has_path:
        folders.add(base_url)


def _add_account(names: dict[str, str], kind: str, name: str | None) -> None:
    """Add the name of an account, unless it is one that anyone could have."""
    if name and len(name) >= MIN_ACCOUNT_LENGTH and not _is_generic(name):
        names[name] = get_placeholder(kind, name)


def _add_host(names: dict[str, str], value: str | None) -> bool:
    """Add the host name that a value holds, as in a server address, and return if it did."""
    if not value:
        return False
    text = value.strip()
    if "://" in text:
        try:
            host = urlparse(text).hostname or ""
        except ValueError:
            return False
    else:
        # without a scheme only a name with a dot is taken for a host, as "example.com:8096"
        host = text.rsplit(":", 1)[0] if text.count(":") == 1 else text
        if not HOST_NAME_PATTERN.fullmatch(host):
            return False
    if not _is_generic(host) and not _is_ip_address(host):
        names[host] = get_placeholder("host", host.lower())
    return True


def _iter_raw_configs(mass: MusicAssistant, *sections: str) -> Iterator[dict[str, Any]]:
    """Iterate over the stored configs of the given sections, also of what is not loaded."""
    for section in sections:
        for raw_conf in mass.config.get(section, {}).values():
            if isinstance(raw_conf, dict):
                yield raw_conf


def _iter_settings(mass: MusicAssistant, *sections: str) -> Iterator[tuple[str, str]]:
    """Iterate over the texts in the settings and the setup of all configs in the sections."""
    for raw_conf in _iter_raw_configs(mass, *sections):
        for part in ("values", "setup_data"):
            yield from _iter_values(mass, raw_conf.get(part))


def _iter_values(mass: MusicAssistant, data: Any, key: str = "") -> Iterator[tuple[str, str]]:
    """Iterate over all texts in stored data, decrypted, each with the key that holds it."""
    if isinstance(data, dict):
        for sub_key, value in data.items():
            yield from _iter_values(mass, value, str(sub_key))
    elif isinstance(data, list):
        for value in data:
            yield from _iter_values(mass, value, key)
    elif isinstance(data, str):
        try:
            text = mass.config.decrypt_string(data).strip()
        except InvalidDataError:
            return
        if text:
            yield key, text
        if text.startswith("{"):
            # credentials can be stored as JSON, with an account name in it
            try:
                yield from _iter_values(mass, json_loads(text), key)
            except JSON_DECODE_EXCEPTIONS:
                return


def _is_generic(name: str) -> bool:
    """Return whether a name says nothing about the user."""
    return name.casefold() in GENERIC_NAMES or (name.isdecimal() and len(name) < 5)


def _is_ip_address(host: str) -> bool:
    """Return whether a host is an IP address, which the sanitizer replaces already."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return not host
    return True
