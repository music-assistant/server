"""Sign in to Music Assistant with an OpenID Connect identity provider."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Final

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, EventType
from music_assistant_models.errors import AuthenticationFailed, SetupFailedError
from yarl import URL

from music_assistant.constants import CONF_VERIFY_SSL
from music_assistant.controllers.webserver.helpers.login_flow import LoginFlowError
from music_assistant.helpers.oidc import (
    OIDCClient,
    OIDCError,
    OIDCErrorReason,
    is_valid_oidc_scopes,
)
from music_assistant.helpers.util import is_public_url
from music_assistant.models.auth_provider import AuthProvider

from .constants import (
    CONF_CLIENT_AUTH_METHOD,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_DISPLAY_NAME_CLAIM,
    CONF_GROUPS_CLAIM,
    CONF_ISSUER,
    CONF_PRESET,
    CONF_SCOPES,
    CONF_USERNAME_CLAIM,
    DEFAULT_DISPLAY_NAME_CLAIM,
    DEFAULT_GROUPS_CLAIM,
    DEFAULT_SCOPES,
    DEFAULT_USERNAME_CLAIM,
)
from .identity import build_identity
from .presets import GENERIC_PRESET, PRESETS

if TYPE_CHECKING:
    from collections.abc import Mapping

    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.controllers.webserver.helpers.login_flow import (
        ExternalIdentity,
        PendingLogin,
    )
    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

IDP_UNREACHABLE: Final = "idp_unreachable"
SIGN_IN_FAILED: Final = "authentication_failed"
# The translation key and the text that tell a user why the identity provider could not sign in
SIGN_IN_ERRORS: Final = {
    OIDCErrorReason.UNREACHABLE: (
        IDP_UNREACHABLE,
        "The identity provider is not available right now",
    ),
    OIDCErrorReason.RESPONSE_ISSUER: (
        "idp_iss_mismatch",
        "The sign-in came back from another identity provider than it was started with",
    ),
    OIDCErrorReason.TOKEN_EXCHANGE: (
        "token_exchange_failed",
        "The identity provider did not accept the sign-in of Music Assistant",
    ),
    OIDCErrorReason.ID_TOKEN: (
        "id_token_invalid",
        "The answer of the identity provider could not be verified",
    ),
    OIDCErrorReason.USERINFO: (
        "userinfo_failed",
        "The identity provider did not give the profile of the user",
    ),
}
# Every other reason is a provider that changed since it was set up
IDP_MISCONFIGURED: Final = (
    "idp_misconfigured",
    "The identity provider can no longer be used the way it is set up",
)
# Seconds between two attempts to reach an identity provider that is not available
AVAILABILITY_RETRY: Final = 60


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return OIDCAuthProvider(mass, manifest, config)


class OIDCAuthProvider(AuthProvider):
    """Sign in with one OpenID Connect identity provider."""

    _client: OIDCClient

    def __init__(
        self, mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
    ) -> None:
        """
        Initialize the provider.

        :param mass: MusicAssistant instance.
        :param manifest: The manifest of the provider.
        :param config: The config of the provider instance.
        """
        super().__init__(mass, manifest, config)
        self._unavailable_reason: str | None = None
        self._next_check_at = 0.0

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the options: what to ask the identity provider for and how to read it."""
        return (
            ConfigEntry(
                key=CONF_SCOPES,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_SCOPES,
                requires_reload=True,
                validate=lambda value: isinstance(value, str) and is_valid_oidc_scopes(value),
            ),
            ConfigEntry(
                key=CONF_USERNAME_CLAIM,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_USERNAME_CLAIM,
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_DISPLAY_NAME_CLAIM,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_DISPLAY_NAME_CLAIM,
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_GROUPS_CLAIM,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_GROUPS_CLAIM,
                required=False,
                advanced=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Create the client, without contacting the identity provider."""
        verify_ssl = bool(self.get_setup_value(CONF_VERIFY_SSL, True))
        try:
            self._client = OIDCClient(
                self.mass.http_session if verify_ssl else self.mass.http_session_no_ssl,
                self._get_setup_text(CONF_ISSUER),
                self._get_setup_text(CONF_CLIENT_ID),
                self._get_setup_text(CONF_CLIENT_SECRET),
                client_auth_method=self._get_setup_text(CONF_CLIENT_AUTH_METHOD),
                scopes=self.get_config_value(CONF_SCOPES, return_type=str),
            )
        except ValueError as err:
            raise SetupFailedError(f"The OpenID Connect settings are not valid: {err}") from err

    async def loaded_in_mass(self) -> None:
        """Find out whether the identity provider is available, for the first sign-in listing."""
        await super().loaded_in_mass()
        self._schedule_availability_check()

    async def unload(self, is_removed: bool = False) -> None:
        """
        Stop looking for the identity provider.

        :param is_removed: Whether the provider is removed from the configuration.
        """
        self.mass.cancel_task(self._availability_task_id)
        await super().unload(is_removed)

    @property
    def instance_name_postfix(self) -> str | None:
        """Return the name of the identity provider, to tell several of them apart."""
        return self._identity_provider_name

    @property
    def sign_in_label(self) -> str:
        """Return the name given to this provider, else the name of the identity provider."""
        return self.config.name or self._identity_provider_name

    @property
    def icon(self) -> str:
        """Return the slug of the known identity provider, else the OpenID icon."""
        preset = self._get_setup_text(CONF_PRESET)
        return preset if preset in PRESETS and preset != GENERIC_PRESET else super().icon

    @property
    def requires_https_callback(self) -> bool:
        """Return whether the identity provider only returns the browser to an https address."""
        preset = PRESETS.get(self._get_setup_text(CONF_PRESET))
        return preset is not None and preset.requires_https_callback

    @property
    def sign_in_available(self) -> bool:
        """Return whether the identity provider could be reached, and try again when not."""
        if self._unavailable_reason and time.monotonic() >= self._next_check_at:
            self._schedule_availability_check()
        return self._unavailable_reason is None

    @property
    def unavailable_reason(self) -> str | None:
        """Return the translation key that tells why signing in is not available right now."""
        return self._unavailable_reason

    async def supports_remote_app(self) -> bool:
        """Return whether the identity provider is reachable from outside the home network."""
        return is_public_url(self._get_setup_text(CONF_ISSUER))

    async def build_authorization_url(self, pending: PendingLogin) -> str:
        """
        Return the URL of the identity provider that the browser opens to sign in.

        :param pending: The started sign-in.
        :raises LoginFlowError: If the identity provider is not available.
        """
        try:
            url = await self._client.authorization_url(
                redirect_uri=pending.redirect_uri,
                state=pending.state,
                nonce=pending.nonce or "",
                code_verifier=pending.idp_code_verifier,
            )
        except OIDCError as err:
            self._set_unavailable(err)
            raise _get_login_flow_error(err) from err
        self._set_available()
        return url

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> ExternalIdentity:
        """
        Exchange the code of a sign-in and return the verified identity.

        :param pending: The started sign-in.
        :param params: The query parameters of the callback.
        :raises LoginFlowError: If the sign-in can not be completed.
        """
        if not (code := params.get("code")):
            raise LoginFlowError(SIGN_IN_FAILED, "No authorization code received")
        username_claim = self._get_claim_name(CONF_USERNAME_CLAIM)
        display_name_claim = self._get_claim_name(CONF_DISPLAY_NAME_CLAIM)
        groups_claim = self._get_claim_name(CONF_GROUPS_CLAIM)
        extra_claims = {username_claim, display_name_claim, groups_claim, "email"} - {""}
        try:
            # the remote app only hands over the code, so its sign-ins name no issuer to check
            if pending.redirect_target == "server" or "iss" in params:
                await self._client.check_response_issuer(params.get("iss"))
            claims = await self._client.authenticate(
                code,
                redirect_uri=pending.redirect_uri,
                nonce=pending.nonce or "",
                code_verifier=pending.idp_code_verifier,
                extra_claims=extra_claims,
            )
        except OIDCError as err:
            self.logger.warning("Sign-in with %s refused: %s", self.sign_in_label, err)
            raise _get_login_flow_error(err) from err
        return build_identity(
            self._client.issuer,
            claims,
            username_claim=username_claim,
            display_name_claim=display_name_claim,
            groups_claim=groups_claim,
        )

    async def resolve_user(self, identity: ExternalIdentity, pending: PendingLogin) -> User:
        """
        Refuse the sign-in, because no user is linked to an OpenID Connect identity yet.

        :param identity: The identity that complete_authorization returned.
        :param pending: The sign-in the identity was verified for.
        :raises AuthenticationFailed: Always.
        """
        raise AuthenticationFailed("Signing in with this identity type is not supported")

    @property
    def _availability_task_id(self) -> str:
        """Return the id of the task that checks whether the identity provider is available."""
        return f"{self.instance_id}_availability_check"

    @property
    def _identity_provider_name(self) -> str:
        """Return the brand name of the identity provider, else the host of its issuer."""
        preset = PRESETS.get(self._get_setup_text(CONF_PRESET))
        if preset and preset.name:
            return preset.name
        return URL(self._get_setup_text(CONF_ISSUER)).host or self.manifest.name

    def _get_setup_text(self, key: str) -> str:
        """
        Return a text the setup flow collected, empty when there is none.

        :param key: The key of the setup value.
        """
        return str(self.get_setup_value(key) or "")

    def _get_claim_name(self, key: str) -> str:
        """
        Return the claim name an option holds, empty when there is none.

        :param key: The key of the option.
        """
        return str(self.get_config_value(key) or "").strip()

    def _schedule_availability_check(self) -> None:
        """Check in the background whether the identity provider is available."""
        self._next_check_at = time.monotonic() + AVAILABILITY_RETRY
        self.mass.create_task(
            self._check_availability(), task_id=self._availability_task_id, abort_existing=True
        )

    async def _check_availability(self) -> None:
        """Update whether the identity provider is available."""
        try:
            await self._client.get_metadata()
        except OIDCError as err:
            self._set_unavailable(err)
        else:
            self._set_available()

    def _set_available(self) -> None:
        """Offer the sign-in (again)."""
        if self._unavailable_reason is None:
            return
        self._unavailable_reason = None
        self.logger.info("%s is available again", self.sign_in_label)
        self.mass.signal_event(EventType.AUTH_SIGNIN_METHODS_UPDATED)

    def _set_unavailable(self, err: OIDCError) -> None:
        """
        Stop offering the sign-in until the identity provider is available again.

        :param err: Why the identity provider can not be used.
        """
        self._next_check_at = time.monotonic() + AVAILABILITY_RETRY
        reason = _get_login_flow_error(err).translation_key
        if self._unavailable_reason == reason:
            self.logger.debug("%s is still not available: %s", self.sign_in_label, err)
            return
        self._unavailable_reason = reason
        self.logger.warning("%s is not available to sign in with: %s", self.sign_in_label, err)
        self.mass.signal_event(EventType.AUTH_SIGNIN_METHODS_UPDATED)


def _get_login_flow_error(err: OIDCError) -> LoginFlowError:
    """
    Return the error that tells a user why the identity provider could not sign in.

    :param err: What went wrong; its message is for the log only.
    """
    translation_key, message = SIGN_IN_ERRORS.get(err.reason, IDP_MISCONFIGURED)
    return LoginFlowError(translation_key, message)
