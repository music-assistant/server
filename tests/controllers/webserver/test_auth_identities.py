"""Tests for the external identity storage and the email address of users in the auth database."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import AuthProviderType, UserRole
from music_assistant_models.errors import InsufficientPermissions, InvalidDataError

from music_assistant.controllers.webserver.auth import AuthenticationManager
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.helpers.login_flow import ExternalIdentity
from music_assistant.helpers.datetime import utc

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
