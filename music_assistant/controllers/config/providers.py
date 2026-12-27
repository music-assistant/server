"""Provider configuration handling for the ConfigController."""

from __future__ import annotations

import asyncio
import builtins
import logging
from typing import TYPE_CHECKING, Any, cast, overload

import shortuuid
from music_assistant_models.auth import Scope, UserRole, UserSummary
from music_assistant_models.config_entries import (
    ConfigActionResult,
    ConfigEntry,
    ConfigValueOption,
    ConfigValueType,
    ProviderAccess,
    ProviderConfig,
    ProviderError,
)
from music_assistant_models.enums import (
    ConfigEntryType,
    EventType,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
    SharedPlayback,
)
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidDataError,
)

from music_assistant.constants import (
    CONF_ENTRY_LIBRARY_SYNC_ALBUM_TRACKS,
    CONF_ENTRY_LIBRARY_SYNC_ALBUMS,
    CONF_ENTRY_LIBRARY_SYNC_ARTISTS,
    CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS,
    CONF_ENTRY_LIBRARY_SYNC_BACK,
    CONF_ENTRY_LIBRARY_SYNC_DELETIONS,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLIST_TRACKS,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS,
    CONF_ENTRY_LIBRARY_SYNC_PODCASTS,
    CONF_ENTRY_LIBRARY_SYNC_RADIOS,
    CONF_ENTRY_LIBRARY_SYNC_TRACKS,
    CONF_ENTRY_TAKE_OVER_PLAYBACK,
    CONF_PLAYER_PROTOCOLS,
    CONF_PROVIDERS,
    DEFAULT_PROVIDER_CONFIG_ENTRIES,
)
from music_assistant.controllers.config.constants import BASE_KEYS, _ConfigValueT
from music_assistant.controllers.config.helpers import (
    _mask_encrypted,
    _provider_status,
    _raw_config_to_store,
    _reject_encrypted_values,
    _unavailable_provider_config,
    _with_translation_owner,
)
from music_assistant.helpers.action_result import checked_action_result
from music_assistant.helpers.api import api_command
from music_assistant.helpers.provider_access import (
    source_access,
    source_owner,
    visible_music_sources,
)
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant_models.auth import User
    from music_assistant_models.provider import ProviderManifest

    from music_assistant import MusicAssistant
    from music_assistant.models.provider import Provider


LOGGER = logging.getLogger(__name__)


class ProviderConfigMixin:
    """Mixin providing provider configuration handling for the ConfigController."""

    # Type hints for attributes/methods provided by the class this mixin is used with
    if TYPE_CHECKING:
        mass: MusicAssistant

        def get(self, key: str, default: Any = None) -> Any: ...  # noqa: D102

        def set(self, key: str, value: Any, immediate: bool = False) -> None: ...  # noqa: D102

        def save(self, immediate: bool = False) -> None: ...  # noqa: D102

        def set_default(self, key: str, default_value: Any) -> None: ...  # noqa: D102

        def remove(self, key: str) -> None: ...  # noqa: D102

        def encrypt_string(self, str_value: str) -> str: ...  # noqa: D102

        def decrypt_string(self, encrypted_str: str) -> str: ...  # noqa: D102

    @api_command("config/providers", required_scope=Scope.CONFIG_PROVIDERS_READ)
    async def get_provider_configs(
        self,
        provider_type: ProviderType | None = None,
        provider_domain: str | None = None,
        include_values: bool = False,
        include_unavailable: bool = False,
    ) -> list[ProviderConfig]:
        """
        Return all known provider configurations, optionally filtered by ProviderType.

        A caller that does not manage every music source is served only the music sources
        it may use.

        :param provider_type: Optionally only return providers of this type.
        :param provider_domain: Optionally only return providers of this domain.
        :param include_values: Include the resolved config entries of each provider.
        :param include_unavailable: Also return configs of providers that are no longer
            available, with status UNAVAILABLE and the reason in last_error.
        """
        raw_values = self.get(CONF_PROVIDERS, {})
        prov_entries = {x.domain for x in self.mass.get_provider_manifests()}
        visible_sources = self._visible_sources_for_caller()
        configs: list[ProviderConfig] = []
        for prov_conf in raw_values.values():
            if provider_type is not None and prov_conf["type"] != provider_type:
                continue
            if provider_domain is not None and prov_conf["domain"] != provider_domain:
                continue
            if self._is_hidden_source(prov_conf, visible_sources):
                continue
            # guard for deleted providers
            if prov_conf["domain"] not in prov_entries:
                if include_unavailable:
                    reason = self.mass.community_catalog.unavailable_reason(prov_conf["domain"])
                    configs.append(_unavailable_provider_config(prov_conf, reason))
                continue
            if include_values:
                # get_provider_config already stamps the derived status
                configs.append(await self.get_provider_config(prov_conf["instance_id"]))
                continue
            conf = cast("ProviderConfig", ProviderConfig.parse([], prov_conf))
            is_loaded = (
                self.mass.get_provider(conf.instance_id, return_unavailable=True) is not None
            )
            conf.status = _provider_status(conf, is_loaded)
            configs.append(conf)
        return configs

    @api_command("config/providers/get", required_scope=Scope.CONFIG_PROVIDERS_READ)
    async def get_provider_config(
        self, instance_id: str, include_unavailable: bool = False
    ) -> ProviderConfig:
        """
        Return configuration for a single provider.

        :param instance_id: The provider instance id.
        :param include_unavailable: Return the config of a provider that is no longer
            available, with status UNAVAILABLE and the reason in last_error, instead of
            raising KeyError.
        :raises InsufficientPermissions: The caller may not use this music source.
        """
        if raw_conf := self.get(f"{CONF_PROVIDERS}/{instance_id}", {}):
            self._ensure_source_visible(raw_conf)
            for prov in self.mass.get_provider_manifests():
                if prov.domain == raw_conf["domain"]:
                    break
            else:
                if include_unavailable:
                    reason = self.mass.community_catalog.unavailable_reason(raw_conf["domain"])
                    return _unavailable_provider_config(raw_conf, reason)
                msg = f"Unknown provider domain: {raw_conf['domain']}"
                raise KeyError(msg)
            config_entries = await self.get_provider_config_entries(instance_id)
            conf = cast("ProviderConfig", ProviderConfig.parse(config_entries, raw_conf))
            is_loaded = self.mass.get_provider(instance_id, return_unavailable=True) is not None
            conf.status = _provider_status(conf, is_loaded)
            return conf
        msg = f"No config found for provider id {instance_id}"
        raise KeyError(msg)

    @overload
    async def get_provider_config_value(
        self,
        instance_id: str,
        key: str,
        *,
        default: _ConfigValueT,
        return_type: type[_ConfigValueT] = ...,
    ) -> _ConfigValueT: ...

    @overload
    async def get_provider_config_value(
        self,
        instance_id: str,
        key: str,
        *,
        default: ConfigValueType = ...,
        return_type: type[_ConfigValueT] = ...,
    ) -> _ConfigValueT: ...

    @overload
    async def get_provider_config_value(
        self,
        instance_id: str,
        key: str,
        *,
        default: ConfigValueType = ...,
        return_type: None = ...,
    ) -> ConfigValueType: ...

    @api_command("config/providers/get_value", required_scope=Scope.CONFIG_PROVIDERS_READ)
    async def get_provider_config_value(
        self,
        instance_id: str,
        key: str,
        *,
        default: ConfigValueType = None,
        return_type: type[_ConfigValueT | ConfigValueType] | None = None,
    ) -> _ConfigValueT | ConfigValueType:
        """
        Return single configentry value for a provider.

        :param instance_id: The provider instance ID.
        :param key: The config key to retrieve.
        :param default: Optional default value to return if key is not found.
        :param return_type: Optional type hint for type inference (e.g., str, int, bool).
            Note: This parameter is used purely for static type checking and does not
            perform runtime type validation. Callers are responsible for ensuring the
            specified type matches the actual config value type.
        :raises InsufficientPermissions: The caller may not use this music source.
        """
        self._ensure_source_visible(self.get(f"{CONF_PROVIDERS}/{instance_id}"))
        # prefer stored value so we don't have to retrieve all config entries every time
        if (raw_value := self.get_raw_provider_config_value(instance_id, key)) is not None:
            return _mask_encrypted(raw_value)
        conf = await self.get_provider_config(instance_id)
        if key not in conf.values:
            if default is not None:
                return default
            msg = f"Config key {key} not found for provider {instance_id}"
            raise KeyError(msg)
        return _mask_encrypted(
            conf.values[key].value
            if conf.values[key].value is not None
            else conf.values[key].default_value
        )

    @api_command("config/providers/get_entries", required_scope=Scope.CONFIG_PROVIDERS_READ)
    async def get_provider_config_entries(self, instance_id: str) -> list[ConfigEntry]:
        """
        Return the config (options) entries for an existing provider instance.

        Options are resolved from the loaded provider instance (from its current config
        and capabilities). When the instance is not loaded, only the server-injected
        default entries are returned - the frontend surfaces the load error and a
        Reconfigure action for a failed provider instead of an editable options form.

        :param instance_id: The provider instance id.
        :raises InsufficientPermissions: The caller may not use this music source.
        """
        raw_conf = self.get(f"{CONF_PROVIDERS}/{instance_id}")
        self._ensure_source_visible(raw_conf)
        provider = self.mass.get_provider(instance_id, return_unavailable=True)
        if provider and provider.instance_id == instance_id:
            return await self._resolve_provider_config_entries(provider)
        # not loaded: feature-derived and provider-specific entries can't be computed
        # without the instance, so only the server defaults are returned
        owner = f"provider.{raw_conf['domain']}" if raw_conf else "common"
        return _with_translation_owner(list(DEFAULT_PROVIDER_CONFIG_ENTRIES), owner)

    @api_command("config/providers/invoke_action", required_scope=Scope.CONFIG_PROVIDERS_OWN)
    async def invoke_provider_config_action(
        self, instance_id: str, action: str
    ) -> list[ConfigEntry] | ConfigActionResult:
        """
        Run a one-shot action button from a provider's options.

        A ``ConfigActionResult`` holds the outcome to report to the user; an empty list
        means the action ran with nothing to report; a non-empty list holds the entries
        the options page should re-render with. A caller that does not manage every
        music source may only do this on a music source it owns.

        :param instance_id: The provider instance id (must be loaded).
        :param action: The action id of the pressed button.
        """
        self._check_provider_manage_permission(instance_id)
        provider = self.mass.get_provider(instance_id, return_unavailable=True)
        if provider is None:
            msg = f"Provider {instance_id} is not loaded"
            raise ActionUnavailable(msg)
        if (result := await provider.handle_config_action(action)) is None:
            return []
        if isinstance(result, ConfigActionResult):
            result.translation_owner = result.translation_owner or f"provider.{provider.domain}"
            return checked_action_result(provider, result)
        return self._wrap_provider_config_entries(provider, result)

    def seed_stored_config_values(self, config: ProviderConfig) -> None:
        """
        Seed a load-time config with its stored raw values so construction-time reads work.

        The provider's real (typed) options entries are only resolvable once the instance
        exists (get_config_entries is an instance method), so the config built for load only
        carries the server defaults. A provider may however read its stored option values
        already in ``setup``/``__init__``; this adds those stored values as passthrough
        entries so those reads see them. ``rehydrate_provider_config`` then replaces the
        config with the fully-typed entries before async init.

        :param config: The (load-time) provider config to seed in place.
        """
        raw_conf = self.get(f"{CONF_PROVIDERS}/{config.instance_id}") or {}
        for key, value in (raw_conf.get("values") or {}).items():
            if key in config.values:
                continue
            config.values[key] = ConfigEntry(key=key, type=ConfigEntryType.STRING, value=value)

    async def rehydrate_provider_config(self, provider: Provider) -> None:
        """
        Repopulate a freshly-instantiated provider's config with its full declared entries.

        Called during load right after the instance is created: the provider's options
        entries can only be resolved once the instance exists, so the config the instance
        was constructed with (built from the server defaults only, since the instance was
        not yet loaded) is re-parsed against the full entry set here - before validation
        and async init, so get_config_value reads see the stored values.

        :param provider: The freshly instantiated provider whose config to rehydrate.
        """
        raw_conf = self.get(f"{CONF_PROVIDERS}/{provider.instance_id}")
        if not raw_conf:
            return
        entries = await self._resolve_provider_config_entries(provider)
        provider.config = cast("ProviderConfig", ProviderConfig.parse(entries, raw_conf))

    @api_command("config/providers/save", required_scope=Scope.CONFIG_PROVIDERS_OWN)
    async def save_provider_config(
        self,
        provider_domain: str,
        values: dict[str, ConfigValueType],
        instance_id: str | None = None,
    ) -> ProviderConfig:
        """
        Save changes to an existing Provider(instance) config.

        Adding a new instance goes exclusively through the setup flow
        (``config/providers/setup``); this endpoint only updates an existing instance.
        A caller that does not manage every music source may only update a music
        source it owns.

        :param provider_domain: Domain of the provider (retained for API compatibility).
        :param values: The raw values for config entries to store/update.
        :param instance_id: The existing provider instance to update (required).
        """
        if instance_id is None:
            msg = "Adding a provider is only possible through the setup flow"
            raise ValueError(msg)
        self._check_provider_manage_permission(instance_id)
        _reject_encrypted_values(values)
        config = await self._update_provider_config(instance_id, values)
        # return full config, just in case
        return await self.get_provider_config(config.instance_id)

    @api_command("config/providers/set_access", required_scope=Scope.CONFIG_PROVIDERS_OWN)
    async def set_provider_access(
        self,
        instance_id: str,
        sharing: ProviderSharing,
        owner: str | None = None,
        shared_users: list[str] | None = None,
        shared_playback: SharedPlayback | None = None,
    ) -> ProviderConfig:
        """
        Set who owns a music source and who else may use it.

        An admin may set this for any music source; any other caller may only change the
        sharing of a source it owns. The owner and the users on the share list keep their
        place while their account is disabled. A source without an owner must be shared
        with someone, as nobody could use it otherwise, and an account without an owner can
        not be kept to its owner.

        :param instance_id: The music source (provider instance) to set the access of.
        :param sharing: Who, besides its owner, may use the source.
        :param owner: User id of the member owning the source, None for a source of the whole home.
        :param shared_users: The user ids the source is shared with, SELECTED sharing only.
        :param shared_playback: When an account of a streaming service plays for the users it
            is shared with, None to leave that as it is.
        """
        raw_conf = self.get(f"{CONF_PROVIDERS}/{instance_id}")
        if not raw_conf:
            msg = f"No config found for provider id {instance_id}"
            raise KeyError(msg)
        manifest = self.mass.get_provider_manifest(raw_conf["domain"])
        if manifest.type != ProviderType.MUSIC or manifest.builtin:
            raise InvalidDataError(
                f"{manifest.name} is always available to everyone",
                translation_key="source_available_to_everyone",
                translation_args=[manifest.name],
            )
        user, manages_all_sources = self._access_caller()
        current = source_access(self.mass, instance_id)
        current_owner = current.owner if current else None
        if user is not None and not manages_all_sources:
            if current_owner is None:
                raise InsufficientPermissions(
                    "Only an administrator can manage a music source that has no owner",
                    translation_key="source_no_owner_admin_only",
                )
            if current_owner != user.user_id:
                raise InsufficientPermissions(
                    "Only the owner of a music source may share it",
                    translation_key="source_sharing_owner_only",
                )
            if owner != user.user_id:
                raise InsufficientPermissions(
                    "Only an administrator can change who owns a music source",
                    translation_key="source_owner_change_admin_only",
                )
        # a user already on the record keeps its place while its account is disabled, so
        # enabling the account again restores its access to the source
        if owner is not None:
            await self._validate_source_owner(owner, on_record=owner == current_owner)
        shared: list[str] = []
        if sharing == ProviderSharing.SELECTED:
            current_shared = set(current.shared_users) if current else set()
            for user_id in dict.fromkeys(shared_users or []):
                if user_id == owner:
                    continue
                await self._validate_access_user(user_id, on_record=user_id in current_shared)
                shared.append(user_id)
        if owner is None and (
            sharing == ProviderSharing.PRIVATE
            or (sharing == ProviderSharing.SELECTED and not shared)
        ):
            raise InvalidDataError(
                "A music source without an owner must be shared with someone",
                translation_key="source_no_owner_must_be_shared",
            )
        if shared_playback is None:
            shared_playback = current.shared_playback if current else SharedPlayback.WITHOUT_OWN
        if owner is None and shared_playback == SharedPlayback.NEVER:
            raise InvalidDataError(
                "A music source without an owner must play for the users it is shared with",
                translation_key="source_no_owner_must_play",
            )
        access = ProviderAccess(
            owner=owner,
            sharing=sharing,
            shared_users=shared,
            shared_playback=shared_playback,
        )
        self.set(f"{CONF_PROVIDERS}/{instance_id}/access", access.to_dict())
        self.save(immediate=True)
        provider = self.mass.get_provider(instance_id, return_unavailable=True)
        if provider and provider.instance_id == instance_id:
            # keep the loaded instance's config copy in sync with the stored record
            provider.config.access = access
        # the music sources of (other) users change with this, so let every client refresh
        self.mass.signal_event(EventType.PROVIDERS_UPDATED, data=self.mass.providers)
        return await self.get_provider_config(instance_id)

    @api_command(
        "config/providers/share_candidates",
        required_scope=(Scope.CONFIG_PROVIDERS_OWN, Scope.LIBRARY_WRITE),
    )
    async def get_share_candidates(self, include_guests: bool = False) -> list[UserSummary]:
        """
        Return the users a music source or playlist can be shared with.

        Every enabled member and the Home Assistant system user are listed, without their role
        or settings. Guests are left out unless requested.

        :param include_guests: Include guest accounts as sharing recipients.
        """
        return [
            UserSummary.from_user(user)
            for user in await self.mass.webserver.auth.list_users()
            if user.enabled and (include_guests or user.role != UserRole.GUEST)
        ]

    def release_user_sources(self, user_id: str) -> None:
        """
        Release the music sources of a user that no longer exists.

        The sources it owned keep their sharing but lose their owner, so a private source
        is visible to nobody until an admin sets its access. The user is dropped from the
        share list of every other source.

        :param user_id: Id of the removed user.
        """
        released = False
        for instance_id, raw_conf in self.get(CONF_PROVIDERS, {}).items():
            if (raw_access := raw_conf.get("access")) is None:
                continue
            try:
                access = ProviderAccess.from_dict(raw_access)
            except ValueError, TypeError:
                # a record that can not be read is left for the admin to repair
                LOGGER.warning("Skipping the unreadable access record of %s", instance_id)
                continue
            if access.owner != user_id and user_id not in access.shared_users:
                continue
            if access.owner == user_id:
                access.owner = None
            access.shared_users = [x for x in access.shared_users if x != user_id]
            self.set(f"{CONF_PROVIDERS}/{instance_id}/access", access.to_dict())
            released = True
        if not released:
            return
        self.save(immediate=True)
        self.mass.signal_event(EventType.PROVIDERS_UPDATED, data=self.mass.providers)

    @api_command("config/providers/remove", required_scope=Scope.CONFIG_PROVIDERS_OWN)
    async def remove_provider_config(self, instance_id: str) -> None:
        """
        Remove a provider instance and its config.

        A caller that does not manage every music source may only remove a music
        source it owns.

        :param instance_id: The provider instance to remove.
        """
        conf_key = f"{CONF_PROVIDERS}/{instance_id}"
        existing = self.get(conf_key)
        if not existing:
            msg = f"Provider {instance_id} does not exist"
            raise KeyError(msg)
        self._check_provider_manage_permission(instance_id)
        # no manifest means the provider is no longer available, its config can still go
        prov_manifest = next(
            (x for x in self.mass.get_provider_manifests() if x.domain == existing["domain"]),
            None,
        )
        if prov_manifest is not None and prov_manifest.builtin:
            msg = f"Builtin provider {prov_manifest.name} can not be removed."
            raise RuntimeError(msg)
        self.remove(conf_key)
        self._store_default_names(existing["domain"])
        await self.mass.unload_provider(instance_id, True)
        if existing["type"] == "music":
            # rewrite shortcuts before cleanup removes the items they point at
            await self.mass.music.cleanup_provider_shortcuts(instance_id)
            await self.mass.music.cleanup_provider(instance_id)
            await self.mass.music.cleanup_library_shortcuts()
        if existing["type"] == "metadata":
            await self.mass.music.cleanup_provider_images(instance_id)
        if existing["type"] == "player":
            # the protocols of this provider were detached by unload_provider. Their
            # configs go with it; a player only when it has no other protocol left
            for protocol_id, protocol_conf in list(self.get(CONF_PLAYER_PROTOCOLS, {}).items()):
                if isinstance(protocol_conf, dict) and protocol_conf.get("provider") == instance_id:
                    await self.mass.players.remove_protocol(protocol_id)

    async def remove_provider_config_value(self, instance_id: str, key: str) -> None:
        """Remove/reset single Provider config value."""
        conf_key = f"{CONF_PROVIDERS}/{instance_id}/values/{key}"
        existing = self.get(conf_key)
        if not existing:
            return
        self.remove(conf_key)

    def set_provider_default_name(self, instance_id: str, default_name: str) -> None:
        """
        Set (or update) the default name for a provider.

        Does nothing when the config of the provider no longer exists.

        :param instance_id: The instance id of the provider.
        :param default_name: The default name to store.
        """
        conf_key = f"{CONF_PROVIDERS}/{instance_id}"
        # a write to a removed config would bring it back as a config without a domain
        if not self.get(conf_key):
            return
        self.set(f"{conf_key}/default_name", default_name)

    def update_provider_last_error(self, instance_id: str, error: ProviderError | None) -> None:
        """
        Persist (or clear) a provider's last_error.

        Only writes if the provider config still exists; this avoids re-creating a
        config entry that was removed while a load was still in flight, which would
        leave a stub entry without a domain. See #5728.
        """
        conf_key = f"{CONF_PROVIDERS}/{instance_id}"
        if not self.get(conf_key):
            return
        self.set(f"{conf_key}/last_error", error.to_dict() if error else None)

    async def create_builtin_provider_config(self, provider_domain: str) -> bool:
        """
        Create builtin ProviderConfig, returning False if the provider already has one.

        This is meant as helper to create default configs for builtin/default providers.
        Called by the server initialization code which load all providers at startup.

        The config is created with empty values (the options entries can only be resolved
        once the instance is loaded); validation happens at load time.
        """
        for _ in await self.get_provider_configs(provider_domain=provider_domain):
            # return if there is already any config
            return False
        for prov in self.mass.get_provider_manifests():
            if prov.domain == provider_domain:
                manifest = prov
                break
        else:
            msg = f"Unknown provider domain: {provider_domain}"
            raise KeyError(msg)
        if manifest.multi_instance:
            instance_id = f"{manifest.domain}--{shortuuid.random(8)}"
        else:
            instance_id = manifest.domain
        default_config = cast(
            "ProviderConfig",
            ProviderConfig.parse(
                DEFAULT_PROVIDER_CONFIG_ENTRIES,
                {
                    "type": manifest.type.value,
                    "domain": manifest.domain,
                    "instance_id": instance_id,
                    "name": manifest.name,
                    "values": {},
                },
            ),
        )
        conf_key = f"{CONF_PROVIDERS}/{default_config.instance_id}"
        self.set_default(conf_key, default_config.to_raw())
        return True

    if TYPE_CHECKING:
        # Overload for when default is provided - return type matches default type
        @overload
        def get_raw_provider_config_value(
            self, provider_instance: str, key: str, default: _ConfigValueT
        ) -> _ConfigValueT: ...

        # Overload for when no default is provided - return ConfigValueType | None
        @overload
        def get_raw_provider_config_value(
            self, provider_instance: str, key: str, default: None = None
        ) -> ConfigValueType | None: ...

    def get_raw_provider_config_value(
        self, provider_instance: str, key: str, default: ConfigValueType = None
    ) -> ConfigValueType:
        """
        Return (raw) single config(entry) value for a provider.

        Note that this only returns the stored value without any validation or default.
        """
        return cast(
            "ConfigValueType",
            self.get(
                f"{CONF_PROVIDERS}/{provider_instance}/values/{key}",
                self.get(f"{CONF_PROVIDERS}/{provider_instance}/{key}", default),
            ),
        )

    def get_provider_setup_value(
        self, instance_id: str, key: str, default: ConfigValueType = None
    ) -> ConfigValueType:
        """
        Return a single (decrypted) setup_data value for a provider from storage.

        Returns the given default when the key is not present in setup_data.
        Works without a loaded provider instance.

        :param instance_id: The provider instance ID.
        :param key: The setup data key to retrieve.
        :param default: Value to return when the key is not present in setup_data.
        """
        setup_data = self.get(f"{CONF_PROVIDERS}/{instance_id}/setup_data") or {}
        if key not in setup_data:
            return default
        value = cast("ConfigValueType", setup_data[key])
        if isinstance(value, str):
            return self.decrypt_string(value)
        return value

    def set_raw_provider_config_value(
        self,
        provider_instance: str,
        key: str,
        value: ConfigValueType,
        encrypted: bool = False,
        immediate: bool = False,
    ) -> None:
        """
        Set (raw) single config(entry) value for a provider.

        Note that this only stores the (raw) value without any validation or default.
        When immediate is set the value is flushed to disk right away instead of on the
        debounced save timer, so a critical value (e.g. a rotated auth token) is not lost
        if the process is killed within the debounce window.
        """
        if not self.get(f"{CONF_PROVIDERS}/{provider_instance}"):
            # only allow setting raw values if main entry exists
            msg = f"Invalid provider_instance: {provider_instance}"
            raise KeyError(msg)
        if encrypted:
            if not isinstance(value, str):
                msg = f"Cannot encrypt non-string value for key {key}"
                raise ValueError(msg)
            value = self.encrypt_string(value)
        if key in BASE_KEYS:
            self.set(f"{CONF_PROVIDERS}/{provider_instance}/{key}", value, immediate=immediate)
            return
        self.set(f"{CONF_PROVIDERS}/{provider_instance}/values/{key}", value, immediate=immediate)
        # also update the loaded provider's in-place config copy so object-local value
        # reads stay in sync with raw writes; include unavailable instances, since values
        # like a rotated auth token can be written while the provider is temporarily
        # unavailable and its copy must not lag behind the stored value
        if (provider := self.mass.get_provider(provider_instance, return_unavailable=True)) and (
            entry := provider.config.values.get(key)
        ):
            entry.value = value

    def can_add_provider(self, manifest: ProviderManifest) -> bool:
        """
        Return whether the calling user may add an instance of the given provider.

        :param manifest: The manifest of the provider.
        """
        user, manages_all_sources = self._access_caller()
        if user is None or manages_all_sources:
            return True
        # a member may only add what becomes a music source of its own: a music
        # service that allows more than one account and lets members set it up
        return (
            manifest.type == ProviderType.MUSIC
            and not manifest.builtin
            and manifest.multi_instance
            and manifest.self_service
        )

    def can_manage_provider(self, instance_id: str) -> bool:
        """
        Return whether the calling user may manage the given provider instance.

        A user who manages every music source may manage every provider; anyone else may
        manage the music sources they own.

        :param instance_id: The provider instance.
        """
        user, manages_all_sources = self._access_caller()
        return (
            user is None
            or manages_all_sources
            or source_owner(self.mass, instance_id) == user.user_id
        )

    def own_provider_domains(self) -> builtins.set[str]:
        """
        Return the domains of the providers the calling user has set up.

        A user who manages every music source has all that is set up; anyone else has the
        music sources they own.
        """
        user, manages_all_sources = self._access_caller()
        raw_confs: dict[str, dict[str, Any]] = self.get(CONF_PROVIDERS, {})
        if user is None or manages_all_sources:
            return {raw_conf["domain"] for raw_conf in raw_confs.values()}
        return {
            raw_conf["domain"]
            for instance_id, raw_conf in raw_confs.items()
            if source_owner(self.mass, instance_id) == user.user_id
        }

    @api_command("config/providers/reload", required_scope=Scope.CONFIG_PROVIDERS_OWN)
    async def _reload_provider(self, instance_id: str) -> None:
        """
        Reload a provider instance.

        A caller that does not manage every music source may only reload a music
        source it owns.

        :param instance_id: The provider instance to reload.
        """
        try:
            config = await self.get_provider_config(instance_id)
        except KeyError:
            # Edge case: Provider was removed before we could reload it
            return
        self._check_provider_manage_permission(instance_id)
        await self.mass.load_provider_config(config)

    async def _update_provider_config(
        self,
        instance_id: str,
        values: dict[str, ConfigValueType],
        also_offer: dict[str, ConfigValueOption] | None = None,
    ) -> ProviderConfig:
        """Update ProviderConfig, also accepting the choices in also_offer for their entries."""
        config = await self.get_provider_config(instance_id)
        for key, option in (also_offer or {}).items():
            entry = config.values.get(key)
            # an entry without options takes any value already
            if entry and entry.options and option.value not in {o.value for o in entry.options}:
                entry.options = [*entry.options, option]
        conf_key = f"{CONF_PROVIDERS}/{config.instance_id}"
        stored_values = (self.get(conf_key) or {}).get("values", {})
        changed_keys = config.update(values)
        raw_conf = _raw_config_to_store(config, stored_values, values)
        prov_instance = self.mass.get_provider(instance_id)
        available = prov_instance.available if prov_instance else False
        if not changed_keys and (config.enabled == available):
            if raw_conf["values"] != stored_values:
                # only the storage changed, not the config: nothing to apply
                self.set(conf_key, raw_conf)
            return config
        if not config.enabled:
            prov_manifest = self.mass.get_provider_manifest(config.domain)
            if not prov_manifest.allow_disable:
                raise InvalidDataError(
                    f"{prov_manifest.name} cannot be disabled",
                    translation_key="provider_can_not_be_disabled",
                    translation_args=[prov_manifest.name],
                )
        # validate the new config
        config.validate()
        # save the config first to prevent issues when the
        # provider wants to manipulate the config during load
        self.set(conf_key, raw_conf)
        try:
            if config.enabled and prov_instance and available:
                # update config for existing/loaded provider instance
                await prov_instance.update_config(config, changed_keys)
                # push instance name to config (to persist it if it was autogenerated)
                if prov_instance.default_name != config.default_name:
                    self.set_provider_default_name(
                        prov_instance.instance_id, prov_instance.default_name
                    )
                if "name" in changed_keys:
                    # signal providers updated so frontends refresh the provider name
                    self.mass.signal_event(EventType.PROVIDERS_UPDATED, data=self.mass.providers)
            elif config.enabled:
                # provider is enabled but not available, try to load it
                await self.mass.load_provider_config(config)
            else:
                # disable provider
                # also unload any other providers dependent of this provider
                for dep_prov in self.mass.providers:
                    if dep_prov.manifest.depends_on == config.domain:
                        await self.mass.unload_provider(dep_prov.instance_id)
                await self.mass.unload_provider(config.instance_id)
                # For player providers, unload_provider should have removed all its players by now
        finally:
            if "enabled" in changed_keys:
                # what ranks among the protocols of a player follows the user's switch, also
                # for a provider that is not loaded
                self.mass.players.schedule_protocol_roles_of_provider(config.instance_id)
        return config

    async def _create_provider_instance(
        self,
        provider_domain: str,
        values: dict[str, ConfigValueType],
        setup_data: dict[str, Any] | None = None,
    ) -> ProviderConfig:
        """
        Create, persist and load a new provider instance.

        Shared creation tail used by both the provider config save path and the
        setup flow finish path. The created config is removed again when loading
        the provider with it fails.

        :param provider_domain: Domain of the provider to create an instance of.
        :param values: The raw values for the (options) config entries.
        :param setup_data: Optional setup flow data (pre-encrypted) to store on the config.
        """
        for prov in self.mass.get_provider_manifests():
            if prov.domain == provider_domain:
                manifest = prov
                break
        else:
            msg = f"Unknown provider domain: {provider_domain}"
            raise KeyError(msg)
        # create new provider config with given values
        existing = {
            x.instance_id for x in await self.get_provider_configs(provider_domain=provider_domain)
        }
        # determine instance id based on previous configs
        if existing and not manifest.multi_instance:
            msg = f"Provider {manifest.name} does not support multiple instances"
            raise ValueError(msg)
        if manifest.multi_instance:
            instance_id = f"{manifest.domain}--{shortuuid.random(8)}"
        else:
            instance_id = manifest.domain
        # Create the config with only the server-default entries (no provider options: those
        # can only be resolved once the instance is loaded, since get_config_entries is an
        # instance method). The defaults carry the log-level entry the provider reads in
        # __init__; the passed values are persisted raw and full validation is deferred to
        # load time (see _load_provider -> rehydrate_provider_config). Setup flows collect
        # their input into setup_data.
        access = self._access_for_new_instance(manifest)
        config = cast(
            "ProviderConfig",
            ProviderConfig.parse(
                DEFAULT_PROVIDER_CONFIG_ENTRIES,
                {
                    "type": manifest.type.value,
                    "domain": manifest.domain,
                    "instance_id": instance_id,
                    "default_name": manifest.name,
                    "values": values,
                    "setup_data": setup_data or {},
                    "access": access.to_dict() if access else None,
                },
            ),
        )
        # save the config first to prevent issues when the
        # provider wants to manipulate the config during load
        conf_key = f"{CONF_PROVIDERS}/{config.instance_id}"
        raw_conf = config.to_raw()
        # to_raw rebuilds values from the (currently empty) declared entries, so persist
        # the raw values explicitly to keep any values passed by the caller
        raw_conf["values"] = values
        self.set(conf_key, raw_conf)
        # try to load the provider
        try:
            await self.mass.load_provider_config(config)
        except asyncio.CancelledError:
            # a cancelled load (e.g. an aborted setup flow) must not leave a
            # half-created config behind either
            self.remove(conf_key)
            raise
        except Exception:
            # loading failed, remove config
            self.remove(conf_key)
            raise
        finally:
            self._store_default_names(provider_domain)
        if manifest.type == ProviderType.MUSIC:
            # correct any multi-instance provider mappings
            self.mass.music.queue_provider_mapping_correction_task()
        return config

    def _store_default_names(self, domain: str) -> None:
        """
        Store the default name of every loaded instance of a provider domain.

        The default name of an instance depends on how many instances its domain has, so it
        changes when an instance of that domain is added or removed.

        :param domain: The provider domain.
        """
        for provider in self.mass.providers:
            conf_key = f"{CONF_PROVIDERS}/{provider.instance_id}"
            # an instance whose config was removed no longer counts as an instance of its
            # domain, so it has no default name to compute
            if provider.domain != domain or not self.get(conf_key):
                continue
            default_name = provider.default_name
            if self.get(f"{conf_key}/default_name") != default_name:
                self.set_provider_default_name(provider.instance_id, default_name)

    def _access_caller(self) -> tuple[User | None, bool]:
        """Return the calling user (None when internal) and whether it manages all sources."""
        # imported here: the webserver helpers pull in the full auth stack,
        # which must not be imported with the config controller at startup
        from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
            get_current_user,
            has_scope,
        )

        user = get_current_user()
        # no user context means an internal (server-side) caller, which is trusted
        return user, user is None or has_scope(user, Scope.CONFIG_PROVIDERS_WRITE)

    def _visible_sources_for_caller(self) -> list[str] | None:
        """Return the music sources the calling user may see, None for no restriction."""
        user, manages_all_sources = self._access_caller()
        if user is None or manages_all_sources:
            return None
        return visible_music_sources(self.mass, user)

    @staticmethod
    def _is_hidden_source(raw_conf: dict[str, Any], visible_sources: list[str] | None) -> bool:
        """Return whether the raw config is a music source outside the given visible set."""
        return (
            visible_sources is not None
            and raw_conf["type"] == ProviderType.MUSIC
            and raw_conf["instance_id"] not in visible_sources
        )

    def _ensure_source_visible(self, raw_conf: dict[str, Any] | None) -> None:
        """Raise when the given raw config is a music source the caller may not use."""
        if raw_conf and self._is_hidden_source(raw_conf, self._visible_sources_for_caller()):
            instance_id = raw_conf["instance_id"]
            raise InsufficientPermissions(f"{instance_id} is not a music source of this user")

    def _access_for_new_instance(self, manifest: ProviderManifest) -> ProviderAccess | None:
        """Return the access record a newly created instance starts out with."""
        if manifest.type != ProviderType.MUSIC or manifest.builtin:
            return None
        user, manages_all_sources = self._access_caller()
        if user is None or manages_all_sources:
            # an admin (or the server itself) sets up a source for the whole home
            return None
        return ProviderAccess(owner=user.user_id, sharing=ProviderSharing.PRIVATE)

    def _check_provider_setup_permission(self, manifest: ProviderManifest) -> None:
        """Raise when the calling user may not add an instance of the given provider."""
        if not self.can_add_provider(manifest):
            raise InsufficientPermissions(
                f"The {Scope.CONFIG_PROVIDERS_WRITE.value} scope is required to add {manifest.name}"
            )

    def _check_provider_manage_permission(self, instance_id: str) -> None:
        """Raise when the calling user may not manage the given provider instance."""
        if not self.can_manage_provider(instance_id):
            raise InsufficientPermissions(
                f"The {Scope.CONFIG_PROVIDERS_WRITE.value} scope is required to manage "
                "a provider you do not own"
            )

    async def _validate_access_user(self, user_id: str, on_record: bool) -> User | None:
        """
        Return the user a music source may be shared with, or raise if it may not.

        :param user_id: The user to look up.
        :param on_record: Whether the user is already on the access record of the source; a
            disabled account is then accepted, and None is returned for it.
        """
        user = await self.mass.webserver.auth.get_user(user_id)
        if user is None and not on_record:
            raise InvalidDataError(
                f"Unknown or disabled user: {user_id}",
                translation_key="unknown_or_disabled_user",
                translation_args=[user_id],
            )
        return user

    async def _validate_source_owner(self, user_id: str, on_record: bool) -> None:
        """
        Raise when the given user can not own a music source.

        :param user_id: The user to look up.
        :param on_record: Whether the user already owns the source; a disabled account is
            then accepted.
        """
        # imported here: the webserver helpers pull in the full auth stack,
        # which must not be imported with the config controller at startup
        from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
            has_scope,
        )

        user = await self._validate_access_user(user_id, on_record)
        # config.providers.own is the scope a member needs to manage its own sources, so only a
        # role that holds it may own one (this matches the role-change guard in update_user_role)
        if user is not None and not has_scope(user, Scope.CONFIG_PROVIDERS_OWN):
            raise InvalidDataError(
                "This role can not own a music source.",
                translation_key="role_can_not_own_music_sources",
            )

    async def _resolve_provider_config_entries(self, provider: Provider) -> list[ConfigEntry]:
        """Return the full config-entry set for a (loaded) provider instance."""
        return self._wrap_provider_config_entries(provider, await provider.get_config_entries())

    def _wrap_provider_config_entries(
        self, provider: Provider, provider_entries: tuple[ConfigEntry, ...]
    ) -> list[ConfigEntry]:
        """Wrap a provider's own entries with the server defaults + feature-derived entries."""
        extra_entries = self._build_sync_entries(
            provider.manifest, provider.supported_features, provider
        )
        # only for an account that plays on one player at a time
        take_over_entries = (
            [CONF_ENTRY_TAKE_OVER_PLAYBACK]
            if isinstance(provider, MusicProvider) and provider.max_concurrent_streams == 1
            else []
        )
        all_entries = [
            *DEFAULT_PROVIDER_CONFIG_ENTRIES,
            *take_over_entries,
            *extra_entries,
            *provider_entries,
        ]
        return _with_translation_owner(all_entries, f"provider.{provider.domain}")

    def _build_sync_entries(
        self,
        manifest: Any,
        supported_features: builtins.set[ProviderFeature],
        provider: Any,
    ) -> list[ConfigEntry]:
        """Build sync-related ConfigEntry list based on provider features."""
        if manifest.type != ProviderType.MUSIC:
            return []
        extra_entries: list[ConfigEntry] = []
        # library sync settings
        if ProviderFeature.LIBRARY_ARTISTS in supported_features:
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_ARTISTS)
        if ProviderFeature.LIBRARY_ALBUMS in supported_features:
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_ALBUMS)
            if provider and isinstance(provider, MusicProvider) and provider.is_streaming_provider:
                extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_ALBUM_TRACKS)
        if ProviderFeature.LIBRARY_TRACKS in supported_features:
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_TRACKS)
        if ProviderFeature.LIBRARY_PLAYLISTS in supported_features:
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS)
            if provider and isinstance(provider, MusicProvider) and provider.is_streaming_provider:
                extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_PLAYLIST_TRACKS)
        if ProviderFeature.LIBRARY_AUDIOBOOKS in supported_features:
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS)
        if ProviderFeature.LIBRARY_PODCASTS in supported_features:
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_PODCASTS)
        if ProviderFeature.LIBRARY_RADIOS in supported_features:
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_RADIOS)
        # sync export settings
        if supported_features.intersection(
            {
                ProviderFeature.LIBRARY_ARTISTS_EDIT,
                ProviderFeature.LIBRARY_ALBUMS_EDIT,
                ProviderFeature.LIBRARY_TRACKS_EDIT,
                ProviderFeature.LIBRARY_PLAYLISTS_EDIT,
                ProviderFeature.LIBRARY_AUDIOBOOKS_EDIT,
                ProviderFeature.LIBRARY_PODCASTS_EDIT,
                ProviderFeature.LIBRARY_RADIOS_EDIT,
            }
        ):
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_BACK)
        if (
            provider
            and isinstance(provider, MusicProvider)
            and provider.is_streaming_provider
            and supported_features.intersection(
                {
                    ProviderFeature.LIBRARY_ARTISTS,
                    ProviderFeature.LIBRARY_ALBUMS,
                    ProviderFeature.LIBRARY_TRACKS,
                    ProviderFeature.LIBRARY_PLAYLISTS,
                    ProviderFeature.LIBRARY_AUDIOBOOKS,
                    ProviderFeature.LIBRARY_PODCASTS,
                    ProviderFeature.LIBRARY_RADIOS,
                }
            )
        ):
            extra_entries.append(CONF_ENTRY_LIBRARY_SYNC_DELETIONS)
        return extra_entries
