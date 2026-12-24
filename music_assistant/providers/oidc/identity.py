"""Turns the verified claims of an identity provider into an identity."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.auth import AuthProviderType

from music_assistant.controllers.webserver.helpers.login_flow import ExternalIdentity
from music_assistant.helpers.json import json_dumps

if TYPE_CHECKING:
    from collections.abc import Mapping

MAX_CLAIMS_SIZE: Final = 8 * 1024
# claims that only say something about the one sign-in
SIGN_IN_CLAIMS: Final = frozenset(
    {"nonce", "at_hash", "c_hash", "exp", "iat", "nbf", "jti", "auth_time", "sid"}
)


def build_identity(
    issuer: str,
    claims: Mapping[str, Any],
    *,
    username_claim: str,
    display_name_claim: str,
    groups_claim: str,
) -> ExternalIdentity:
    """
    Return the identity that verified claims describe.

    :param issuer: The issuer that vouches for the claims.
    :param claims: The verified claims, with at least a subject.
    :param username_claim: The name of the claim with the username.
    :param display_name_claim: The name of the claim with the display name.
    :param groups_claim: The name of the claim with the groups, empty for no groups.
    """
    email = _get_text(claims, "email")
    avatar_url = _get_text(claims, "picture")
    if avatar_url and not avatar_url.startswith("https://"):
        avatar_url = None
    return ExternalIdentity(
        provider_type=AuthProviderType.OIDC,
        issuer=issuer,
        subject=claims["sub"],
        email=email,
        email_verified=email is not None and _is_true(claims.get("email_verified")),
        username=_get_text(claims, username_claim),
        display_name=_get_text(claims, display_name_claim),
        avatar_url=avatar_url,
        groups=_get_groups(claims.get(groups_claim)),
        claims=_get_snapshot(claims),
    )


def _get_text(claims: Mapping[str, Any], name: str) -> str | None:
    """
    Return a text claim, None when it is absent, empty or not a text.

    :param claims: The claims of the user.
    :param name: The name of the claim.
    """
    value = claims.get(name)
    return (value.strip() or None) if isinstance(value, str) else None


def _is_true(value: Any) -> bool:
    """
    Return whether a claim says yes, as a boolean or as the text some providers send.

    :param value: The value of the claim.
    """
    return value is True or (isinstance(value, str) and value.lower() == "true")


def _get_groups(value: Any) -> list[str]:
    """
    Return the groups of a claim that is a list, or a comma or space separated text.

    :param value: The value of the claim.
    """
    if isinstance(value, str):
        value = value.split(",") if "," in value else re.split(r"\s+", value)
    if not isinstance(value, list):
        return []
    return [group.strip() for group in value if isinstance(group, str) and group.strip()]


def _get_snapshot(claims: Mapping[str, Any]) -> dict[str, Any]:
    """
    Return the claims to keep with the identity, none when they are too large.

    :param claims: The claims of the user.
    """
    snapshot = {name: value for name, value in claims.items() if name not in SIGN_IN_CLAIMS}
    return snapshot if len(json_dumps(snapshot)) <= MAX_CLAIMS_SIZE else {}
