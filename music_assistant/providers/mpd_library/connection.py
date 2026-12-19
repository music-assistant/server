"""Connection to the MPD server whose library the provider reads."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from mpd import CommandError, FailureResponseCode, MPDError
from mpd import ConnectionError as MPDConnectionError
from mpd.asyncio import MPDClient
from music_assistant_models.errors import LoginFailed, ProviderUnavailableError, SetupFailedError

from .constants import (
    BINARY_LIMIT,
    COMMAND_TIMEOUT,
    CONNECT_TIMEOUT,
    DOMAIN,
    MIN_MPD_VERSION,
    RECONNECT_DELAY,
)
from .filters import quote_value

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

TRANSLATION_OWNER = f"provider.{DOMAIN}"


class MPDLibraryConnection:
    """
    The connection the provider sends its MPD commands over.

    A command that finds the connection closed (MPD drops idle clients after its
    connection_timeout) opens a new one and is sent once more.
    """

    def __init__(self, host: str, port: int, password: str | None, logger: logging.Logger) -> None:
        """
        Initialize the connection; it is opened by connect or by the first command.

        :param host: Hostname or IP address of the MPD server, or the path of its unix socket.
        :param port: TCP port of the MPD server, unused for a unix socket.
        :param password: The MPD password, if the server needs one.
        :param logger: The logger of the provider.
        """
        self.host = host
        self.port = port
        self.password = password
        self.logger = logger
        self.mpd_version: str | None = None
        self._client: MPDClient | None = None
        self._open_lock = asyncio.Lock()

    @property
    def address(self) -> str:
        """Return the address of the server, for messages."""
        return self.host if is_socket_path(self.host) else f"{self.host}:{self.port}"

    async def connect(self) -> None:
        """
        Open the connection, to check that the server can be used.

        :raises LoginFailed: If the server refuses the password.
        :raises SetupFailedError: If the server can not be reached or is too old.
        """
        try:
            await self._get_client()
        except ProviderUnavailableError as err:
            raise SetupFailedError(
                str(err),
                translation_key="connect_failed",
                translation_args=[self.address],
                translation_owner=TRANSLATION_OWNER,
            ) from err

    async def command(self, name: str, *args: Any) -> Any:
        """
        Send one command to MPD and return its parsed result.

        :param name: The python-mpd2 name of the command, e.g. "find".
        :param args: The arguments of the command.
        :raises CommandError: If MPD answers the command with an error.
        :raises ProviderUnavailableError: If the server can not be reached or does not answer.
        """
        for attempt in range(2):
            client = await self._get_client()
            try:
                async with asyncio.timeout(COMMAND_TIMEOUT):
                    return await getattr(client, name)(*args)
            except TimeoutError as err:
                # the connection now has a request without answer: it can not be used further
                self._drop(client)
                msg = f"MPD at {self.address} did not answer {name} within {COMMAND_TIMEOUT}s"
                raise ProviderUnavailableError(msg) from err
            except (MPDConnectionError, OSError) as err:
                self._drop(client)
                if attempt:
                    msg = f"Lost connection to MPD at {self.address}: {err or type(err).__name__}"
                    raise ProviderUnavailableError(msg) from err
        raise AssertionError  # unreachable

    async def watch(
        self,
        subsystems: tuple[str, ...],
        on_change: Callable[[list[str]], Awaitable[None]],
    ) -> None:
        """
        Report the changes of MPD in the given subsystems, until cancelled.

        Runs on a connection of its own, which is opened again whenever it is lost. After
        such a reconnect, on_change is called with an empty list: changes may have been missed.
        When on_change can not reach MPD, the connection is opened again too, and on_change
        called with an empty list once it is.

        :param subsystems: The MPD idle subsystems to report, e.g. ("database",).
        :param on_change: Called with the subsystems that changed.
        """
        reconnect = False
        while True:
            client: MPDClient | None = None
            try:
                # no command before the idle: python-mpd2 can miss the loss of a connection
                # that is lost right between a command and the idle that follows it
                client = await self._open_client(for_commands=False)
                if reconnect:
                    # what broke this connection (a restart of MPD, the network) most likely
                    # broke the command connection too: open a new one with the next command
                    # rather than find out by failing it
                    self.close()
                    await on_change([])
                reconnect = True
                async for changed in client.idle(subsystems):
                    await on_change(changed)
            except (
                MPDError,
                OSError,
                LoginFailed,
                SetupFailedError,
                ProviderUnavailableError,  # on_change could not reach MPD (yet)
            ) as err:
                self.logger.debug(
                    "Watching MPD at %s failed: %s", self.address, err or type(err).__name__
                )
            finally:
                if client is not None:
                    client.disconnect()
            await asyncio.sleep(RECONNECT_DELAY)

    def close(self) -> None:
        """Close the command connection."""
        if self._client is not None:
            self._drop(self._client)

    async def _get_client(self) -> MPDClient:
        """Return the open command client, opening it first when needed."""
        async with self._open_lock:
            if self._client is None:
                try:
                    self._client = await self._open_client()
                except (MPDError, OSError) as err:
                    msg = f"Unable to connect to MPD at {self.address}: {err or type(err).__name__}"
                    raise ProviderUnavailableError(msg) from err
            return self._client

    async def _open_client(self, for_commands: bool = True) -> MPDClient:
        """
        Open and authenticate a new client.

        :param for_commands: Whether the client sends commands, rather than only waiting in
            idle; it is then checked to be allowed to read the library.
        :raises LoginFailed: If the server refuses the password, or needs one that is not set.
        :raises SetupFailedError: If the server is too old.
        """
        client = MPDClient()
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await client.connect(self.host, self.port)
                if self.password:
                    await client.password(self.password)
                self._check_version(client.mpd_version)
                if for_commands:
                    # MPD accepts a client without (the right) password, and refuses its reads
                    await client.stats()
                    # binarylimit came with MPD 0.22.4; older servers send smaller chunks
                    with contextlib.suppress(CommandError):
                        await client.binarylimit(BINARY_LIMIT)
        except CommandError as err:
            client.disconnect()
            if err.errno in (FailureResponseCode.PASSWORD, FailureResponseCode.PERMISSION):
                if not self.password:
                    raise LoginFailed(
                        f"MPD at {self.address} needs a password",
                        translation_key="password_needed",
                        translation_args=[self.address],
                        translation_owner=TRANSLATION_OWNER,
                    ) from err
                raise LoginFailed(
                    f"MPD at {self.address} refused the password",
                    translation_key="password_refused",
                    translation_args=[self.address],
                    translation_owner=TRANSLATION_OWNER,
                ) from err
            raise
        except BaseException:
            client.disconnect()
            raise
        self.mpd_version = client.mpd_version
        return client

    def _check_version(self, version: str | None) -> None:
        """
        Raise when the MPD version is older than the provider needs.

        :param version: The version MPD reported, e.g. "0.23.5".
        """
        try:
            major, minor = (int(part) for part in (version or "").split(".")[:2])
        except ValueError:
            return
        if (major, minor) < MIN_MPD_VERSION:
            needed = ".".join(str(part) for part in MIN_MPD_VERSION)
            raise SetupFailedError(
                f"MPD at {self.address} is version {version}, at least {needed} is needed",
                translation_key="mpd_too_old",
                translation_args=[self.address, version, needed],
                translation_owner=TRANSLATION_OWNER,
            )

    def _drop(self, client: MPDClient) -> None:
        """
        Disconnect a client and forget it, if it is the command client.

        :param client: The client to drop.
        """
        client.disconnect()
        if self._client is client:
            self._client = None


def is_socket_path(host: str) -> bool:
    """
    Return whether a configured host is the path of a unix socket rather than a host name.

    :param host: The configured host.
    """
    return host.startswith(("/", "@"))


async def read_music_directory(socket_path: str, password: str | None) -> str | None:
    """
    Return MPD's music_directory, as MPD reveals it to a client on its unix socket.

    python-mpd2 can not parse the answer of the config command, so it is read here.

    :param socket_path: The path of MPD's unix socket.
    :param password: The MPD password, if the server needs one.
    """
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_unix_connection(socket_path)
            try:
                if not (await reader.readline()).startswith(b"OK MPD"):
                    return None
                if password:
                    writer.write(f"password {quote_value(password)}\n".encode())
                    if not (await reader.readline()).startswith(b"OK"):
                        return None
                writer.write(b"config\n")
                await writer.drain()
                music_directory: str | None = None
                while line := (await reader.readline()).decode(errors="replace"):
                    if line.startswith(("OK", "ACK")):
                        break
                    key, _, value = line.rstrip("\n").partition(": ")
                    if key == "music_directory":
                        music_directory = value
                return music_directory
            finally:
                writer.close()
    except OSError, TimeoutError:
        return None
