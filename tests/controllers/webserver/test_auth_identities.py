"""Tests for the external identity storage and the email address of users in the auth database."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.auth import AuthProviderType, Scope, User, UserRole
from music_assistant_models.errors import InsufficientPermissions, InvalidDataError

from music_assistant.controllers.webserver.auth import AuthenticationManager
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    set_current_user,
    set_custom_role_scopes,
)
from music_assistant.controllers.webserver.helpers.login_flow import ExternalIdentity
from music_assistant.helpers.datetime import utc
from music_assistant.models.auth_provider import AuthProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

ISSUER = "https://idp.example.com"


@pytest.fixture
async def auth_manager(mass_minimal: MusicAssistant) -> AsyncGenerator[AuthenticationManager]:
    """
    Provide the authentication manager of a minimal server, set up on a fresh auth.db.

    :param mass_minimal: The minimal server to set up the authentication manager on.
    """
    webserver = WebserverController(mass_minimal)
    mass_minimal.webserver = webserver
    webserver.config = await mass_minimal.config.get_core_config("webserver")
    mass_minimal.music = MagicMock()
    mass_minimal.music.database.delete = AsyncMock()
    mass_minimal.music.playlists.release_user_playlists = AsyncMock()
    mass_minimal.music.favorites.release_user = AsyncMock()
    await webserver.auth.setup()
    try:
        yield webserver.auth
    finally:
        set_current_user(None)
        await webserver.auth.close()


def _identity(subject: str = "sub-1", issuer: str = ISSUER) -> ExternalIdentity:
    """
    Return a verified OIDC identity.

    :param subject: The subject of the identity.
    :param issuer: The issuer of the identity.
    """
    return ExternalIdentity(
        provider_type=AuthProviderType.OIDC,
        issuer=issuer,
        subject=subject,
        email="Person@Example.com",
        email_verified=True,
        username="person",
        display_name="Person",
        claims={"groups": ["music"]},
    )


def _load_auth_provider(
    mass: MusicAssistant, instance_id: str, sign_in_method_id: str, label: str
) -> None:
    """
    Load an auth provider on the server.

    :param mass: The server.
    :param instance_id: The instance id of the provider.
    :param sign_in_method_id: The id clients start a sign-in with.
    :param label: The label of its sign-in button.
    """
    provider = MagicMock(spec=AuthProvider)
    provider.instance_id = instance_id
    provider.sign_in_method_id = sign_in_method_id
    provider.sign_in_label = label
    provider.available = True
    provider.unloading = False
    mass._providers[instance_id] = provider


async def _link(auth_manager: AuthenticationManager, user: User, kind: str) -> str:
    """
    Give a user an identity or a Home Assistant link and return its identity_id.

    :param auth_manager: The authentication manager.
    :param user: The user.
    :param kind: "oidc" or "homeassistant".
    """
    if kind == "homeassistant":
        link = await auth_manager.link_user_to_provider(
            user, AuthProviderType.HOME_ASSISTANT, f"ha-{user.username}"
        )
        return link.link_id
    await auth_manager.identities.add_identity(
        user.user_id, "oidc--main", _identity(f"sub-{user.username}")
    )
    stored = await auth_manager.identities.get_identity(ISSUER, f"sub-{user.username}")
    assert stored is not None
    return stored.identity_id


async def _is_linked(auth_manager: AuthenticationManager, user: User, kind: str) -> bool:
    """
    Return whether a sign-in with the identity that _link gave a user finds that user.

    :param auth_manager: The authentication manager.
    :param user: The user.
    :param kind: "oidc" or "homeassistant".
    """
    if kind == "homeassistant":
        return bool(
            await auth_manager.get_user_by_provider_link(
                AuthProviderType.HOME_ASSISTANT, f"ha-{user.username}"
            )
        )
    return bool(await auth_manager.identities.get_identity(ISSUER, f"sub-{user.username}"))


async def _get_email(auth_manager: AuthenticationManager, user_id: str) -> str | None:
    """
    Return the email address stored for a user.

    :param auth_manager: The authentication manager.
    :param user_id: The id of the user.
    """
    row = await auth_manager.database.get_row("users", {"user_id": user_id})
    assert row is not None
    return cast("str | None", row["email"])


async def test_an_identity_is_stored_read_updated_and_deleted(
    auth_manager: AuthenticationManager,
) -> None:
    """An identity linked to a user can be found, refreshed and unlinked."""
    user = await auth_manager.create_user(username="person")

    await auth_manager.identities.add_identity(user.user_id, "oidc--main", _identity())

    stored = await auth_manager.identities.get_identity(ISSUER, "sub-1")
    assert stored is not None
    assert (stored.user_id, stored.provider_id) == (user.user_id, "oidc--main")
    assert await auth_manager.identities.get_user_identities(user.user_id) == [stored]
    assert stored.username_hint == "person"
    assert stored.claims == {"groups": ["music"]}
    assert stored.last_login_at is None

    before = utc()
    refreshed = ExternalIdentity(
        AuthProviderType.OIDC, ISSUER, "sub-1", email=None, display_name="Renamed"
    )
    await auth_manager.identities.update_identity_snapshot(
        stored.identity_id, "oidc--main", refreshed
    )

    updated = await auth_manager.identities.get_identity(ISSUER, "sub-1")
    assert updated is not None
    assert updated.display_name == "Renamed"
    assert updated.email is None
    assert not updated.email_verified
    assert updated.username_hint is None
    assert updated.claims == {}
    assert updated.last_login_at is not None
    assert before <= updated.last_login_at <= utc()
    assert updated.created_at == stored.created_at

    await auth_manager.identities.delete_identity(stored.identity_id)
    assert await auth_manager.identities.get_identity(ISSUER, "sub-1") is None


async def test_an_issuer_and_subject_link_to_one_user_only(
    auth_manager: AuthenticationManager,
) -> None:
    """A second identity with the same issuer and subject is refused, another issuer is not."""
    first = await auth_manager.create_user(username="first")
    second = await auth_manager.create_user(username="second")
    await auth_manager.identities.add_identity(first.user_id, "oidc", _identity())

    with pytest.raises(InvalidDataError, match="already linked"):
        await auth_manager.identities.add_identity(second.user_id, "oidc", _identity())

    await auth_manager.identities.add_identity(
        second.user_id, "oidc", _identity(issuer="https://other.example.com")
    )
    assert await auth_manager.identities.get_identity("https://other.example.com", "sub-1")
    assert len(await auth_manager.identities.get_user_identities(first.user_id)) == 1


async def test_deleting_a_user_removes_its_identities(
    auth_manager: AuthenticationManager,
) -> None:
    """The identities of a deleted user are deleted with it."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="person")
    await auth_manager.identities.add_identity(user.user_id, "oidc", _identity())
    await auth_manager.identities.add_identity(admin.user_id, "oidc", _identity("sub-admin"))
    set_current_user(admin)

    await auth_manager.delete_user(user.user_id)

    assert await auth_manager.identities.get_identity(ISSUER, "sub-1") is None
    assert await auth_manager.identities.get_identity(ISSUER, "sub-admin")


async def test_orphaned_identities_are_pruned(auth_manager: AuthenticationManager) -> None:
    """An identity whose user no longer exists is removed by the cleanup."""
    user = await auth_manager.create_user(username="person")
    await auth_manager.identities.add_identity(user.user_id, "oidc", _identity())
    await auth_manager.identities.add_identity("gone", "oidc", _identity("sub-orphan"))

    await auth_manager._prune_orphaned_user_rows()

    assert await auth_manager.identities.get_identity(ISSUER, "sub-orphan") is None
    assert await auth_manager.identities.get_identity(ISSUER, "sub-1")


async def test_an_admin_sets_a_normalized_email_on_create_and_update(
    auth_manager: AuthenticationManager,
) -> None:
    """An email set by a manager of users is stored stripped and lower-cased, and can be cleared."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    set_current_user(admin)

    created = await auth_manager.create_user_with_api(
        "person", "password123", email="  Person@Example.COM "
    )
    assert await _get_email(auth_manager, created.user_id) == "person@example.com"

    await auth_manager.update_user_profile(user_id=created.user_id, email="New@Example.com")
    assert await _get_email(auth_manager, created.user_id) == "new@example.com"

    await auth_manager.update_user_profile(email="Admin@Example.com")
    assert await _get_email(auth_manager, admin.user_id) == "admin@example.com"

    await auth_manager.update_user_profile(user_id=created.user_id, email="")
    assert await _get_email(auth_manager, created.user_id) is None
    await auth_manager.update_user_profile(user_id=admin.user_id, email="  ")
    assert await _get_email(auth_manager, admin.user_id) is None


async def test_an_email_held_by_another_user_is_refused(
    auth_manager: AuthenticationManager,
) -> None:
    """Two users can not hold the same email address, whatever its case."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    set_current_user(admin)
    holder = await auth_manager.create_user_with_api(
        "holder", "password123", email="taken@example.com"
    )
    other = await auth_manager.create_user_with_api("other", "password123")

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(user_id=other.user_id, email="TAKEN@example.com")
    assert excinfo.value.translation_key == "email_taken"
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.create_user_with_api("third", "password123", email="Taken@Example.com")
    assert excinfo.value.translation_key == "email_taken"
    assert await auth_manager.get_user_by_username("third") is None

    await auth_manager.update_user_profile(user_id=holder.user_id, email="Taken@Example.com")
    assert await _get_email(auth_manager, holder.user_id) == "taken@example.com"
    await auth_manager.update_user_profile(user_id=holder.user_id, email="")
    await auth_manager.update_user_profile(user_id=other.user_id, email="taken@example.com")
    assert await _get_email(auth_manager, other.user_id) == "taken@example.com"


async def test_an_email_without_an_at_sign_is_refused(
    auth_manager: AuthenticationManager,
) -> None:
    """A typo in the email address of a user is refused on create and on update."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.create_user_with_api("person", "password123", email="person.example.com")
    assert excinfo.value.translation_key == "email_invalid"
    assert await auth_manager.get_user_by_username("person") is None
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(email="admin.example.com")
    assert excinfo.value.translation_key == "email_invalid"
    assert await _get_email(auth_manager, admin.user_id) is None


async def test_a_refused_email_leaves_the_rest_of_an_update_undone(
    auth_manager: AuthenticationManager,
) -> None:
    """An update with an email address that is refused changes nothing else of the user."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    set_current_user(admin)
    person = await auth_manager.create_user_with_api("person", "password123")

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(
            user_id=person.user_id, role=UserRole.ADMIN.value, email="person.example.com"
        )

    assert excinfo.value.translation_key == "email_invalid"
    unchanged = await auth_manager.get_user(person.user_id)
    assert unchanged is not None
    assert unchanged.role == UserRole.USER


async def test_a_user_can_not_set_its_own_email(auth_manager: AuthenticationManager) -> None:
    """A user without the users.manage scope can not set or change its email address."""
    user = await auth_manager.create_user(username="person", role=UserRole.USER)
    set_current_user(user)

    with pytest.raises(InsufficientPermissions):
        await auth_manager.update_user_profile(email="person@example.com")
    with pytest.raises(InsufficientPermissions):
        await auth_manager.update_user_profile(user_id=user.user_id, email="")

    assert await _get_email(auth_manager, user.user_id) is None
    renamed = await auth_manager.update_user_profile(display_name="Person")
    assert renamed.display_name == "Person"


async def test_the_email_of_a_user_is_returned_with_the_user(
    auth_manager: AuthenticationManager,
) -> None:
    """The commands that return a user return its email address."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    set_current_user(admin)

    created = await auth_manager.create_user_with_api(
        "person", "password123", email="Person@Example.com"
    )
    new_user = await auth_manager.create_user("other", email="Other@Example.com")

    assert created.email == "person@example.com"
    assert new_user.email == "other@example.com"
    user_info = await auth_manager.get_user_info(created.user_id)
    assert user_info is not None
    assert user_info.to_dict()["email"] == "person@example.com"
    assert {user.username: user.email for user in await auth_manager.list_users()} == {
        "admin": None,
        "person": "person@example.com",
        "other": "other@example.com",
    }
    set_current_user(await auth_manager.get_user(created.user_id))
    assert (await auth_manager.get_current_user_info()).email == "person@example.com"


async def test_a_user_lists_its_own_identities(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """Identities and the Home Assistant link are listed in one shape, the password is not."""
    _load_auth_provider(mass_minimal, "oidc--main", "oidc--main", "Company login")
    _load_auth_provider(mass_minimal, "hass_auth", "homeassistant", "Our Home Assistant")
    user = await auth_manager.create_user(username="person")
    other = await auth_manager.create_user(username="other")
    await auth_manager.link_user_to_provider(user, AuthProviderType.BUILTIN, "password-hash")
    link_id = await _link(auth_manager, user, "homeassistant")
    signed_in_at = utc()
    await auth_manager.identities.add_identity(
        user.user_id, "oidc--main", _identity("the-subject"), last_login_at=signed_in_at
    )
    await _link(auth_manager, other, "oidc")
    set_current_user(user)

    home_assistant, oidc = await auth_manager.get_identities()

    assert home_assistant.identity_id == link_id
    assert home_assistant.user_id == user.user_id
    assert home_assistant.provider_type == AuthProviderType.HOME_ASSISTANT
    assert home_assistant.provider_id == "homeassistant"
    assert home_assistant.provider_name == "Our Home Assistant"
    assert home_assistant.issuer == "homeassistant"
    assert home_assistant.email is None
    assert home_assistant.display_name is None
    assert home_assistant.last_login_at is None
    assert home_assistant.created_at < oidc.created_at
    assert oidc.user_id == user.user_id
    assert oidc.provider_type == AuthProviderType.OIDC
    assert oidc.provider_id == "oidc--main"
    assert oidc.provider_name == "Company login"
    assert oidc.issuer == ISSUER
    assert oidc.email == "Person@Example.com"
    assert oidc.email_verified
    assert oidc.display_name == "Person"
    assert oidc.last_login_at == signed_in_at
    served = f"{home_assistant.to_json()}{oidc.to_json()}"
    for private in ("the-subject", "ha-person", "groups", "claims", "username", "password-hash"):
        assert private not in served


async def test_an_identity_keeps_a_name_without_its_provider(
    auth_manager: AuthenticationManager,
) -> None:
    """The issuer's host names an identity whose provider is gone."""
    user = await auth_manager.create_user(username="person")
    await _link(auth_manager, user, "oidc")
    await _link(auth_manager, user, "homeassistant")
    set_current_user(user)

    assert [one.provider_name for one in await auth_manager.get_identities()] == [
        "idp.example.com",
        "Home Assistant",
    ]


async def test_listing_the_identities_of_another_user_needs_a_scope(
    auth_manager: AuthenticationManager,
) -> None:
    """Only a caller with the users.read scope lists the identities of another user."""
    user = await auth_manager.create_user(username="person")
    identity_id = await _link(auth_manager, user, "oidc")
    set_current_user(await auth_manager.create_user(username="other"))

    with pytest.raises(InsufficientPermissions, match=r"users\.read"):
        await auth_manager.get_identities(user.user_id)
    # the same answer for a user that does not exist
    with pytest.raises(InsufficientPermissions, match=r"users\.read"):
        await auth_manager.get_identities("gone")

    set_current_user(await auth_manager.create_user(username="service", role=UserRole.SERVICE))
    listed = await auth_manager.get_identities(user.user_id)
    assert [one.identity_id for one in listed] == [identity_id]
    with pytest.raises(InvalidDataError, match="User not found"):
        await auth_manager.get_identities("gone")
    set_current_user(user)
    assert await auth_manager.get_identities(user.user_id) == listed


async def test_an_admin_unlinks_an_identity_of_a_disabled_user(
    auth_manager: AuthenticationManager,
) -> None:
    """The identities of a disabled user can still be listed and unlinked."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="person")
    identity_id = await _link(auth_manager, user, "oidc")
    set_current_user(admin)
    await auth_manager.disable_user(user.user_id)

    assert len(await auth_manager.get_identities(user.user_id)) == 1
    await auth_manager.unlink_identity(identity_id, user.user_id)

    assert await auth_manager.get_identities(user.user_id) == []


@pytest.mark.parametrize("kind", ["oidc", "homeassistant"])
async def test_a_user_with_a_password_unlinks_its_own_identity(
    auth_manager: AuthenticationManager, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """An unlinked identity no longer finds the user, and the password stays."""
    user = await auth_manager.create_user(username="person")
    await auth_manager.link_user_to_provider(user, AuthProviderType.BUILTIN, "password-hash")
    identity_id = await _link(auth_manager, user, kind)
    token = await auth_manager.create_token(user, "Session")
    set_current_user(user)
    assert await _is_linked(auth_manager, user, kind)

    with caplog.at_level("INFO"):
        await auth_manager.unlink_identity(identity_id)

    assert not await _is_linked(auth_manager, user, kind)
    assert await auth_manager.get_identities() == []
    assert await auth_manager.get_user_by_provider_link(AuthProviderType.BUILTIN, "password-hash")
    assert await auth_manager.authenticate_with_token(token)
    provider_id = "oidc--main" if kind == "oidc" else "homeassistant"
    (logged,) = [record.message for record in caplog.records if "unlinked" in record.message]
    assert logged == f"Sign-in with '{provider_id}' unlinked from user 'person' by user 'person'"


@pytest.mark.parametrize("kind", ["oidc", "homeassistant"])
async def test_a_user_can_not_unlink_its_last_way_in(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant, kind: str
) -> None:
    """The last identity of a user without a password stays until there is another way in."""
    _load_auth_provider(mass_minimal, "oidc--main", "oidc--main", "Company login")
    _load_auth_provider(mass_minimal, "hass_auth", "homeassistant", "Home Assistant")
    user = await auth_manager.create_user(username="person")
    identity_id = await _link(auth_manager, user, kind)
    set_current_user(user)

    for user_id in (None, user.user_id):
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.unlink_identity(identity_id, user_id)
        assert excinfo.value.translation_key == "last_sign_in_method"
    assert await _is_linked(auth_manager, user, kind)

    await _link(auth_manager, user, "homeassistant" if kind == "oidc" else "oidc")
    await auth_manager.unlink_identity(identity_id)
    assert not await _is_linked(auth_manager, user, kind)


async def test_an_admin_keeps_its_own_last_way_in(auth_manager: AuthenticationManager) -> None:
    """The scope to manage users does not let an administrator lock itself out."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    identity_id = await _link(auth_manager, admin, "oidc")
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.unlink_identity(identity_id, admin.user_id)
    assert excinfo.value.translation_key == "last_sign_in_method"


async def test_an_identity_without_its_provider_is_no_way_in(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """An identity whose auth provider is not loaded does not make another one removable."""
    _load_auth_provider(mass_minimal, "oidc--main", "oidc--main", "Company login")
    user = await auth_manager.create_user(username="person")
    identity_id = await _link(auth_manager, user, "oidc")
    await auth_manager.identities.add_identity(
        user.user_id, "oidc--gone", _identity("sub-gone", "https://old.example.com")
    )
    set_current_user(user)
    (gone,) = [one for one in await auth_manager.get_identities() if one.identity_id != identity_id]

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.unlink_identity(identity_id)
    assert excinfo.value.translation_key == "last_sign_in_method"

    await auth_manager.unlink_identity(gone.identity_id)
    assert [one.identity_id for one in await auth_manager.get_identities()] == [identity_id]


@pytest.mark.parametrize("hass_addon", [False, True])
async def test_a_home_assistant_account_without_its_provider_is_a_way_in_for_the_add_on_only(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant, hass_addon: bool
) -> None:
    """Without its auth provider a Home Assistant account signs in through the add-on only."""
    _load_auth_provider(mass_minimal, "oidc--main", "oidc--main", "Company login")
    mass_minimal.running_as_hass_addon = hass_addon
    user = await auth_manager.create_user(username="person")
    identity_id = await _link(auth_manager, user, "oidc")
    await _link(auth_manager, user, "homeassistant")
    set_current_user(user)

    if hass_addon:
        await auth_manager.unlink_identity(identity_id)
        assert not await _is_linked(auth_manager, user, "oidc")
    else:
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.unlink_identity(identity_id)
        assert excinfo.value.translation_key == "last_sign_in_method"


async def test_two_unlinks_at_once_leave_a_way_in(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """A user that unlinks both of its identities at the same time keeps one of them."""
    _load_auth_provider(mass_minimal, "oidc--main", "oidc--main", "Company login")
    _load_auth_provider(mass_minimal, "hass_auth", "homeassistant", "Home Assistant")
    user = await auth_manager.create_user(username="person")
    identity_ids = [
        await _link(auth_manager, user, "oidc"),
        await _link(auth_manager, user, "homeassistant"),
    ]
    set_current_user(user)

    results = await asyncio.gather(
        *(auth_manager.unlink_identity(identity_id) for identity_id in identity_ids),
        return_exceptions=True,
    )

    assert sum(isinstance(result, InvalidDataError) for result in results) == 1
    assert len(await auth_manager.get_identities()) == 1


@pytest.mark.parametrize("kind", ["oidc", "homeassistant"])
async def test_unlinking_an_identity_of_another_user_needs_a_scope(
    auth_manager: AuthenticationManager, kind: str
) -> None:
    """Only a manager of users unlinks for another user, also the last way in."""
    user = await auth_manager.create_user(username="person")
    identity_id = await _link(auth_manager, user, kind)
    # reading users is not enough
    set_custom_role_scopes({"reader": {Scope.USERS_READ}})
    try:
        set_current_user(await auth_manager.create_user(username="reader", role="reader"))
        with pytest.raises(InsufficientPermissions, match=r"users\.manage"):
            await auth_manager.unlink_identity(identity_id, user.user_id)
    finally:
        set_custom_role_scopes({})
    assert await _is_linked(auth_manager, user, kind)

    set_current_user(await auth_manager.create_user(username="admin", role=UserRole.ADMIN))
    await auth_manager.unlink_identity(identity_id, user.user_id)
    assert not await _is_linked(auth_manager, user, kind)


@pytest.mark.parametrize("kind", ["oidc", "homeassistant"])
async def test_an_identity_of_another_user_is_not_found(
    auth_manager: AuthenticationManager, kind: str
) -> None:
    """An identity that is not of the given user is refused like one that does not exist."""
    owner = await auth_manager.create_user(username="owner")
    user = await auth_manager.create_user(username="person")
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    identity_id = await _link(auth_manager, owner, kind)
    errors = []

    for caller, unlink_id, user_id in (
        (user, "unknown", None),
        (user, identity_id, None),
        (admin, identity_id, None),
        (admin, identity_id, user.user_id),
    ):
        set_current_user(caller)
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.unlink_identity(unlink_id, user_id)
        assert excinfo.value.translation_key == "identity_not_found"
        errors.append(str(excinfo.value))

    assert len(set(errors)) == 1
    assert await _is_linked(auth_manager, owner, kind)


async def test_a_password_is_not_unlinked(auth_manager: AuthenticationManager) -> None:
    """The password link of a user is no identity, also not for an administrator."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="person")
    link = await auth_manager.link_user_to_provider(user, AuthProviderType.BUILTIN, "password-hash")

    for caller in (user, admin):
        set_current_user(caller)
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.unlink_identity(link.link_id, user.user_id)
        assert excinfo.value.translation_key == "identity_not_found"

    assert await auth_manager.get_user_by_provider_link(AuthProviderType.BUILTIN, "password-hash")


async def test_whether_a_user_has_a_password_is_returned_with_the_user(
    auth_manager: AuthenticationManager,
) -> None:
    """Every result that holds a user tells whether that user has a password."""
    created = {
        True: await auth_manager.create_user_with_api("with", "password123"),
        False: await auth_manager.create_user_with_api("without", email="without@example.com"),
    }

    listed = {user.user_id: user.has_password for user in await auth_manager.list_users()}
    for has_password, user in created.items():
        assert user.has_password is has_password
        assert listed[user.user_id] is has_password
        user_info = await auth_manager.get_user_info(user.user_id)
        assert user_info is not None
        assert user_info.has_password is has_password
        token = await auth_manager.create_token(user, "Session")
        set_current_user(await auth_manager.authenticate_with_token(token))
        assert (await auth_manager.get_current_user_info()).has_password is has_password
        updated = await auth_manager.update_user_profile(display_name="Person")
        assert updated.has_password is has_password

    login = await auth_manager.login("with", "password123")
    assert isinstance(login, dict)
    assert login["user"]["has_password"] is True


async def test_the_login_methods_of_users_are_listed_for_the_user_management(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """A user lists its password and each sign-in method that works today, once, as linked."""
    _load_auth_provider(mass_minimal, "hass_auth", "homeassistant", "Home Assistant")
    _load_auth_provider(mass_minimal, "oidc--main", "oidc--main", "Company login")
    password_only = await auth_manager.create_user_with_api("password", "password123")
    both = await auth_manager.create_user_with_api("both", "password123")
    await _link(auth_manager, both, "homeassistant")
    linked = await auth_manager.create_user(username="linked")
    await auth_manager.identities.add_identity(
        linked.user_id, "oidc--gone", _identity("sub-gone", "https://old.example.com")
    )
    await _link(auth_manager, linked, "oidc")
    await _link(auth_manager, linked, "homeassistant")
    await auth_manager.identities.add_identity(
        linked.user_id, "oidc--main", _identity("sub-2", "https://second.example.com")
    )
    nothing = await auth_manager.create_user(username="nothing")
    expected = {
        password_only.user_id: ["password"],
        both.user_id: ["password", "homeassistant"],
        linked.user_id: ["oidc--main", "homeassistant"],
        nothing.user_id: [],
    }

    listed = {user.user_id: user.login_methods for user in await auth_manager.list_users()}

    assert listed == expected
    for user_id, login_methods in expected.items():
        user_info = await auth_manager.get_user_info(user_id)
        assert user_info is not None
        assert user_info.login_methods == login_methods
    set_current_user(await auth_manager.get_user(both.user_id))
    assert (await auth_manager.get_current_user_info()).login_methods == []


async def test_listing_users_takes_as_many_queries_for_one_user_as_for_many(
    auth_manager: AuthenticationManager,
) -> None:
    """The passwords, passkeys and identities of all users are read at once."""

    async def _count_queries() -> int:
        connection = auth_manager.database._db
        with (
            patch.object(
                connection, "execute_fetchall", wraps=connection.execute_fetchall
            ) as fetchall,
            patch.object(connection, "execute", wraps=connection.execute) as execute,
        ):
            await auth_manager.list_users()
        return fetchall.call_count + execute.call_count

    await _link(auth_manager, await auth_manager.create_user(username="first"), "oidc")
    for_one = await _count_queries()
    for number in range(5):
        user = await auth_manager.create_user(username=f"person{number}")
        await _link(auth_manager, user, "oidc")

    assert await _count_queries() == for_one == 4


async def test_a_user_is_created_without_a_password(auth_manager: AuthenticationManager) -> None:
    """A user without a password gets no password row and keeps the given profile."""
    user = await auth_manager.create_user_with_api(
        "Person",
        display_name="A Person",
        avatar_url="https://example.com/avatar.png",
        player_filter=["player_a"],
        email=" Person@Example.com ",
    )

    assert not user.has_password
    assert await auth_manager.database.get_count("user_auth_providers") == 0
    stored = await auth_manager.get_user(user.user_id)
    assert stored == user
    assert (user.username, user.display_name, user.email) == (
        "person",
        "A Person",
        "person@example.com",
    )
    assert user.avatar_url == "https://example.com/avatar.png"
    assert user.player_filter == ["player_a"]


@pytest.mark.parametrize(
    ("role", "email", "translation_key"),
    [
        (UserRole.USER, None, "email_or_password_required"),
        (UserRole.USER, "  ", "email_or_password_required"),
        (UserRole.ADMIN, "person@example.com", "role_requires_password"),
        (UserRole.GUEST, "person@example.com", "role_requires_password"),
        (UserRole.SERVICE, "person@example.com", "role_requires_password"),
    ],
)
async def test_a_user_that_could_never_sign_in_is_not_created(
    auth_manager: AuthenticationManager, role: UserRole, email: str | None, translation_key: str
) -> None:
    """
    Without a password, a user needs an email address and a role that signs in with it.

    :param role: The role of the new user.
    :param email: The email address of the new user.
    :param translation_key: The expected translation key of the refusal.
    """
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.create_user_with_api("person", role=role, email=email)

    assert excinfo.value.translation_key == translation_key
    assert await auth_manager.list_users() == []


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.GUEST, UserRole.SERVICE])
async def test_a_role_that_no_email_address_signs_in_needs_another_way_in(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant, role: UserRole
) -> None:
    """
    A user gets such a role with a password or an identity that can sign in, not without.

    :param role: The role to give to the user.
    """
    admin = await auth_manager.create_user_with_api("root", "password123", role=UserRole.ADMIN)
    set_current_user(admin)
    by_email, linked, with_password, gets_password = [
        await auth_manager.create_user_with_api(name, password, email=f"{name}@example.com")
        for name, password in (
            ("by_email", None),
            ("linked", None),
            ("with_password", "password123"),
            ("gets_password", None),
        )
    ]
    await _link(auth_manager, linked, "oidc")

    # the auth provider of the linked identity is not loaded yet
    for user in (by_email, linked):
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.update_user_profile(user_id=user.user_id, role=role)
        assert excinfo.value.translation_key == "role_requires_password"
        stored = await auth_manager.get_user(user.user_id)
        assert stored is not None
        assert stored.role == UserRole.USER

    _load_auth_provider(mass_minimal, "oidc--main", "oidc--main", "Company login")
    for user, password in ((linked, None), (with_password, None), (gets_password, "password123")):
        updated = await auth_manager.update_user_profile(
            user_id=user.user_id, role=role, password=password
        )
        assert updated.role == role


async def test_an_empty_password_creates_no_user(auth_manager: AuthenticationManager) -> None:
    """An empty password is a password that is too short, not a user without one."""
    with pytest.raises(InvalidDataError, match="at least 8 characters"):
        await auth_manager.create_user_with_api("person", "", email="person@example.com")

    assert await auth_manager.list_users() == []
