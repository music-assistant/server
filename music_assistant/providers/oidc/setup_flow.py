"""Setup flow for the OpenID Connect sign-in provider."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption, ConfigValueType
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import AuthenticationFailed, RateLimited

from music_assistant.constants import CONF_VERIFY_SSL, MASS_LOGGER_NAME
from music_assistant.controllers.webserver.helpers.login_flow import (
    PENDING_LOGIN_TTL,
    AuthTransport,
    LoginFlowError,
)
from music_assistant.helpers.oidc import (
    OIDCClient,
    OIDCError,
    discover,
    is_valid_oidc_url,
    select_client_auth_method,
)
from music_assistant.helpers.util import is_public_url
from music_assistant.models.setup_flow import SetupFlowError, StepExpiredError

from .constants import (
    CONF_CLIENT_AUTH_METHOD,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_CREATE_USERS,
    CONF_DEFAULT_ROLE,
    CONF_DISPLAY_NAME_CLAIM,
    CONF_GROUPS_CLAIM,
    CONF_ISSUER,
    CONF_PRESET,
    CONF_ROLE_MAPPING,
    CONF_SCOPES,
    CONF_USERNAME_CLAIM,
    DEFAULT_DISPLAY_NAME_CLAIM,
    DEFAULT_GROUPS_CLAIM,
    DEFAULT_SCOPES,
    DEFAULT_USERNAME_CLAIM,
)
from .presets import GENERIC_PRESET, PRESETS
from .provisioning import RoleMappingError, check_role_mapping, get_provisioning_entries
from .sign_in import ClaimNames, OIDCSignIn

if TYPE_CHECKING:
    from music_assistant.controllers.webserver.helpers.login_flow import ExternalIdentity
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.setup_flow import SetupSession

    from .presets import Preset

type FormErrors = dict[str, str | SetupFlowError] | None

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.oidc.setup")
DISCOVERY_PATH: Final = "/.well-known/openid-configuration"
# the fields of the last form: whether to try the sign-in, and whether to keep what it returned
CONF_TEST_SIGN_IN: Final = "test_sign_in"
CONF_LINK_TO_MY_ACCOUNT: Final = "link_to_my_account"
# The longest value of a claim that the result of a test shows
MAX_SHOWN_CLAIM_LENGTH: Final = 200
MAX_SHOWN_GROUPS_LENGTH: Final = 1000


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: find the identity provider, enter the client and try the sign-in."""
    setup_data: dict[str, ConfigValueType] = dict(session.context.setup_data)
    is_new = session.context.kind == "setup"
    if is_new:
        setup_data[CONF_PRESET] = await _ask_preset(session)
    preset = PRESETS.get(str(setup_data.get(CONF_PRESET)), PRESETS[GENERIC_PRESET])
    metadata = await _ask_issuer(session, preset, setup_data)
    # the scopes are an option, which a reconfigure must not reset
    options: dict[str, ConfigValueType] = (
        {CONF_SCOPES: preset.scopes} if is_new and preset.scopes != DEFAULT_SCOPES else {}
    )
    await _ask_client(session, preset, setup_data, metadata)
    if is_new:
        # an option as well, which the settings of the provider change later
        options.update(await _ask_provisioning(session))
    await _test_and_finish(session, preset, setup_data, options)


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
                discover(http_session, issuer), step_id="check_issuer", text="check_issuer"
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
) -> None:
    """
    Ask for the client that is registered at the identity provider and store it.

    :param session: The setup session driving the flow.
    :param preset: The defaults of the identity provider.
    :param setup_data: The setup data to prefill the form from and to update.
    :param metadata: The discovery document of the identity provider.
    """
    errors: FormErrors = None
    client_id = str(setup_data.get(CONF_CLIENT_ID) or "")
    redirect_uris = _get_redirect_uris(session.mass, preset, metadata["issuer"])
    only_uri = redirect_uris[0] if len(redirect_uris) == 1 else None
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
            # one text to copy can not hold several addresses, so the description lists those
            translation_params=[
                "" if only_uri else "\n".join(f"- `{uri}`" for uri in redirect_uris)
            ],
            copy_text=only_uri,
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
        return


async def _ask_provisioning(session: SetupSession) -> dict[str, ConfigValueType]:
    """
    Ask whether a sign-in without a user gets one and return the options that say so.

    :param session: The setup session driving the flow.
    """
    roles = session.mass.webserver.auth.get_provisioning_roles()
    entries = get_provisioning_entries(roles, validate_role_mapping=False)
    errors: FormErrors = None
    while True:
        submitted = await session.form(entries, step_id="provisioning", errors=errors)
        for entry in entries:
            entry.value = submitted.get(entry.key)
        if not submitted.get(CONF_CREATE_USERS):
            return {}
        try:
            check_role_mapping(submitted.get(CONF_ROLE_MAPPING) or [], roles)
        except RoleMappingError as err:
            errors = {CONF_ROLE_MAPPING: str(err)}
            continue
        return {
            CONF_CREATE_USERS: True,
            CONF_DEFAULT_ROLE: submitted[CONF_DEFAULT_ROLE],
            CONF_ROLE_MAPPING: submitted.get(CONF_ROLE_MAPPING) or [],
        }


async def _test_and_finish(
    session: SetupSession,
    preset: Preset,
    setup_data: dict[str, ConfigValueType],
    options: dict[str, ConfigValueType],
) -> None:
    """
    Offer to try the sign-in, then finish the flow.

    A test that fails is shown and can be repeated or left out.

    :param session: The setup session driving the flow.
    :param preset: The defaults of the identity provider.
    :param setup_data: The setup data to finish with.
    :param options: The options to finish with.
    """
    auth = session.mass.webserver.auth
    errors: FormErrors = None
    while True:
        submitted = await session.form(
            [ConfigEntry(key=CONF_TEST_SIGN_IN, type=ConfigEntryType.BOOLEAN, default_value=True)],
            step_id="test",
            errors=errors,
            last_step=True,
        )
        identity: ExternalIdentity | None = None
        link_to_user = None
        session.finish_step_id = "finish"
        try:
            if submitted[CONF_TEST_SIGN_IN]:
                claim_names = _get_claim_names(session, options)
                sign_in = _get_sign_in(session, setup_data, options, claim_names)
                identity = await _test_sign_in(session, preset, sign_in)
                wants_link = await _ask_to_link(session, identity, claim_names)
                if wants_link:
                    link_to_user = session.context.user
                if wants_link is not None:
                    session.finish_step_id = "finish_linked" if wants_link else "finish_not_linked"
            result = await session.finish(setup_data, options)
        except StepExpiredError:
            errors = {"base": "test_timed_out"}
            continue
        except (LoginFlowError, RateLimited) as err:
            errors = {"base": SetupFlowError(str(err), translation_key=err.translation_key)}
            continue
        except SetupFlowError as err:
            errors = {"base": err}
            continue
        if identity and link_to_user:
            try:
                await auth.identities.link_identity(
                    link_to_user.user_id, result["instance_id"], identity
                )
            except AuthenticationFailed as err:
                LOGGER.warning("The tested sign-in was not linked: %s", err)
        return


async def _test_sign_in(
    session: SetupSession, preset: Preset, sign_in: OIDCSignIn
) -> ExternalIdentity:
    """
    Send the browser of the flow to the identity provider and return who signed in there.

    :param session: The setup session driving the flow.
    :param preset: The defaults of the identity provider.
    :param sign_in: The sign-in with the settings of the flow.
    :raises LoginFlowError: If the sign-in fails, with the reason.
    :raises RateLimited: If too many sign-ins are pending.
    :raises StepExpiredError: If the browser does not return in time.
    """
    auth = session.mass.webserver.auth
    test = await auth.start_sign_in_test(sign_in, https_only=preset.requires_https_callback)
    try:
        return await session.external_until(
            test.identity,
            test.authorization_url,
            step_id="test_sign_in",
            expires_in=PENDING_LOGIN_TTL,
        )
    except LoginFlowError as err:
        LOGGER.warning("The test of the sign-in failed: %s", err.__cause__ or err)
        raise
    finally:
        auth.end_sign_in_test(test)


async def _ask_to_link(
    session: SetupSession, identity: ExternalIdentity, claim_names: ClaimNames
) -> bool | None:
    """
    Show what a test returned and return whether to link it to the user of the flow.

    The answer is None when that user can not link it, or holds it already.

    :param session: The setup session driving the flow.
    :param identity: The identity that signed in.
    :param claim_names: The claims the profile of the identity was read from.
    """
    user = session.context.user
    auth = session.mass.webserver.auth
    can_link = user is not None and await auth.identities.can_link_identity(user, identity)
    submitted = await session.form(
        [
            ConfigEntry(
                key=CONF_LINK_TO_MY_ACCOUNT, type=ConfigEntryType.BOOLEAN, default_value=False
            )
        ]
        if can_link
        else [],
        step_id="test_result",
        last_step=True,
        translation_params=[_describe_identity(identity, claim_names)],
    )
    return bool(submitted.get(CONF_LINK_TO_MY_ACCOUNT)) if can_link else None


def _get_claim_names(session: SetupSession, options: dict[str, ConfigValueType]) -> ClaimNames:
    """
    Return the claims the provider reads a profile from once the flow is finished.

    :param session: The setup session driving the flow.
    :param options: The options the flow finishes with.
    """
    return ClaimNames(
        username=_get_option(session, options, CONF_USERNAME_CLAIM, DEFAULT_USERNAME_CLAIM),
        display_name=_get_option(
            session, options, CONF_DISPLAY_NAME_CLAIM, DEFAULT_DISPLAY_NAME_CLAIM
        ),
        groups=_get_option(session, options, CONF_GROUPS_CLAIM, DEFAULT_GROUPS_CLAIM),
    )


def _get_sign_in(
    session: SetupSession,
    setup_data: dict[str, ConfigValueType],
    options: dict[str, ConfigValueType],
    claim_names: ClaimNames,
) -> OIDCSignIn:
    """
    Return the sign-in with the settings of the flow, as the provider signs in once finished.

    :param session: The setup session driving the flow.
    :param setup_data: The setup data the flow finishes with.
    :param options: The options the flow finishes with.
    :param claim_names: The claims to read the profile of an identity from.
    """
    mass = session.mass
    client = OIDCClient(
        mass.http_session if setup_data[CONF_VERIFY_SSL] else mass.http_session_no_ssl,
        str(setup_data[CONF_ISSUER]),
        str(setup_data[CONF_CLIENT_ID]),
        str(setup_data[CONF_CLIENT_SECRET]),
        client_auth_method=str(setup_data[CONF_CLIENT_AUTH_METHOD]),
        scopes=_get_option(session, options, CONF_SCOPES, DEFAULT_SCOPES),
    )
    return OIDCSignIn(client, claim_names)


def _get_option(
    session: SetupSession, options: dict[str, ConfigValueType], key: str, default: str
) -> str:
    """
    Return the text of an option as the flow leaves it: set by the flow, stored, or the default.

    :param session: The setup session driving the flow.
    :param options: The options the flow finishes with.
    :param key: The key of the option.
    :param default: The default of the option.
    """
    value = options.get(key, session.context.values.get(key, default))
    return "" if value is None else str(value).strip()


def _describe_identity(identity: ExternalIdentity, claim_names: ClaimNames) -> str:
    """
    Return the claims a test signed in with, as a list to show.

    :param identity: The identity that signed in.
    :param claim_names: The claims the profile of the identity was read from.
    """
    claims: list[tuple[str, str | None]] = [
        ("sub", identity.subject),
        (claim_names.username, identity.username),
        (claim_names.display_name, identity.display_name),
        ("email", identity.email),
        ("email_verified", str(identity.email_verified).lower() if identity.email else None),
    ]
    lines = [(name, value, MAX_SHOWN_CLAIM_LENGTH) for name, value in claims]
    lines.append((claim_names.groups, ", ".join(identity.groups), MAX_SHOWN_GROUPS_LENGTH))
    return "\n".join(
        f"- `{name}`: {_as_code(value, max_length) if value else '-'}"
        for name, value, max_length in lines
        if name
    )


def _as_code(value: str, max_length: int) -> str:
    """
    Return a value of the identity provider as text that is shown as it is, never formatted.

    :param value: The value of a claim.
    :param max_length: The number of characters to show, an ellipsis stands for the rest.
    """
    text = " ".join(value.replace("`", "'").split())
    if len(text) > max_length:
        text = f"{text[:max_length]}…"
    return f"`{text}`"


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
