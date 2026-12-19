"""Setup flow for the MPD Library provider."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from aiohttp import ClientError, ClientTimeout
from mpd import CommandError
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import MusicAssistantError

from music_assistant.constants import CONF_PASSWORD, CONF_PORT
from music_assistant.models.setup_flow import SetupFlowError

from .connection import MPDLibraryConnection, is_socket_path, read_music_directory
from .constants import (
    ACCESS_HTTP,
    ACCESS_LOCAL,
    ALL_SONGS_FILTER,
    CONF_AUDIO_ACCESS,
    CONF_HOST,
    CONF_HTTP_BASE_URL,
    CONF_MUSIC_DIRECTORY,
    DEFAULT_PORT,
    VERIFY_TIMEOUT,
)

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

LOGGER = logging.getLogger(__name__)

_SERVER_ENTRIES = (
    ConfigEntry(key=CONF_HOST, type=ConfigEntryType.STRING, required=True),
    ConfigEntry(
        key=CONF_PORT, type=ConfigEntryType.INTEGER, required=False, default_value=DEFAULT_PORT
    ),
    ConfigEntry(key=CONF_PASSWORD, type=ConfigEntryType.SECURE_STRING, required=False),
)
_AUDIO_ENTRIES = (
    ConfigEntry(
        key=CONF_AUDIO_ACCESS,
        type=ConfigEntryType.STRING,
        required=True,
        default_value=ACCESS_LOCAL,
        options=[ConfigValueOption(ACCESS_LOCAL), ConfigValueOption(ACCESS_HTTP)],
        expanded_options=True,
    ),
    ConfigEntry(
        key=CONF_MUSIC_DIRECTORY,
        type=ConfigEntryType.STRING,
        required=False,
        depends_on=CONF_AUDIO_ACCESS,
        depends_on_value=ACCESS_LOCAL,
    ),
    ConfigEntry(
        key=CONF_HTTP_BASE_URL,
        type=ConfigEntryType.STRING,
        required=False,
        depends_on=CONF_AUDIO_ACCESS,
        depends_on_value=ACCESS_HTTP,
    ),
)


async def run_setup(session: SetupSession) -> None:
    """
    Run the setup flow: connect to MPD, then choose how Music Assistant reads its audio files.

    :param session: The setup session driving the flow.
    """
    setup_data: dict[str, Any] = dict(session.context.setup_data)
    errors: dict[str, str | SetupFlowError] | None = None
    while True:
        await _ask_server(session, setup_data, errors)
        try:
            await _ask_audio_access(session, setup_data)
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err}


async def _ask_server(
    session: SetupSession,
    setup_data: dict[str, Any],
    errors: dict[str, str | SetupFlowError] | None,
) -> None:
    """
    Ask for the MPD server until a connection to it works.

    :param session: The setup session driving the flow.
    :param setup_data: The values collected so far, updated in place.
    :param errors: The errors to show with the first form.
    """
    while True:
        entries = [
            replace(entry, value=setup_data.get(entry.key, entry.value))
            for entry in _SERVER_ENTRIES
        ]
        submitted = await session.form(entries, step_id="user", errors=errors)
        # a secret is never prefilled: a blank one keeps the saved password
        setup_data.update(
            (key, value)
            for key, value in submitted.items()
            if key != CONF_PASSWORD or value not in (None, "")
        )
        setup_data[CONF_HOST] = str(setup_data[CONF_HOST]).strip()
        connection = _connection(setup_data)
        try:
            await connection.connect()
        except MusicAssistantError as err:
            errors = {"base": _flow_error(err)}
            continue
        finally:
            connection.close()
        if is_socket_path(setup_data[CONF_HOST]) and not setup_data.get(CONF_MUSIC_DIRECTORY):
            # MPD tells its music directory only to a client on its unix socket
            if music_directory := await read_music_directory(
                setup_data[CONF_HOST], _password(setup_data)
            ):
                setup_data[CONF_MUSIC_DIRECTORY] = music_directory
        return


async def _ask_audio_access(session: SetupSession, setup_data: dict[str, Any]) -> None:
    """
    Ask how to read the audio files until a song of the database can be read that way.

    :param session: The setup session driving the flow.
    :param setup_data: The values collected so far, updated in place.
    :raises SetupFlowError: If MPD can no longer be reached or refuses to list its songs.
    """
    errors: dict[str, str | SetupFlowError] | None = None
    while True:
        entries = [
            replace(entry, value=setup_data.get(entry.key, entry.value)) for entry in _AUDIO_ENTRIES
        ]
        submitted = await session.form(entries, step_id="audio", errors=errors, last_step=True)
        setup_data.update(submitted)
        connection = _connection(setup_data)
        try:
            songs = await connection.command("find", ALL_SONGS_FILTER, "window", "0:1")
        except MusicAssistantError as err:
            raise _flow_error(err) from err
        except CommandError as err:
            raise SetupFlowError(
                f"MPD at {connection.address} refused to list its songs: {err}",
                translation_key="songs_not_listed",
                translation_args=[connection.address, str(err)],
            ) from err
        finally:
            connection.close()
        # an empty database (not scanned yet) has no song to check the access with
        sample_uri = str(songs[0]["file"]) if songs else ""
        try:
            if setup_data[CONF_AUDIO_ACCESS] == ACCESS_LOCAL:
                setup_data[CONF_HTTP_BASE_URL] = None
                await _check_music_directory(session, setup_data, sample_uri)
            else:
                setup_data[CONF_MUSIC_DIRECTORY] = None
                await _check_http_base_url(session, setup_data, sample_uri)
        except SetupFlowError as err:
            field = (
                CONF_MUSIC_DIRECTORY
                if setup_data[CONF_AUDIO_ACCESS] == ACCESS_LOCAL
                else CONF_HTTP_BASE_URL
            )
            errors = {field: err}
            continue
        return


async def _check_music_directory(
    session: SetupSession, setup_data: dict[str, Any], sample_uri: str
) -> None:
    """
    Raise unless the music directory may be read and holds a song of the database.

    :param session: The setup session driving the flow.
    :param setup_data: The values collected so far.
    :param sample_uri: The uri of a song of the database, empty if it has none.
    """
    path = str(setup_data.get(CONF_MUSIC_DIRECTORY) or "").strip().rstrip("/") or "/"
    if not PurePosixPath(path).is_absolute():
        raise SetupFlowError(
            f"{path} is not an absolute path",
            translation_key="music_directory_not_absolute",
            translation_args=[path],
        )
    setup_data[CONF_MUSIC_DIRECTORY] = path
    storage = session.mass.storage
    manages_all_sources = session.context.manages_all_sources
    real_path = await asyncio.to_thread(os.path.realpath, path)
    if not storage.can_hold_music_source(
        path, manages_all_sources
    ) or not storage.can_hold_music_source(real_path, manages_all_sources):
        raise SetupFlowError(
            f"{path} is not in a storage location the caller may use",
            translation_key="folder_not_allowed",
            translation_args=[path],
        )
    if not await asyncio.to_thread(os.path.isdir, path):
        raise SetupFlowError(
            f"Folder {path} does not exist",
            translation_key="music_directory_not_found",
            translation_args=[path],
        )
    if not sample_uri:
        return
    sample_path = os.path.join(path, *PurePosixPath(sample_uri).parts)
    if not await asyncio.to_thread(os.access, sample_path, os.R_OK):
        raise SetupFlowError(
            f"{sample_path} can not be read",
            translation_key="song_not_in_music_directory",
            translation_args=[sample_uri, path],
        )


async def _check_http_base_url(
    session: SetupSession, setup_data: dict[str, Any], sample_uri: str
) -> None:
    """
    Raise unless a song of the database can be fetched below the base URL.

    :param session: The setup session driving the flow.
    :param setup_data: The values collected so far.
    :param sample_uri: The uri of a song of the database, empty if it has none.
    """
    base_url = str(setup_data.get(CONF_HTTP_BASE_URL) or "").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise SetupFlowError(
            f"{base_url} is not an http(s) URL",
            translation_key="invalid_base_url",
            translation_args=[base_url],
        )
    setup_data[CONF_HTTP_BASE_URL] = base_url
    if not sample_uri:
        return
    url = f"{base_url}/{quote(sample_uri)}"
    try:
        async with session.mass.http_session.get(
            url,
            headers={"Range": "bytes=0-0"},
            timeout=ClientTimeout(total=VERIFY_TIMEOUT),
        ) as response:
            status = response.status
    except (ClientError, TimeoutError) as err:
        raise SetupFlowError(
            f"Unable to fetch {url}: {err}",
            translation_key="song_not_at_base_url",
            translation_args=[sample_uri, base_url],
        ) from err
    if status not in (200, 206):
        raise SetupFlowError(
            f"Fetching {url} answered {status}",
            translation_key="song_not_at_base_url",
            translation_args=[sample_uri, base_url],
        )


def _connection(setup_data: dict[str, Any]) -> MPDLibraryConnection:
    """
    Return a connection to the MPD server of the collected values.

    :param setup_data: The values collected so far.
    """
    return MPDLibraryConnection(
        host=str(setup_data[CONF_HOST]),
        port=int(setup_data.get(CONF_PORT) or DEFAULT_PORT),
        password=_password(setup_data),
        logger=LOGGER,
    )


def _password(setup_data: dict[str, Any]) -> str | None:
    """
    Return the MPD password of the collected values, None if there is none.

    :param setup_data: The values collected so far.
    """
    password = setup_data.get(CONF_PASSWORD)
    return str(password) if password else None


def _flow_error(err: MusicAssistantError) -> SetupFlowError:
    """
    Return the setup error for a failure to use the server, keeping its translation.

    :param err: The failure.
    """
    return SetupFlowError(
        str(err),
        translation_key=getattr(err, "translation_key", None),
        translation_args=getattr(err, "translation_args", None),
        translation_owner=getattr(err, "translation_owner", None),
    )
