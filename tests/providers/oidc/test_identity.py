"""Tests for turning verified claims into an identity."""

from __future__ import annotations

from typing import Any

import pytest
from music_assistant_models.auth import AuthProviderType

from music_assistant.providers.oidc.identity import MAX_CLAIMS_SIZE, build_identity

ISSUER = "https://idp.example/"


def _build(claims: dict[str, Any], **claim_names: str) -> Any:
    """
    Return the identity for claims, with the default claim names unless others are given.

    :param claims: The claims next to the subject.
    :param claim_names: The claim names that differ from the defaults.
    """
    names = {
        "username_claim": "preferred_username",
        "display_name_claim": "name",
        "groups_claim": "groups",
        **claim_names,
    }
    return build_identity(ISSUER, {"sub": "subject-1", **claims}, **names)


def test_identity_of_all_claims() -> None:
    """Every claim ends up in its own field, without the claims of the one sign-in."""
    claims = {
        "preferred_username": "listener",
        "name": " A Listener ",
        "email": "listener@example.com",
        "email_verified": True,
        "picture": "https://idp.example/me.png",
        "groups": ["family", "admins"],
    }
    sign_in_claims = {"nonce": "n", "at_hash": "a", "c_hash": "c", "exp": 2, "iat": 1, "sid": "s"}
    identity = _build({**claims, **sign_in_claims})
    assert identity.provider_type is AuthProviderType.OIDC
    assert (identity.issuer, identity.subject) == (ISSUER, "subject-1")
    assert (identity.username, identity.display_name) == ("listener", "A Listener")
    assert (identity.email, identity.email_verified) == ("listener@example.com", True)
    assert identity.avatar_url == "https://idp.example/me.png"
    assert identity.groups == ["family", "admins"]
    assert identity.claims == {"sub": "subject-1", **claims}


def test_identity_of_only_a_subject() -> None:
    """Nothing but the subject is needed."""
    identity = _build({})
    assert identity.subject == "subject-1"
    assert identity.username is identity.display_name is identity.email is None
    assert identity.avatar_url is None
    assert not identity.email_verified
    assert identity.groups == []


def test_claim_names_can_be_changed() -> None:
    """The username, display name and groups are read from the configured claims."""
    identity = _build(
        {"nickname": "nick", "given_name": "Given", "roles": "admins", "groups": ["ignored"]},
        username_claim="nickname",
        display_name_claim="given_name",
        groups_claim="roles",
    )
    assert (identity.username, identity.display_name) == ("nick", "Given")
    assert identity.groups == ["admins"]


@pytest.mark.parametrize(
    ("value", "groups"),
    [
        (["family", " admins ", "", 7, None], ["family", "admins"]),
        ("family, music lovers,", ["family", "music lovers"]),
        ("family  admins", ["family", "admins"]),
        ("", []),
        ({"family": True}, []),
        (None, []),
    ],
)
def test_groups(value: Any, groups: list[str]) -> None:
    """
    Groups are read from a list and from a separated text.

    :param value: The groups claim.
    :param groups: The expected groups.
    """
    assert _build({"groups": value}).groups == groups


def test_no_groups_claim() -> None:
    """Without a groups claim no groups are read."""
    assert _build({"groups": ["family"]}, groups_claim="").groups == []


@pytest.mark.parametrize(
    ("email", "verified", "expected"),
    [
        ("listener@example.com", "true", True),
        ("listener@example.com", "false", False),
        ("listener@example.com", 1, False),
        ("listener@example.com", None, False),
        (None, True, False),
        (" ", True, False),
    ],
)
def test_email_verified(email: str | None, verified: Any, expected: bool) -> None:
    """
    An address is only verified when the provider clearly says so.

    :param email: The email claim.
    :param verified: The email_verified claim.
    :param expected: Whether the address counts as verified.
    """
    assert _build({"email": email, "email_verified": verified}).email_verified is expected


@pytest.mark.parametrize("picture", ["http://idp.example/me.png", "data:image/png;base64,AA", 5])
def test_only_https_avatars(picture: Any) -> None:
    """
    A picture that is not on https is left out.

    :param picture: The picture claim.
    """
    assert _build({"picture": picture}).avatar_url is None


def test_oversized_claims_are_not_kept() -> None:
    """Too many claims to store do not stop the sign-in, they are just not kept."""
    identity = _build({"preferred_username": "listener", "roles": "r" * MAX_CLAIMS_SIZE})
    assert identity.username == "listener"
    assert identity.claims == {}
