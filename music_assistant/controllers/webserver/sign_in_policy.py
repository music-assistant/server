"""The sign-in policy of the server: who may use a password, and what the login page opens."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Final

from music_assistant_models.auth import (
    AuthPolicy,
    AuthProviderType,
    SignInMethod,
    SignInOptions,
    UserRole,
)
from music_assistant_models.enums import EventType, ProviderType
from music_assistant_models.errors import InvalidDataError

from music_assistant.controllers.webserver.helpers.login_flow import AuthTransport
from music_assistant.controllers.webserver.identities import PASSKEY_SIGN_IN_METHOD_ID

if TYPE_CHECKING:
    from music_assistant.controllers.webserver.auth import AuthenticationManager

# Keys in the settings table of the auth database, an absent row means the default
PASSWORD_LOGIN_SETTING_KEY: Final = "policy.password_login_enabled"  # noqa: S105 - setting key
AUTO_LAUNCH_SETTING_KEY: Final = "policy.auto_launch_provider_id"
# Translation key of the reason that password sign-in can not be switched off
NO_ADMIN_IDENTITY: Final = "policy_no_admin_identity"
# Instance id of the auth provider that signs in the linked Home Assistant accounts
HASS_AUTH_INSTANCE_ID: Final = "hass_auth"
PASSKEY_SIGN_IN_METHOD: Final = SignInMethod(
    provider_id=PASSKEY_SIGN_IN_METHOD_ID,
    provider_type="passkey",
    name="Passkey",
    icon="mdi-fingerprint",
)


class SignInPolicyManager:
    """Holds the sign-in policy an administrator set and tells what is in force right now."""

    def __init__(self, auth: AuthenticationManager) -> None:
        """
        Initialize the sign-in policy manager.

        :param auth: The authentication manager that holds the users and the database.
        """
        self._auth = auth
        self._password_login_enabled = True
        self._auto_launch_provider_id: str | None = None
        self._fail_open_logged = False

    async def load(self) -> None:
        """Load the stored policy from the auth database."""
        password_row = await self._auth.database.get_row(
            "settings", {"key": PASSWORD_LOGIN_SETTING_KEY}
        )
        launch_row = await self._auth.database.get_row("settings", {"key": AUTO_LAUNCH_SETTING_KEY})
        self._password_login_enabled = not password_row or password_row["value"] != "0"
        self._auto_launch_provider_id = (launch_row["value"] or None) if launch_row else None

    async def get_policy(self) -> AuthPolicy:
        """
        Return the policy as an administrator set it, and whether passwords can be disabled.

        While password sign-in is disabled, the latter tells whether that is in force.
        """
        can_disable = await self._can_disable_password_login()
        return AuthPolicy(
            password_login_enabled=self._password_login_enabled,
            auto_launch_provider_id=self._auto_launch_provider_id,
            can_disable_password_login=can_disable,
            cannot_disable_reason=None if can_disable else NO_ADMIN_IDENTITY,
        )

    async def update_policy(
        self, password_login_enabled: bool, auto_launch_provider_id: str | None
    ) -> None:
        """
        Store a new policy.

        :param password_login_enabled: Let every user sign in with a password.
        :param auto_launch_provider_id: The id clients start a sign-in with of the auth provider
            that the login page opens right away, None for none.
        :raises InvalidDataError: If password sign-in can not be switched off right now, or
            another auth provider is chosen that is not loaded or does not sign in through the
            browser.
        """
        if (
            self._password_login_enabled
            and not password_login_enabled
            and not await self._can_disable_password_login()
        ):
            raise InvalidDataError(
                "No administrator can sign in without a password", translation_key=NO_ADMIN_IDENTITY
            )
        # the stored choice is kept as it is, also while its provider is not loaded
        if auto_launch_provider_id not in (None, self._auto_launch_provider_id):
            provider = self._auth.get_auth_provider(auto_launch_provider_id)
            if not provider or not provider.requires_redirect:
                raise InvalidDataError(
                    "This sign-in can not be opened automatically",
                    translation_key="policy_auto_launch_invalid",
                )
        await self._auth.database.upsert_many(
            "settings",
            [
                {
                    "key": PASSWORD_LOGIN_SETTING_KEY,
                    "value": "1" if password_login_enabled else "0",
                    "type": "bool",
                },
                {
                    "key": AUTO_LAUNCH_SETTING_KEY,
                    "value": auto_launch_provider_id,
                    "type": "string",
                },
            ],
        )
        self._password_login_enabled = password_login_enabled
        self._auto_launch_provider_id = auto_launch_provider_id
        if password_login_enabled:
            self._fail_open_logged = False
        self._auth.mass.signal_event(EventType.AUTH_SIGNIN_METHODS_UPDATED)

    async def is_password_login_enabled(self) -> bool:
        """
        Return whether users can sign in with a password right now.

        Administrators always can, whatever this returns.
        """
        if self._password_login_enabled:
            return True
        if await self._can_disable_password_login():
            self._fail_open_logged = False
            return False
        if not self._fail_open_logged:
            self._fail_open_logged = True
            self._auth.logger.warning(
                "Password sign-in is disabled, but works for all users for as long as no "
                "administrator can sign in without a password"
            )
        return True

    async def get_sign_in_options(self, transport: AuthTransport) -> SignInOptions:
        """
        Return the sign-in methods and what the login page does with them right now.

        :param transport: How the client that shows the login page reaches the server.
        """
        provider_id = self._auto_launch_provider_id
        methods = [
            await provider.get_sign_in_method() for provider in self._auth.list_auth_providers()
        ]
        if await self._auth.passkeys.is_sign_in_offered(transport):
            # only a direct connection leads to the page of this server that asks for a passkey
            is_direct = transport is AuthTransport.DIRECT
            methods.insert(0, replace(PASSKEY_SIGN_IN_METHOD, requires_redirect=is_direct))
        return SignInOptions(
            methods=methods,
            password_enabled=await self.is_password_login_enabled(),
            auto_launch_provider_id=provider_id
            if provider_id and self._can_sign_in_at(provider_id)
            else None,
            passkey_rp_id=self._auth.passkeys.get_rp_id(transport),
        )

    async def _can_disable_password_login(self) -> bool:
        """
        Return whether an enabled administrator has a way in that is not a password.

        To switch password sign-in off, that way has to work right now. Once it is switched off,
        an auth provider only has to be set up and enabled.
        """
        # the login methods tell which provider signs in each linked identity of a user, and
        # only have a passkey that is usable
        admins = [
            user
            for user in await self._auth.list_users()
            if user.enabled and user.role == UserRole.ADMIN
        ]
        if any(PASSKEY_SIGN_IN_METHOD_ID in user.login_methods for user in admins):
            return True
        if self._password_login_enabled:
            return any(
                self._can_sign_in_at(method_id)
                for user in admins
                for method_id in user.login_methods
            )
        set_up = await self._get_set_up_provider_ids()
        for user in admins:
            identities = await self._auth.identities.get_linked_identities(user.user_id)
            if any(identity.provider_id in set_up for identity in identities):
                return True
        return False

    async def _get_set_up_provider_ids(self) -> set[str]:
        """Return the provider_id that linked identities have of each enabled auth provider."""
        mass = self._auth.mass
        # the configs also have a provider that is not loaded (yet)
        enabled = [conf for conf in await mass.config.get_provider_configs() if conf.enabled]
        domains = {conf.domain for conf in enabled}
        return {
            AuthProviderType.HOME_ASSISTANT.value
            if conf.instance_id == HASS_AUTH_INSTANCE_ID
            else conf.instance_id
            for conf in enabled
            if conf.type == ProviderType.AUTH
            # a provider never loads without the one it depends on
            and mass.get_provider_manifest(conf.domain).depends_on in (None, *domains)
        }

    def _can_sign_in_at(self, sign_in_method_id: str) -> bool:
        """
        Return whether a sign-in method works in the browser right now.

        :param sign_in_method_id: The id clients start the sign-in with.
        """
        provider = self._auth.get_auth_provider(sign_in_method_id)
        return bool(provider and provider.sign_in_available and provider.requires_redirect)
