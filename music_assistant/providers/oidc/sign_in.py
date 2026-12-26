"""The sign-in at one OpenID Connect identity provider."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from music_assistant.controllers.webserver.helpers.login_flow import LoginFlowError
from music_assistant.helpers.oidc import OIDCError, OIDCErrorReason

from .constants import DEFAULT_DISPLAY_NAME_CLAIM, DEFAULT_GROUPS_CLAIM, DEFAULT_USERNAME_CLAIM
from .identity import build_identity

if TYPE_CHECKING:
    from collections.abc import Mapping

    from music_assistant.controllers.webserver.helpers.login_flow import (
        ExternalIdentity,
        PendingLogin,
    )
    from music_assistant.helpers.oidc import OIDCClient

SIGN_IN_FAILED: Final = "authentication_failed"
# The translation key and the text that tell a user why the identity provider could not sign in
SIGN_IN_ERRORS: Final = {
    OIDCErrorReason.UNREACHABLE: (
        "idp_unreachable",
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


@dataclass(frozen=True)
class ClaimNames:
    """The names of the claims that the profile of an identity is read from."""

    username: str = DEFAULT_USERNAME_CLAIM
    display_name: str = DEFAULT_DISPLAY_NAME_CLAIM
    # empty to read no groups
    groups: str = DEFAULT_GROUPS_CLAIM


class OIDCSignIn:
    """
    Signs in at one identity provider with the authorization code flow.

    Every failure is a LoginFlowError that tells a user why, raised from the OIDCError with
    the detail for the log.
    """

    def __init__(self, client: OIDCClient, claim_names: ClaimNames) -> None:
        """
        Initialize the sign-in.

        :param client: The client that is registered at the identity provider.
        :param claim_names: The claims to read the profile of an identity from.
        """
        self.client = client
        self.claim_names = claim_names

    async def check_available(self) -> None:
        """
        Find out whether the identity provider can be used to sign in.

        :raises LoginFlowError: If it can not be used.
        """
        try:
            await self.client.get_metadata()
        except OIDCError as err:
            raise _get_login_flow_error(err) from err

    async def build_authorization_url(self, pending: PendingLogin) -> str:
        """
        Return the URL of the identity provider that the browser opens to sign in.

        :param pending: The started sign-in.
        :raises LoginFlowError: If the identity provider can not be used.
        """
        try:
            return await self.client.authorization_url(
                redirect_uri=pending.redirect_uri,
                state=pending.state,
                nonce=pending.nonce or "",
                code_verifier=pending.idp_code_verifier,
            )
        except OIDCError as err:
            raise _get_login_flow_error(err) from err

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
        claim_names = self.claim_names
        extra_claims = {
            claim_names.username,
            claim_names.display_name,
            claim_names.groups,
            "email",
            "email_verified",
        } - {""}
        try:
            # the remote app only hands over the code, so its sign-ins name no issuer to check
            if pending.redirect_target == "server" or "iss" in params:
                await self.client.check_response_issuer(params.get("iss"))
            claims = await self.client.authenticate(
                code,
                redirect_uri=pending.redirect_uri,
                nonce=pending.nonce or "",
                code_verifier=pending.idp_code_verifier,
                extra_claims=extra_claims,
            )
        except OIDCError as err:
            raise _get_login_flow_error(err) from err
        return build_identity(
            self.client.issuer,
            claims,
            username_claim=claim_names.username,
            display_name_claim=claim_names.display_name,
            groups_claim=claim_names.groups,
        )


def _get_login_flow_error(err: OIDCError) -> LoginFlowError:
    """
    Return the error that tells a user why the identity provider could not sign in.

    :param err: What went wrong; its message is for the log only.
    """
    translation_key, message = SIGN_IN_ERRORS.get(err.reason, IDP_MISCONFIGURED)
    return LoginFlowError(translation_key, message)
