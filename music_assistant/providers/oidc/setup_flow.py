"""Setup flow for the OpenID Connect sign-in provider."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption, ConfigValueType
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_VERIFY_SSL, MASS_LOGGER_NAME
from music_assistant.controllers.webserver.helpers.login_flow import AuthTransport
from music_assistant.helpers.oidc import (
    OIDCError,
    discover,
    is_valid_oidc_url,
    select_client_auth_method,
)
from music_assistant.helpers.util import is_public_url
from music_assistant.models.setup_flow import AbortFlow, SetupFlowError

from .constants import (
    CONF_CLIENT_AUTH_METHOD,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ISSUER,
    CONF_PRESET,
    CONF_SCOPES,
    DEFAULT_SCOPES,
)
from .presets import GENERIC_PRESET, PRESETS

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.setup_flow import SetupSession

    from .presets import Preset

type FormErrors = dict[str, str | SetupFlowError] | None

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.oidc.setup")
DISCOVERY_PATH: Final = "/.well-known/openid-configuration"


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: pick the identity provider, find it and enter the client."""
    setup_data: dict[str, ConfigValueType] = dict(session.context.setup_data)
    is_new = session.context.kind == "setup"
    # every sign-in is still refused, because no user can be linked to an identity yet
    if is_new and not session.mass.dev_mode:
        raise AbortFlow("sign_in_not_supported")
    if is_new:
        setup_data[CONF_PRESET] = await _ask_preset(session)
    preset = PRESETS.get(str(setup_data.get(CONF_PRESET)), PRESETS[GENERIC_PRESET])
    metadata = await _ask_issuer(session, preset, setup_data)
    # the scopes are an option, which a reconfigure must not reset
    options: dict[str, ConfigValueType] = (
        {CONF_SCOPES: preset.scopes} if is_new and preset.scopes != DEFAULT_SCOPES else {}
    )
    await _ask_client(session, preset, setup_data, metadata, options)


async def _ask_preset(session: SetupSession) -> str:
    """
    Ask which identity provider to set up and return the slug of its preset.

    :param session: The setup session driving the flow.
    """
    errors: FormErrors = None
    slug = GENERIC_PRESET
    while True:
        submitted = await session.form(
            [
                ConfigEntry(
                    key=CONF_PRESET,
                    type=ConfigEntryType.STRING,
                    default_value=GENERIC_PRESET,
                    value=slug,
                    options=[
                        ConfigValueOption(value=value, title=preset.name)
                        for value, preset in PRESETS.items()
                    ],
                )
            ],
            step_id="preset",
            errors=errors,
        )
        slug = str(submitted[CONF_PRESET])
        if session.mass.webserver.get_auth_callback_base(
            AuthTransport.DIRECT, https_only=PRESETS[slug].requires_https_callback
        ):
            return slug
        errors = {CONF_PRESET: "external_url_required"}


async def _ask_issuer(
    session: SetupSession, preset: Preset, setup_data: dict[str, ConfigValueType]
) -> dict[str, Any]:
    """
    Ask for the issuer, store it in the setup data and return its discovery document.

    :param session: The setup session driving the flow.
    :param preset: The defaults of the identity provider.
    :param setup_data: The setup data to prefill the form from and to update.
    """
    errors: FormErrors = None
    issuer = str(setup_data.get(CONF_ISSUER) or preset.issuer or "")
    verify_ssl = bool(setup_data.get(CONF_VERIFY_SSL, True))
    while True:
        submitted = await session.form(
            [
                ConfigEntry(
                    key=CONF_ISSUER, type=ConfigEntryType.STRING, required=True, value=issuer
                ),
                ConfigEntry(
                    key=CONF_VERIFY_SSL,
                    type=ConfigEntryType.BOOLEAN,
                    default_value=True,
                    value=verify_ssl,
                    advanced=True,
                ),
            ],
            step_id="issuer",
            errors=errors,
            translation_params=[preset.issuer_example],
        )
        issuer = str(submitted[CONF_ISSUER]).strip().removesuffix(DISCOVERY_PATH)
        verify_ssl = bool(submitted[CONF_VERIFY_SSL])
        if not is_valid_oidc_url(issuer, issuer=True):
            errors = {CONF_ISSUER: "issuer_invalid_url"}
            continue
        http_session = session.mass.http_session if verify_ssl else session.mass.http_session_no_ssl
        try:
            metadata = await session.progress_until(
                discover(http_session, issuer), step_id="check_issuer"
            )
        except OIDCError as err:
            LOGGER.warning("The identity provider at %s can not be used: %s", issuer, err)
            errors = {CONF_ISSUER: f"issuer_{err.reason}"}
            continue
        if await _is_issuer_in_use(session, metadata["issuer"]):
            errors = {CONF_ISSUER: "issuer_already_configured"}
            continue
        if "code_challenge_methods_supported" not in metadata:
            LOGGER.info(
                "The identity provider at %s names no PKCE methods, S256 is sent anyway", issuer
            )
        setup_data[CONF_ISSUER] = metadata["issuer"]
        setup_data[CONF_VERIFY_SSL] = verify_ssl
        return metadata


async def _ask_client(
    session: SetupSession,
    preset: Preset,
    setup_data: dict[str, ConfigValueType],
    metadata: dict[str, Any],
    options: dict[str, ConfigValueType],
) -> None:
    """
    Ask for the client that is registered at the identity provider and finish the flow.

    :param session: The setup session driving the flow.
    :param preset: The defaults of the identity provider.
    :param setup_data: The setup data to prefill the form from and to finish with.
    :param metadata: The discovery document of the identity provider.
    :param options: The options to finish with.
    """
    errors: FormErrors = None
    client_id = str(setup_data.get(CONF_CLIENT_ID) or "")
    redirect_uris = _get_redirect_uris(session.mass, preset, metadata["issuer"])
    while True:
        submitted = await session.form(
            [
                ConfigEntry(
                    key=CONF_CLIENT_ID, type=ConfigEntryType.STRING, required=True, value=client_id
                ),
                ConfigEntry(
                    key=CONF_CLIENT_SECRET, type=ConfigEntryType.SECURE_STRING, required=False
                ),
            ],
            step_id="client",
            errors=errors,
            last_step=True,
            translation_params=["\n".join(f"- `{uri}`" for uri in redirect_uris)],
            # one text to copy can not hold several addresses
            copy_text=redirect_uris[0] if len(redirect_uris) == 1 else None,
        )
        client_id = str(submitted[CONF_CLIENT_ID]).strip()
        if not client_id:
            errors = {CONF_CLIENT_ID: "required"}
            continue
        client_secret = str(submitted.get(CONF_CLIENT_SECRET) or "").strip()
        if not client_secret:
            client_secret = _get_stored_secret(session, metadata["issuer"], client_id)
        auth_method = select_client_auth_method(metadata, has_secret=bool(client_secret))
        if auth_method is None:
            errors = {"base": "client_auth_unsupported"}
            continue
        # another setup may have finished while this form was open
        if await _is_issuer_in_use(session, metadata["issuer"]):
            errors = {"base": "issuer_already_configured"}
            continue
        setup_data[CONF_CLIENT_ID] = client_id
        setup_data[CONF_CLIENT_SECRET] = client_secret
        setup_data[CONF_CLIENT_AUTH_METHOD] = auth_method
        try:
            await session.finish(setup_data, options)
            return
        except SetupFlowError as err:
            errors = {"base": err}


def _get_redirect_uris(mass: MusicAssistant, preset: Preset, issuer: str) -> list[str]:
    """
    Return the redirect URIs to register at the identity provider.

    :param mass: MusicAssistant instance.
    :param preset: The defaults of the identity provider.
    :param issuer: The issuer of the identity provider.
    """
    https_only = preset.requires_https_callback
    get_base = mass.webserver.get_auth_callback_base
    # a direct sign-in returns to the base URL or, like one over Remote Access, the External URL
    bases = dict.fromkeys(
        get_base(transport, https_only=https_only)
        for transport in (AuthTransport.DIRECT, AuthTransport.REMOTE)
    )
    redirect_uris = [f"{base}/auth/callback" for base in bases if base]
    if is_public_url(issuer):
        app_base = get_base(AuthTransport.REMOTE, redirect_target="app", https_only=https_only)
        redirect_uris.append(f"{app_base}/auth/callback/")
    return redirect_uris


def _get_stored_secret(session: SetupSession, issuer: str, client_id: str) -> str:
    """
    Return the stored client secret when it is still for the same client, else nothing.

    :param session: The setup session driving the flow.
    :param issuer: The issuer the secret would be sent to.
    :param client_id: The client the secret would be used for.
    """
    stored = session.context.setup_data
    if stored.get(CONF_ISSUER) != issuer or stored.get(CONF_CLIENT_ID) != client_id:
        return ""
    return str(stored.get(CONF_CLIENT_SECRET) or "")


async def _is_issuer_in_use(session: SetupSession, issuer: str) -> bool:
    """
    Return whether another instance signs in with the same identity provider.

    :param session: The setup session driving the flow.
    :param issuer: The issuer of the identity provider.
    """
    config = session.mass.config
    return any(
        config.get_provider_setup_value(other.instance_id, CONF_ISSUER) == issuer
        for other in await config.get_provider_configs(provider_domain=session.context.domain)
        if other.instance_id != session.context.instance_id
    )
