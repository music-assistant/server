"""Allows scrobbling of tracks with the help of PyLast."""

import asyncio
import enum
import logging
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, ClassVar, Final, ParamSpec, cast

import pylast
from music_assistant_models.constants import SECURE_STRING_SUBSTITUTE
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.errors import LoginFailed, SetupFailedError

from music_assistant.helpers.app_vars import app_var
from music_assistant.helpers.scrobbler import ScrobblerConfig, ScrobblerHelper
from music_assistant.mass import MusicAssistant
from music_assistant.models import ProviderInstanceType
from music_assistant.models.plugin import PluginProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ConfigValueType, ProviderConfig
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
    from music_assistant_models.provider import ProviderManifest

# Built-in Last.fm API credentials (not available for Libre.fm)
_DEFAULT_API_KEY: str = app_var("lastfm_api_key")
_DEFAULT_API_SECRET: str = app_var("lastfm_api_secret")


# TODO(@anyone): this really should be a frozenset, but that requires
# updating the PluginProvider base class
# as well as other similar classes that also use set[ProviderFeature].
SUPPORTED_FEATURES: Final[set[ProviderFeature]] = {ProviderFeature.SCROBBLE}
SUPPORTED_SCROBBLE_MEDIA_TYPES: Final[frozenset[MediaType]] = frozenset({MediaType.TRACK})

# Configuration keys
CONF_API_KEY: Final[str] = "_api_key"
CONF_API_SECRET: Final[str] = "_api_secret"  # noqa: S105 - config key
CONF_SESSION_KEY: Final[str] = "_api_session_key"
CONF_USERNAME: Final[str] = "_username"
CONF_PROVIDER: Final[str] = "_provider"

_P = ParamSpec("_P")

# Last.fm error codes meaning the stored session is no longer accepted; pylast reports
# them as strings
_SESSION_REJECTED_CODES: Final[frozenset[str]] = frozenset(
    {str(pylast.STATUS_AUTH_FAILED), str(pylast.STATUS_INVALID_SK)}
)


class _NetworkType(enum.Enum):
    """
    Available scrobbling network provider types.

    This is a plain Enum class with string values.
    Use ``.value`` when passing to ``ConfigEntry`` or ``ConfigValueOption``
    which require raw strings.
    """

    LASTFM = "lastfm"
    LIBREFM = "librefm"


def _resolve_credentials(
    values: Mapping[str, ConfigValueType],
    network_type: _NetworkType = _NetworkType.LASTFM,
) -> tuple[str, str]:
    """
    Resolve the effective API key and secret.

    Uses user-provided values if present, otherwise falls back to the
    built-in Last.fm credentials. Libre.fm always requires user-provided values.

    :param values: Config values dict that may contain user-provided key/secret.
    :param network_type: The network provider type.
    :returns: A tuple of (api_key, api_secret) strings.
    :raises SetupFailedError: If credentials cannot be resolved.
    """
    key = cast("str | None", values.get(CONF_API_KEY))
    secret = cast("str | None", values.get(CONF_API_SECRET))

    has_custom_key = bool(key and key != SECURE_STRING_SUBSTITUTE)
    has_custom_secret = bool(secret and secret != SECURE_STRING_SUBSTITUTE)

    if has_custom_key and has_custom_secret:
        return str(key), str(secret)
    if has_custom_key or has_custom_secret:
        err_msg = "Both API Key and Shared Secret are required (only one provided)."
        raise SetupFailedError(err_msg)

    match network_type:
        case _NetworkType.LASTFM:
            return str(_DEFAULT_API_KEY), str(_DEFAULT_API_SECRET)
        case _:
            err_msg = f"API Key and Secret are required for {network_type.value}. "
            raise SetupFailedError(err_msg)


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """
    Initialize provider(instance) with given configuration.

    :returns: A configured LastFMScrobbleProvider instance.
    """
    provider = LastFMScrobbleProvider(mass, manifest, config, SUPPORTED_FEATURES)
    pylast.logger.setLevel(provider.logger.level)

    # httpcore is very spammy on debug without providing useful information 99% of the time
    if provider.logger.level == logging.DEBUG:
        logging.getLogger("httpcore").setLevel(logging.INFO)
    else:
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    return provider


class LastFMScrobbleProvider(PluginProvider):
    """Plugin provider to support scrobbling of tracks."""

    _network: pylast._Network | None
    _handler: LastFMEventHandler | None = None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return config entries to configure this provider.

        Authentication (network, credentials and session key) is handled by the setup
        flow (see setup_flow.py); only the genuine scrobble-filter options are
        configurable here.
        """
        return tuple(await ScrobblerConfig.get_shared_config_entries(self.mass, None))

    async def handle_async_init(self) -> None:
        """Handle async setup."""
        self._network = None

        if not self.get_setup_value(CONF_SESSION_KEY):
            self.logger.info("No session key available, don't forget to authenticate!")
            return
        # creating the network instance is (potentially) blocking IO
        # so run it in an executor thread to be safe
        self._network = await asyncio.to_thread(get_network, self._get_network_config())

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        await super().loaded_in_mass()

        if self._network is None:
            return

        # built once the provider is registered, so the handler logs under the instance's
        # own logger rather than the domain-wide one
        self._handler = LastFMEventHandler(self._network, self.logger, self.config)

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Forward a playback progress report to Last.fm once the account is authenticated."""
        if self._handler is None:
            return
        try:
            await self._handler.on_media_item_played(report)
        except LoginFailed as err:
            # stop submitting right away: the unload below only runs after a short delay
            self._handler = None
            self.logger.warning("%s, re-authenticate this plugin to resume scrobbling", err)
            self.unload_with_error(err)

    def _get_network_config(self) -> dict[str, ConfigValueType]:
        """
        Build the network configuration dict from the provider's setup data.

        :returns: Dict of config keys to their current stored values.
        """
        return {
            CONF_API_KEY: self.get_setup_value(CONF_API_KEY),
            CONF_API_SECRET: self.get_setup_value(CONF_API_SECRET),
            CONF_PROVIDER: self.get_setup_value(CONF_PROVIDER),
            CONF_USERNAME: self.get_setup_value(CONF_USERNAME),
            CONF_SESSION_KEY: self.get_setup_value(CONF_SESSION_KEY),
        }


class LastFMEventHandler(ScrobblerHelper):
    """Submit now-playing updates and scrobbles to Last.fm."""

    # pylast wraps every failure — including network errors — in PyLastError.
    scrobble_exceptions: ClassVar[tuple[type[Exception], ...]] = (pylast.PyLastError,)

    def __init__(
        self, network: pylast._Network, logger: logging.Logger, config: ProviderConfig
    ) -> None:
        """Initialize."""
        super().__init__(
            logger,
            ScrobblerConfig.create_from_config(config),
            SUPPORTED_SCROBBLE_MEDIA_TYPES,
        )
        self._network = network

    async def _update_now_playing(self, report: MediaItemPlaybackProgressReport) -> None:
        """Send a now-playing update to Last.fm."""
        # the lastfm client is not async friendly,
        # so we need to run it in a executor thread
        await self._submit(
            self._network.update_now_playing,
            report.artist,
            self.get_name(report),
            report.album,
            duration=round(report.duration),
            mbid=report.mbid,
        )

    async def _scrobble(self, report: MediaItemPlaybackProgressReport) -> None:
        """Scrobble a track to Last.fm."""
        # the lastfm client is not async friendly,
        # so we need to run it in a executor thread
        # NOTE: album artist and track number are not available without an extra API call
        # so they won't be scrobbled
        await self._submit(
            self._network.scrobble,
            report.artist or "unknown artist",
            self.get_name(report),
            int(time.time()),
            report.album,
            duration=round(report.duration),
            mbid=report.mbid,
        )

    async def _submit(
        self, method: Callable[_P, object], *args: _P.args, **kwargs: _P.kwargs
    ) -> None:
        """
        Run a blocking pylast network call in a worker thread.

        :param method: The pylast network method to call with the given arguments.
        :raises LoginFailed: If Last.fm no longer accepts the stored session.
        """
        try:
            await asyncio.to_thread(method, *args, **kwargs)
        except pylast.WSError as err:
            if str(err.status) not in _SESSION_REJECTED_CODES:
                raise
            raise LoginFailed(
                f"{self._network.name} rejected the stored session ({err})",
                translation_key="session_invalid",
                translation_args=[self._network.name],
                translation_owner="provider.lastfm_scrobble",
            ) from err


def get_network(config: dict[str, ConfigValueType]) -> pylast._Network:
    """
    Create a pylast network instance with resolved credentials.

    Called in two contexts:
    1. during the setup flow (from ``setup_flow.run_setup``)
       to build the authorization URL before any session exists
    2. during provider startup (from ``handle_async_init``)
       for scrobbling with a stored session.

    Session key and username default to empty strings
    because the auth flow legitimately needs a network without them.

    :param config: Config values dict containing provider type, credentials, etc.
    :returns: A pylast LastFMNetwork or LibreFMNetwork instance.
    :raises SetupFailedError: If the provider is unknown or credentials cannot be resolved.
    """
    network_type = _NetworkType(str(config.get(CONF_PROVIDER, _NetworkType.LASTFM.value)))
    key, secret = _resolve_credentials(config, network_type)
    session_key = str(config.get(CONF_SESSION_KEY) or "")
    username = str(config.get(CONF_USERNAME) or "")

    match network_type:
        case _NetworkType.LASTFM:
            return pylast.LastFMNetwork(key, secret, username=username, session_key=session_key)
        case _NetworkType.LIBREFM:
            return pylast.LibreFMNetwork(key, secret, username=username, session_key=session_key)
