"""Model/base for a Provider implementation within Music Assistant."""

from __future__ import annotations

import asyncio
import builtins
import logging
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, final, overload

from music_assistant_models.config_entries import UI_ONLY, ConfigValueType
from music_assistant_models.enums import ConfigEntryType, EventType, ProviderType
from music_assistant_models.errors import ActionUnavailable, UnsupportedFeaturedException
from music_assistant_models.media_items import BrowseFolder

from music_assistant.constants import CONF_LOG_LEVEL, CONF_PROVIDERS, MASS_LOGGER_NAME
from music_assistant.helpers.provider_access import source_owner

if TYPE_CHECKING:
    from aiohttp import web
    from async_upnp_client.utils import CaseInsensitiveDict
    from music_assistant_models.config_entries import (
        ConfigActionResult,
        ConfigEntry,
        ProviderConfig,
    )
    from music_assistant_models.enums import ProviderFeature, ProviderStage
    from music_assistant_models.media_items import MediaItemType
    from music_assistant_models.provider import ProviderManifest
    from zeroconf import ServiceStateChange
    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant.helpers.json import SerializableType
    from music_assistant.helpers.plugin_engines import EngineSetting
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.troubleshoot import TroubleshootProblem

# TypeVar for config value type inference
_ConfigValueT = TypeVar("_ConfigValueT", bound=ConfigValueType)


class Provider:
    """Base representation of a Provider implementation within Music Assistant."""

    mass: MusicAssistant
    manifest: ProviderManifest
    config: ProviderConfig
    # set to True in providers that capture a mass.streams address or port while loading,
    # to have them reloaded onto the new one when the streamserver network changes
    reload_on_streams_network_change: bool = False
    # the AI engine settings of this provider, listed on the AI settings page; engine choices
    # kept in the provider's own data (such as the voice of an AI Radio host) are not listed
    engine_settings: ClassVar[tuple[EngineSetting, ...]] = ()
    # Opt in to a shared Browse folder named by media.folder.<key>.name.
    browse_group_translation_key: ClassVar[str | None] = None

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature] | None = None,
    ) -> None:
        """Initialize MusicProvider."""
        self.mass = mass
        self.manifest = manifest
        self.config = config
        self._supported_features = supported_features or set()
        self._set_log_level_from_config(config)
        self.cache = mass.cache
        self.available = False
        # set by the controller once teardown of this provider starts, so work that is
        # already in flight (e.g. a discovery running in a worker thread) can tell a
        # provider on its way out apart from one that is not loaded yet
        self.unloading = False
        self.initialized = asyncio.Event()

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features supported by this Provider."""
        # should not be overridden in normal circumstances
        return self._supported_features

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return the (options) config entries to configure this provider instance.

        Resolved on every load - before ``handle_async_init`` - as well as whenever the
        options page is opened, so this may not read state that async init assigns. Read
        the current values via ``self.config``/``self.get_config_value`` and the
        capabilities via ``self.supported_features``. One-time setup input is collected by
        the setup flow (see ``setup_flow.py``), not here. Include ``ConfigEntryType.ACTION``
        entries for one-shot buttons and handle their presses in ``handle_config_action``.
        """
        return ()

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """
        Run the one-shot side effect for a pressed action button from this provider's options.

        Override to run the side effect for each ``ConfigEntryType.ACTION`` entry this
        provider declares. Return a ``ConfigActionResult`` to report the outcome (a message
        to show, and/or a url or a path of this provider's page to open, as described for
        ``handle_menu_action``), or None when there is nothing to report. Raise to
        report failure to the caller. Returning config entries re-renders the options page
        with those entries instead.

        :param action: The action id of the pressed button (an entry's ``action`` key).
        """
        raise ActionUnavailable(f"Unknown action: {action}")

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """
        Return the problems the troubleshooter of this provider offers, as they apply right now.

        Each problem shows as a card next to the ones the troubleshooter offers itself. Leave a
        problem out while its settings can not help, such as with a setting that has no effect on
        how this provider runs right now.
        """
        return []

    async def handle_menu_action(
        self, action_id: str, uri: str, player_id: str | None
    ) -> ConfigActionResult | None:
        """
        Run a menu action this provider declares in its manifest, for a media item.

        Override when the manifest declares ``menu_actions``. The server only calls this for a
        user who may use this provider instance and holds the scope of the action, with the uri
        of an item of one of the media types the action declares, and for an action that
        requires a player with a player that user may use. Return a ``ConfigActionResult`` to
        report the outcome (a message to show, and/or a url or a path of this provider's page to
        open), or None when there is nothing to report. Raise a ``MusicAssistantError`` to report
        that the action failed.

        ``open_page`` is a path relative to the page this provider declares, with an optional
        query (``f"item?uri={quote(uri)}"``). It is only opened for a user who holds the scope of
        the page; the server leaves out a path that can leave the page, such as one that starts
        with ``/``, or holds a ``..`` segment or an encoded slash (``%2F``) before its query.

        :param action_id: The id of the menu action in the manifest.
        :param uri: The uri of the media item the action was chosen for.
        :param player_id: The player to act on for an action that requires a player, else None.
        """
        raise ActionUnavailable(f"Unknown menu action: {action_id}")

    async def handle_page_request(self, request: web.Request, path: str) -> web.StreamResponse:
        """
        Serve a request to the page of this provider instance.

        Override when the manifest declares a ``page``, such as a small web interface. The app
        offers it in its main menu and opens it in a new tab, behind a short-lived address the
        server hands out to the user who chose it. The server only calls this for a user who may
        still use this instance and still holds the scope of the page, as that user
        (``get_current_user()``). The page runs sandboxed in its own origin: it gets no token or
        cookie and can not reach the app, so it calls its own sub-paths to talk to the provider.
        Return any aiohttp response, a streamed or WebSocket response included; the server sets
        the security headers itself and removes any cookie.

        :param request: The request; read its method, query and body from it.
        :param path: The part of the address after the page's root ("" for the root itself).
        """
        raise ActionUnavailable(f"Provider {self.instance_id} has no page")

    async def handle_mcp_tool(
        self, tool_id: str, arguments: dict[str, Any], player_id: str | None
    ) -> dict[str, Any]:
        """
        Run a tool this provider declares in its manifest, for an AI assistant.

        Override when the manifest declares ``mcp_tools``. The server only calls this for a user
        who may use this provider instance and holds the scope of the tool, with arguments that
        match its input schema (every declared property present: the passed value, else its
        default, else None), and for a tool that requires a player with a player that user may
        use. Return a dict of JSON values for the model to read; refer to media items by uri.
        Raise a ``MusicAssistantError`` to report a failure.

        :param tool_id: The id of the tool in the manifest.
        :param arguments: The arguments of the call.
        :param player_id: The player to act on for a tool that requires a player, else None.
        """
        raise ActionUnavailable(f"Unknown tool: {tool_id}")

    async def handle_async_init(self) -> None:
        """
        Handle async initialization of the provider.

        Runs after ``get_config_entries`` was already resolved, so state assigned here
        is not available to it.
        """

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""

    async def unload(self, is_removed: bool = False) -> None:
        """
        Handle unload/close of the provider.

        Called when provider is deregistered (e.g. MA exiting or config reloading).
        is_removed will be set to True when the provider is removed from the configuration.
        """

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """
        Handle logic when the config is updated.

        Override this method in your provider implementation if you need
        to perform any additional setup logic after the provider is registered and
        the self.config was loaded, and whenever the config changes.

        The default implementation reloads the provider on any config change
        (except log-level-only changes), since provider reloads are lightweight
        and most providers cache config values at setup time.
        """
        # always update the stored config so dynamic reads pick up new values
        self.config = config

        # update log level if changed
        if f"values/{CONF_LOG_LEVEL}" in changed_keys or "name" in changed_keys:
            self._set_log_level_from_config(config)

        # reload if any non-log-level value keys changed
        value_keys_changed = {
            k for k in changed_keys if k.startswith("values/") and k != f"values/{CONF_LOG_LEVEL}"
        }
        if value_keys_changed:
            self.logger.info(
                "Config updated, reloading provider %s (instance_id=%s)",
                self.domain,
                self.instance_id,
            )
            # armed under the load path's task id so any (re)load starting before it fires
            # cancels it
            task_id = f"load_provider_{self.instance_id}"
            self.mass.call_later(1, self.mass.load_provider_config, config, task_id=task_id)

    async def get_diagnostics(self) -> dict[str, SerializableType] | None:
        """
        Return optional diagnostics info for this provider to include in diagnostics reports.

        Return None (the default) when this provider has nothing to contribute.
        Keep the returned data small, JSON serializable and free of sensitive values.
        """
        return None

    async def on_mdns_service_state_change(
        self, name: str, state_change: ServiceStateChange, info: AsyncServiceInfo | None
    ) -> None:
        """Handle MDNS service state callback."""

    async def confirm_mdns_service_removed(self, name: str) -> bool:
        """
        Return whether a service that is gone from mDNS is really gone.

        The provider only gets the removal when it is. It may take its time to ask the device:
        other changes do not wait for the answer, so newer ones of this device can reach the
        provider before the removal does.

        :param name: The service instance name.
        """
        return True

    async def on_upnp_service_discovered(
        self, search_target: str, discovery_info: CaseInsensitiveDict
    ) -> None:
        """Handle UPNP/SSDP discovery callback."""

    async def resolve_image(self, path: str) -> str | bytes | None:
        """
        Resolve an image from a provider-specific image path.

        Return the raw image bytes, a string with an http(s) URL or local path that is
        accessible from the server, or None when there is no image at the path.

        :param path: Provider-specific image path.
        """
        return path

    def accepts_stored_image_path(self, path: str) -> bool:
        """
        Return whether a non-URL image path read back from stored data may be resolved.

        Override only when resolve_image looks the path up strictly inside the provider's own
        library or service, and returns image data or a remote URL for it.

        :param path: The stored image path.
        """
        return False

    @property
    @final
    def type(self) -> ProviderType:
        """Return type of this provider."""
        return self.manifest.type

    @property
    @final
    def domain(self) -> str:
        """Return domain for this provider."""
        return self.manifest.domain

    @property
    @final
    def instance_id(self) -> str:
        """Return instance_id for this provider(instance)."""
        return self.config.instance_id

    @property
    @final
    def translation_owner(self) -> str:
        """Return the "provider.<domain>" namespace this provider's translation strings resolve under."""
        return f"provider.{self.domain}"

    @property
    @final
    def name(self) -> str:
        """Return (custom) friendly name for this provider instance."""
        if self.config.name:
            # always prefer user-set name from config
            return self.config.name
        return self.default_name

    @property
    @final
    def default_name(self) -> str:
        """Return a default friendly name for this provider instance."""
        # create default name based on instance count
        prov_confs = self.mass.config.get("providers", {}).values()
        instances = [x["instance_id"] for x in prov_confs if x["domain"] == self.domain]
        if len(instances) <= 1:
            # only one instance (or no instances yet at all) - return provider name
            return self.manifest.name
        instance_name_postfix = self.instance_name_postfix
        if not instance_name_postfix:
            # default implementation - simply use the instance number/index
            instance_name_postfix = str(instances.index(self.instance_id) + 1)
        # append instance name to provider name
        return f"{self.manifest.name} [{instance_name_postfix}]"

    @property
    def instance_name_postfix(self) -> str | None:
        """Return a (default) instance name postfix for this provider instance."""
        return None

    def get_browse_root_item(self) -> BrowseFolder | MediaItemType:
        """Return this source's entry in the main Browse list."""
        path = f"{self.instance_id}://"
        return BrowseFolder(
            item_id="root", provider=self.domain, path=path, uri=path, name=self.name
        )

    @property
    @final
    def stage(self) -> ProviderStage:
        """Return the stage of this provider."""
        return self.manifest.stage

    def unload_with_error(self, error: str | Exception) -> None:
        """
        Unload this provider and record an error for the user to act on.

        :param error: The originating exception (preferred, so its error code and localized
            message are preserved) or a plain string for a generic error message.
        """
        self.mass.call_later(1, self.mass.unload_provider_with_error, self.instance_id, error)

    def to_dict(self) -> dict[str, Any]:
        """Return Provider(instance) as serializable dict."""
        return {
            "type": self.type.value,
            "domain": self.domain,
            "name": self.name,
            "instance_id": self.instance_id,
            "supported_features": [x.value for x in self.supported_features],
            "available": self.available,
            "is_streaming_provider": getattr(self, "is_streaming_provider", None),
            "supported_artist_types": [
                x.value for x in getattr(self, "supported_artist_types", ())
            ],
            # user id of the owner, None for anything but a music source with an owner
            "owner": (
                source_owner(self.mass, self.instance_id)
                if self.type == ProviderType.MUSIC
                else None
            ),
            "lookup_key": self.instance_id,  # include for backwards compatibility
        }

    def supports_feature(self, feature: ProviderFeature) -> bool:
        """Return True if this provider supports the given feature."""
        return feature in self.supported_features

    def check_feature(self, feature: ProviderFeature) -> None:
        """Check if this provider supports the given feature."""
        if not self.supports_feature(feature):
            raise UnsupportedFeaturedException(
                f"Provider {self.name} does not support feature {feature.name}"
            )

    @final
    def signal_provider_event(self, data: SerializableType, sub_scope: str | None = None) -> None:
        """
        Signal a custom provider event to all subscribers (e.g. connected clients).

        Emits a PROVIDER_EVENT with this provider's instance_id as object_id,
        optionally suffixed with /sub_scope to allow clients to distinguish
        multiple event streams from the same provider.

        :param data: The JSON serializable event payload, defined by the provider.
        :param sub_scope: Optional sub scope to append to the object_id.
        """
        object_id = f"{self.instance_id}/{sub_scope}" if sub_scope else self.instance_id
        self.mass.signal_event(EventType.PROVIDER_EVENT, object_id=object_id, data=data)

    @overload
    def get_config_value(
        self, key: str, default: _ConfigValueT, *, return_type: builtins.type[_ConfigValueT] = ...
    ) -> _ConfigValueT: ...

    @overload
    def get_config_value(
        self, key: str, default: ConfigValueType = ..., *, return_type: builtins.type[_ConfigValueT]
    ) -> _ConfigValueT: ...

    @overload
    def get_config_value(
        self, key: str, default: ConfigValueType = ..., *, return_type: None = ...
    ) -> ConfigValueType: ...

    def get_config_value(
        self,
        key: str,
        default: ConfigValueType = None,
        *,
        return_type: builtins.type[_ConfigValueT | ConfigValueType] | None = None,
    ) -> _ConfigValueT | ConfigValueType:
        """
        Return the current persisted config value for this provider.

        Falls back to the active config entry value or default when no value is persisted.

        :param key: The config key to retrieve.
        :param default: Value to return when the key is not present in the active config.
        :param return_type: Optional type hint for type inference (e.g., str, int, bool).
            Note: This parameter is used purely for static type checking and does not
            perform runtime type validation. Callers are responsible for ensuring the
            specified type matches the actual config value type.
        """
        if (entry := self.config.values.get(key)) is None:
            return self.config.get_value(key, default)
        if entry.type in UI_ONLY:
            # a display-only entry holds label text rather than a value, so reading
            # through it would shadow the caller's default
            return default
        value = self.mass.config.get_raw_provider_config_value(self.instance_id, key)
        if value is None:
            return self.config.get_value(key, default)
        if entry.type == ConfigEntryType.SECURE_STRING:
            assert isinstance(value, str)
            return self.mass.config.decrypt_string(value)
        return value

    def get_setup_value(self, key: str, default: ConfigValueType = None) -> ConfigValueType:
        """
        Return a value collected by this provider's setup flow (from setup_data).

        Encrypted (string) values are decrypted transparently. When the key is not
        present in setup_data, the active config entry value or the given default is
        returned.

        :param key: The setup data key to retrieve.
        :param default: Value to return when the key is not present anywhere.
        """
        setup_data = self.mass.config.get(f"{CONF_PROVIDERS}/{self.instance_id}/setup_data") or {}
        if key in setup_data:
            value = setup_data[key]
            return self.mass.config.decrypt_string(value) if isinstance(value, str) else value
        return self.get_config_value(key, default)

    def _update_setup_data(self, key: str, value: ConfigValueType, immediate: bool = True) -> None:
        """
        Update a single setup_data value for this provider (e.g. a rotated auth token).

        :param key: The setup data key to update.
        :param value: The new value; strings are encrypted at rest.
        :param immediate: Persist to disk right away (the default) instead of on the
            debounced save timer, so a critical value survives a crash.
        """
        if not self.mass.config.get(f"{CONF_PROVIDERS}/{self.instance_id}"):
            # only allow setting setup data if the main config entry exists
            msg = f"Invalid provider instance: {self.instance_id}"
            raise KeyError(msg)
        stored_value = self.mass.config.encrypt_string(value) if isinstance(value, str) else value
        self.mass.config.set(
            f"{CONF_PROVIDERS}/{self.instance_id}/setup_data/{key}",
            stored_value,
            immediate=immediate,
        )
        # keep the in-memory config copy in sync with storage
        self.config.setup_data[key] = stored_value

    def _update_config_value(
        self, key: str, value: ConfigValueType, encrypted: bool = False, immediate: bool = False
    ) -> None:
        """
        Update a config value.

        :param immediate: Persist to disk right away instead of on the debounced save timer;
            use for critical values (e.g. a rotated auth token) that must survive a crash.
        """
        self.mass.config.set_raw_provider_config_value(
            self.instance_id, key, value, encrypted=encrypted, immediate=immediate
        )
        if (entry := self.config.values.get(key)) is not None:
            entry.value = self.mass.config.get_raw_provider_config_value(self.instance_id, key)

    def _set_log_level_from_config(self, config: ProviderConfig) -> None:
        """Set log level from config."""
        mass_logger = logging.getLogger(MASS_LOGGER_NAME)
        # self.name is only available after async_init. Otherwise we run into a race condition.
        # see https://github.com/music-assistant/support/issues/4801
        logging_name = self.domain
        if getattr(self, "available", False):
            # async_init completed
            logging_name = self.name
        self.logger = mass_logger.getChild(logging_name)
        # fall back to the entry's own default: a config that reaches us without its
        # entries resolved must not take the whole provider down over a log level
        log_level = str(config.get_value(CONF_LOG_LEVEL) or "GLOBAL")
        if log_level == "GLOBAL":
            self.logger.setLevel(mass_logger.level)
        else:
            self.logger.setLevel(log_level)
        self.logger.debug("Log level configured to %s", log_level)
