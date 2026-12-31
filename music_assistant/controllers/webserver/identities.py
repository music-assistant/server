"""The identities at identity providers that are linked to users, and the user they sign in."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import IntegrityError
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from music_assistant_models.auth import AuthProviderType, User, UserIdentity, UserRole
from music_assistant_models.errors import AuthenticationFailed, InvalidDataError

from music_assistant.controllers.webserver.helpers.auth_providers import (
    USERNAME_MIN_LENGTH,
    normalize_username,
)
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.json import json_dumps, json_loads

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from music_assistant.controllers.webserver.auth import AuthenticationManager
    from music_assistant.controllers.webserver.helpers.login_flow import (
        ExternalIdentity,
        PendingLogin,
    )
    from music_assistant.models.auth_provider import ProvisioningSettings

# The id of the sign-in with a passkey, in User.login_methods and on the login page
PASSKEY_SIGN_IN_METHOD_ID: Final = "passkey"
# The ids of the sign-ins of the server itself, which an auth provider can not have
RESERVED_SIGN_IN_METHOD_IDS: Final = frozenset({"builtin", "password", PASSKEY_SIGN_IN_METHOD_ID})
# The longest username taken over from an identity provider for a new user
PROVISIONED_USERNAME_MAX_LENGTH = 64
# The roles whose accounts never sign in at an identity provider: a guest account is shared
# and signs in with a join code, the service account is not a person
IDENTITY_FREE_ROLES = frozenset({UserRole.GUEST.value, UserRole.SERVICE.value})


@dataclass
class StoredIdentity:
    """An external identity linked to a user, as the auth database stores it."""

    identity_id: str
    user_id: str
    provider_type: AuthProviderType
    provider_id: str  # instance id of the auth provider that verified it
    issuer: str
    subject: str
    created_at: datetime
    email: str | None = None
    email_verified: bool = False
    display_name: str | None = None
    username_hint: str | None = None
    claims: dict[str, Any] = field(default_factory=dict)
    last_login_at: datetime | None = None


class IdentityManager:
    """Stores the external identities of users and finds the user an identity signs in."""

    def __init__(self, auth: AuthenticationManager) -> None:
        """
        Initialize the identity manager.

        :param auth: The authentication manager that holds the users and the database.
        """
        self._auth = auth
        # Holds finding the user of an identity and linking or creating it together, so two
        # sign-ins of one new identity cannot both create a user. Also holds checking for another
        # way in and removing an identity or a passkey together
        self.lock = asyncio.Lock()

    async def get_identity(self, issuer: str, subject: str) -> StoredIdentity | None:
        """
        Get the stored external identity with the given issuer and subject, if any.

        :param issuer: The issuer that identifies the identity provider.
        :param subject: The identity provider's id of the account.
        """
        row = await self._auth.database.get_row(
            "user_identities", {"issuer": issuer, "subject": subject}
        )
        return _identity_from_row(row) if row else None

    async def get_user_identities(self, user_id: str) -> list[StoredIdentity]:
        """
        Get the external identities linked to a user.

        :param user_id: The user ID.
        """
        rows = await self._auth.database.get_rows(
            "user_identities", {"user_id": user_id}, order_by="created_at"
        )
        return [_identity_from_row(row) for row in rows]

    async def add_identity(
        self,
        user_id: str,
        provider_id: str,
        identity: ExternalIdentity,
        last_login_at: datetime | None = None,
    ) -> None:
        """
        Link an external identity to a user.

        :param user_id: The ID of the user to link the identity to.
        :param provider_id: The instance ID of the auth provider that verified the identity.
        :param identity: The verified identity.
        :param last_login_at: When the identity signed in, None when it only got linked.
        :raises InvalidDataError: If the identity is already linked to a user.
        """
        try:
            await self._auth.database.insert(
                "user_identities",
                {
                    "identity_id": secrets.token_urlsafe(32),
                    "user_id": user_id,
                    "provider_type": identity.provider_type.value,
                    "provider_id": provider_id,
                    "issuer": identity.issuer,
                    "subject": identity.subject,
                    "email": identity.email,
                    "email_verified": identity.email_verified,
                    "display_name": identity.display_name,
                    "username_hint": identity.username,
                    "claims": json_dumps(identity.claims),
                    "created_at": utc().isoformat(),
                    "last_login_at": last_login_at.isoformat() if last_login_at else None,
                },
            )
        except IntegrityError as err:
            raise InvalidDataError("This identity is already linked to a user") from err

    async def update_identity_snapshot(
        self, identity_id: str, provider_id: str, identity: ExternalIdentity
    ) -> None:
        """
        Store what the identity provider returned for a linked identity at its latest sign-in.

        :param identity_id: The ID of the stored identity.
        :param provider_id: The instance ID of the auth provider that verified the identity.
        :param identity: The verified identity as the provider returned it.
        """
        await self._auth.database.update(
            "user_identities",
            {"identity_id": identity_id},
            {
                "provider_id": provider_id,
                "email": identity.email,
                "email_verified": identity.email_verified,
                "display_name": identity.display_name,
                "username_hint": identity.username,
                "claims": json_dumps(identity.claims),
                "last_login_at": utc().isoformat(),
            },
        )

    async def delete_identity(self, identity_id: str) -> None:
        """
        Unlink an external identity from its user.

        :param identity_id: The ID of the stored identity.
        """
        await self._auth.database.delete("user_identities", {"identity_id": identity_id})

    async def get_linked_identities(self, user_id: str) -> list[UserIdentity]:
        """
        Get everything a user signs in with next to a password, oldest first.

        These are the identities at identity providers and the Home Assistant accounts.

        :param user_id: The user ID.
        """
        return await self._get_linked_identities({"user_id": user_id})

    async def fill_login_methods(self, users: Collection[User]) -> None:
        """
        Set the login_methods of users to the ways each of them can sign in.

        That is "password" for a user who has one, "passkey" for a user who has a usable passkey,
        then the id clients start a sign-in with for each linked identity that can sign in, in the
        order they were linked.

        :param users: The users to set them on.
        """
        # one user is looked up by its id, a listing reads the identities of all users at once
        match = {"user_id": next(iter(users)).user_id} if len(users) == 1 else {}
        methods: dict[str, list[str]] = {
            user.user_id: ["password"] if user.has_password else [] for user in users
        }
        for user_id in await self._auth.passkeys.get_usable_user_ids(match.get("user_id")):
            if user_id in methods:
                methods[user_id].append(PASSKEY_SIGN_IN_METHOD_ID)
        for identity in await self._get_linked_identities(match):
            user_methods = methods.get(identity.user_id)
            method_id = self._get_sign_in_method_id(identity)
            if user_methods is not None and method_id and method_id not in user_methods:
                user_methods.append(method_id)
        for user in users:
            user.login_methods = methods[user.user_id]

    async def unlink_identity(
        self, user_id: str, identity_id: str, *, keep_last: bool
    ) -> UserIdentity:
        """
        Unlink one of the identities get_linked_identities returns and return what it was.

        :param user_id: The ID of the user that has the identity.
        :param identity_id: The ID of the identity.
        :param keep_last: Refuse to unlink the last way the user has to sign in.
        :raises InvalidDataError: If the user has no such identity, or it is the last way in.
        """
        # under the lock, so two unlinks at once can not each leave the other as the last way in
        async with self.lock:
            linked = await self.get_linked_identities(user_id)
            identity = next((one for one in linked if one.identity_id == identity_id), None)
            if not identity:
                raise InvalidDataError(
                    "This sign-in is not linked to the user", translation_key="identity_not_found"
                )
            if keep_last:
                await self.ensure_other_way_in(user_id, identity_id)
            if identity.provider_type == AuthProviderType.HOME_ASSISTANT:
                await self._auth.database.delete("user_auth_providers", {"link_id": identity_id})
            else:
                await self.delete_identity(identity_id)
            return identity

    async def ensure_other_way_in(self, user_id: str, without: str) -> None:
        """
        Raise when a user can not sign in any more without one of its identities or passkeys.

        The caller holds the lock until the identity or passkey is removed.

        :param user_id: The user ID.
        :param without: The identity_id or credential_id that is about to be removed.
        :raises InvalidDataError: If it is the last way in.
        """
        if (
            await self._can_use_password(user_id)
            or any(
                self._get_sign_in_method_id(one)
                for one in await self.get_linked_identities(user_id)
                if one.identity_id != without
            )
            or any(
                one.usable
                for one in await self._auth.passkeys.list_passkeys(user_id)
                if one.credential_id != without
            )
        ):
            return
        raise InvalidDataError(
            "This is the only way the user can sign in", translation_key="last_sign_in_method"
        )

    async def resolve_federated_user(
        self, identity: ExternalIdentity, pending: PendingLogin, provisioning: ProvisioningSettings
    ) -> User:
        """
        Return the user an external identity signs in, linking or creating it as allowed.

        An identity that is linked signs its user in. Any other is linked to the user whose
        email address the identity provider verified for it, else to a new user when the auth
        provider creates users. A username never links, and an administrator is never linked by
        email address.

        :param identity: The verified identity an auth provider returned.
        :param pending: The sign-in the identity was verified for.
        :param provisioning: What the auth provider allows for an identity without a user.
        :raises AuthenticationFailed: If no user may sign in with the identity.
        """
        if pending.purpose == "link":
            return await self.link_identity(pending.link_user_id, pending.provider_id, identity)
        async with self.lock:
            stored = await self.get_identity(identity.issuer, identity.subject)
            if stored:
                user = await self._auth.get_user(stored.user_id, include_disabled=True)
                if user:
                    if not user.enabled:
                        raise user_disabled_error()
                    await self.update_identity_snapshot(
                        stored.identity_id, pending.provider_id, identity
                    )
                    return user
                await self.delete_identity(stored.identity_id)
            user = await self._get_user_by_verified_email(identity)
            if not user and provisioning.create_users:
                user = await self._create_user_for_identity(identity, provisioning)
            if not user:
                raise AuthenticationFailed(
                    "No Music Assistant account belongs to this sign-in. Please ask an administrator. "
                    "To use another account, sign out at the identity provider first.",
                    translation_key="login_no_account",
                )
            await self.add_identity(
                user.user_id, pending.provider_id, identity, last_login_at=utc()
            )
            return user

    async def link_identity(
        self, user_id: str | None, provider_id: str, identity: ExternalIdentity
    ) -> User:
        """
        Link an external identity to the user who asked for it and return that user.

        :param user_id: The ID of the user.
        :param provider_id: The instance ID of the auth provider that verified the identity.
        :param identity: The verified identity.
        :raises AuthenticationFailed: If the identity is linked to another user, or the user
            can not have a sign-in linked.
        """
        async with self.lock:
            user = await self.get_linkable_user(user_id)
            stored = await self.get_identity(identity.issuer, identity.subject)
            if stored and stored.user_id == user.user_id:
                return user
            if stored and await self._auth.get_user(stored.user_id, include_disabled=True):
                raise AuthenticationFailed(
                    "This sign-in is linked to another user",
                    translation_key="login_identity_linked_elsewhere",
                )
            if stored:
                await self.delete_identity(stored.identity_id)
            await self.add_identity(user.user_id, provider_id, identity)
            self._auth.logger.info("Sign-in linked to user '%s'", user.username)
            return user

    async def can_link_identity(self, user: User, identity: ExternalIdentity) -> bool:
        """
        Return whether a user can link an identity that it does not hold yet.

        :param user: The user.
        :param identity: The verified identity.
        """
        if not user.enabled or not can_have_identities(user):
            return False
        stored = await self.get_identity(identity.issuer, identity.subject)
        return not stored or not await self._auth.get_user(stored.user_id, include_disabled=True)

    async def get_linkable_user(self, user_id: str | None) -> User:
        """
        Return the user that asked to have a sign-in linked.

        :param user_id: The ID of the user.
        :raises AuthenticationFailed: If the user can not have a sign-in linked.
        """
        user = await self._auth.get_user(user_id) if user_id else None
        if not user or not can_have_identities(user):
            raise AuthenticationFailed("This user can not have a sign-in linked")
        return user

    async def _get_linked_identities(self, match: dict[str, str]) -> list[UserIdentity]:
        """
        Return the linked identities whose rows match, oldest first.

        :param match: The columns to match, which both tables have; empty for all of them.
        """
        stored = await self._auth.database.get_rows("user_identities", match or None, limit=0)
        links = await self._auth.database.get_rows(
            "user_auth_providers",
            {**match, "provider_type": AuthProviderType.HOME_ASSISTANT.value},
            limit=0,
        )
        linked = [
            *(self._linked_from_stored(_identity_from_row(row)) for row in stored),
            *(self._linked_from_home_assistant(row) for row in links),
        ]
        return sorted(linked, key=lambda identity: identity.created_at)

    def _linked_from_stored(self, stored: StoredIdentity) -> UserIdentity:
        """
        Return a stored identity as clients get it, without its subject and claims.

        :param stored: The stored identity.
        """
        return UserIdentity(
            identity_id=stored.identity_id,
            user_id=stored.user_id,
            provider_type=stored.provider_type,
            provider_id=stored.provider_id,
            provider_name=self._auth.get_sign_in_label(stored.provider_id)
            or urlsplit(stored.issuer).hostname
            or stored.issuer,
            issuer=stored.issuer,
            email=stored.email,
            email_verified=stored.email_verified,
            display_name=stored.display_name,
            created_at=stored.created_at,
            last_login_at=stored.last_login_at,
        )

    def _linked_from_home_assistant(self, row: Mapping[str, Any]) -> UserIdentity:
        """
        Return the link to a Home Assistant account as clients get it.

        :param row: The user_auth_providers row.
        """
        provider_id = AuthProviderType.HOME_ASSISTANT.value
        return UserIdentity(
            identity_id=row["link_id"],
            user_id=row["user_id"],
            provider_type=AuthProviderType.HOME_ASSISTANT,
            provider_id=provider_id,
            provider_name=self._auth.get_sign_in_label(provider_id) or "Home Assistant",
            issuer=provider_id,
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def _get_sign_in_method_id(self, identity: UserIdentity) -> str | None:
        """
        Return the id clients start a sign-in with a linked identity with, None if it can not.

        :param identity: The linked identity.
        """
        if (
            identity.provider_type == AuthProviderType.HOME_ASSISTANT
            and self._auth.mass.running_as_hass_addon
        ):
            # the add-on signs a Home Assistant account in without an auth provider
            return AuthProviderType.HOME_ASSISTANT.value
        return self._auth.get_sign_in_method_id(identity.provider_id)

    async def _can_use_password(self, user_id: str) -> bool:
        """
        Return whether a password is a lasting way for a user to sign in.

        :param user_id: The user ID.
        """
        user = await self._auth.get_user(user_id, include_disabled=True)
        if not user or not user.has_password:
            return False
        if user.role == UserRole.ADMIN:
            return True
        # the stored setting decides: what is in force can let a password in for a while only
        return (await self._auth.policy.get_policy()).password_login_enabled

    async def _get_user_by_verified_email(self, identity: ExternalIdentity) -> User | None:
        """
        Return the user that holds the email address verified for an identity, if any.

        :param identity: The verified identity.
        :raises AuthenticationFailed: If the user is disabled, is an administrator, or already
            signs in with another identity of the same issuer.
        """
        if not identity.email or not identity.email_verified:
            return None
        user = await self._auth.get_user_by_email(identity.email, include_disabled=True)
        if not user:
            return None
        if not user.enabled:
            raise user_disabled_error()
        if not can_have_identities(user):
            return None
        # an email address is only as good as the identity provider that verified it, which is
        # not enough to give administrator access
        if user.role == UserRole.ADMIN:
            self._auth.logger.warning(
                "Sign-in refused: administrator '%s' has its email address, but did not link it",
                user.username,
            )
            raise AuthenticationFailed(
                "An administrator account has your email address, and this sign-in is not linked to "
                "it yet. Sign in another way, for example with your password, and link this "
                "sign-in in your profile or in the settings of this sign-in method.",
                translation_key="login_admin_not_linked",
            )
        # an identity provider gives every person one account, so a second one that has the
        # address of the user may well be of somebody else
        if any(
            stored.issuer == identity.issuer
            for stored in await self.get_user_identities(user.user_id)
        ):
            self._auth.logger.warning(
                "Sign-in refused: user '%s' has its email address, but is linked to another "
                "account at %s",
                user.username,
                identity.issuer,
            )
            raise AuthenticationFailed(
                "The Music Assistant account with your email address already belongs to another "
                "account at this sign-in service. Sign out there and sign in with that one, or "
                "ask an administrator.",
                translation_key="login_email_linked_elsewhere",
            )
        return user

    async def _create_user_for_identity(
        self, identity: ExternalIdentity, provisioning: ProvisioningSettings
    ) -> User:
        """
        Create the user of an identity that no user is linked to.

        :param identity: The verified identity.
        :param provisioning: The roles the auth provider gives to new users.
        :raises AuthenticationFailed: If the role of the new user can not be given.
        """
        role = next(
            (
                role_id
                for group, role_id in provisioning.role_mapping.items()
                if group in identity.groups
            ),
            provisioning.default_role,
        )
        if role not in {allowed.role_id for allowed in self._auth.get_provisioning_roles()}:
            self._auth.logger.warning(
                "No user created for a sign-in: the role %s can not be given to it", role
            )
            raise AuthenticationFailed(
                "No account could be created the way this sign-in method is set up",
                translation_key="login_role_unavailable",
            )
        email_name = (identity.email or "").partition("@")[0]
        username = await self._get_free_username(identity.username or email_name)
        email = identity.email if identity.email_verified else None
        if email and await self._auth.get_user_by_email(email, include_disabled=True):
            email = None
        user = await self._auth.create_user(
            username,
            role=role,
            display_name=identity.display_name,
            avatar_url=identity.avatar_url,
            email=email,
        )
        self._auth.logger.info("User '%s' created for a sign-in (role: %s)", username, role)
        return user

    async def _get_free_username(self, wanted: str) -> str:
        """
        Return a username no user holds, as close to the wanted one as possible.

        :param wanted: The name the identity provider has for the user, which may be empty.
        :raises AuthenticationFailed: If no username can be found.
        """
        base = normalize_username(wanted)[:PROVISIONED_USERNAME_MAX_LENGTH]
        if len(base) < USERNAME_MIN_LENGTH:
            base = "user"
        candidates = [base, *(f"{base}-{number}" for number in range(2, 10))]
        candidates.append(f"{base}-{secrets.token_hex(8)}")
        for candidate in candidates:
            try:
                await self._auth.ensure_valid_username(candidate)
            except InvalidDataError:
                continue
            return candidate
        raise AuthenticationFailed("No username is free for a new user")


def can_have_identities(user: User) -> bool:
    """
    Return whether a sign-in at an identity provider can be linked to a user.

    :param user: The user.
    """
    return user.role not in IDENTITY_FREE_ROLES


def user_disabled_error() -> AuthenticationFailed:
    """Return the error that refuses the sign-in of a disabled user."""
    return AuthenticationFailed("User account is disabled", translation_key="user_account_disabled")


def _identity_from_row(row: Mapping[str, Any]) -> StoredIdentity:
    """
    Build a stored identity from its user_identities row.

    :param row: The user_identities row.
    """
    last_login_at = row["last_login_at"]
    return StoredIdentity(
        identity_id=row["identity_id"],
        user_id=row["user_id"],
        provider_type=AuthProviderType(row["provider_type"]),
        provider_id=row["provider_id"],
        issuer=row["issuer"],
        subject=row["subject"],
        created_at=datetime.fromisoformat(row["created_at"]),
        email=row["email"],
        email_verified=bool(row["email_verified"]),
        display_name=row["display_name"],
        username_hint=row["username_hint"],
        claims=json_loads(row["claims"]),
        last_login_at=datetime.fromisoformat(last_login_at) if last_login_at else None,
    )
