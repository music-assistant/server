"""The options that decide what an identity without a user gets at its sign-in."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from music_assistant_models.auth import UserRole
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.auth_provider import ProvisioningSettings

from .constants import CONF_CREATE_USERS, CONF_DEFAULT_ROLE, CONF_ROLE_MAPPING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant_models.auth import Role
    from music_assistant_models.config_entries import ConfigValueType

# what separates the group from the role in an entry of the role mapping
ROLE_SEPARATOR: Final = "="
# the slugs of the errors that tell what is wrong with a role mapping
ROLE_MAPPING_INVALID: Final = "role_mapping_invalid"
ROLE_UNKNOWN: Final = "role_unknown"


class RoleMappingError(ValueError):
    """A role mapping that can not be used, with the slug of the error that tells why."""


def get_provisioning_entries(
    roles: Sequence[Role],
    *,
    stored_mapping: Sequence[ConfigValueType] = (),
    validate_role_mapping: bool = True,
) -> list[ConfigEntry]:
    """
    Return the entries that ask whether to create users, and with which role.

    :param roles: The roles a new user can get.
    :param stored_mapping: The entries of the role mapping that are stored, which stay valid
        when their role is renamed or deleted.
    :param validate_role_mapping: Whether the entry of the role mapping refuses a mapping
        that can not be used; a caller that tells what is wrong with it turns this off.
    """
    return [
        ConfigEntry(key=CONF_CREATE_USERS, type=ConfigEntryType.BOOLEAN, default_value=False),
        ConfigEntry(
            key=CONF_DEFAULT_ROLE,
            type=ConfigEntryType.STRING,
            default_value=UserRole.USER.value,
            options=[ConfigValueOption(title=role.name, value=role.role_id) for role in roles],
            depends_on=CONF_CREATE_USERS,
        ),
        ConfigEntry(
            key=CONF_ROLE_MAPPING,
            type=ConfigEntryType.STRING,
            # no options: the groups are those of the identity provider
            multi_value=True,
            default_value=[],
            required=False,
            depends_on=CONF_CREATE_USERS,
            validate=(
                (lambda value: _is_valid_role_mapping(value, roles, stored_mapping))
                if validate_role_mapping
                else None
            ),
        ),
    ]


def check_role_mapping(value: ConfigValueType, roles: Sequence[Role]) -> None:
    """
    Raise when a role mapping can not be stored.

    :param value: The entries of the role mapping option.
    :param roles: The roles a new user can get.
    :raises RoleMappingError: If an entry is not of the form group=role, or names a role
        that a new user can not get.
    """
    for role in _parse_role_mapping(value).values():
        if _get_role_id(role, roles) is None:
            raise RoleMappingError(ROLE_UNKNOWN)


def get_provisioning_settings(
    create_users: ConfigValueType,
    default_role: ConfigValueType,
    role_mapping: ConfigValueType,
    roles: Sequence[Role],
) -> ProvisioningSettings:
    """
    Return the provisioning that the stored options ask for.

    A role of the mapping that no longer exists stays as it was entered, which gives the
    members of its group no user instead of the default role.

    :param create_users: The value of the option that turns creating users on.
    :param default_role: The value of the option with the role of a new user.
    :param role_mapping: The value of the option with the role of each group.
    :param roles: The roles a new user can get.
    :raises RoleMappingError: If an entry of the role mapping is not of the form group=role.
    """
    return ProvisioningSettings(
        create_users=bool(create_users),
        default_role=str(default_role or UserRole.USER.value),
        role_mapping={
            group: _get_role_id(role, roles) or role
            for group, role in _parse_role_mapping(role_mapping or []).items()
        },
    )


def _parse_role_mapping(value: ConfigValueType) -> dict[str, str]:
    """
    Return the role of each group as it was entered, from entries of the form group=role.

    :param value: The entries of the role mapping option.
    :raises RoleMappingError: If an entry has another form.
    """
    if not isinstance(value, list):
        raise RoleMappingError(ROLE_MAPPING_INVALID)
    role_mapping: dict[str, str] = {}
    for entry in value:
        # the role is what follows the last separator, as a group name may hold one itself
        group, separator, role = str(entry).rpartition(ROLE_SEPARATOR)
        group = group.strip()
        role = role.strip()
        if not separator or not group or not role:
            raise RoleMappingError(ROLE_MAPPING_INVALID)
        # the first entry of a group counts
        role_mapping.setdefault(group, role)
    return role_mapping


def _get_role_id(role: str, roles: Sequence[Role]) -> str | None:
    """
    Return the id of the role that an entry of the role mapping names, by its id or its name.

    :param role: The role as it was entered.
    :param roles: The roles a new user can get.
    """
    if any(candidate.role_id == role for candidate in roles):
        return role
    return next(
        (candidate.role_id for candidate in roles if candidate.name.casefold() == role.casefold()),
        None,
    )


def _is_valid_role_mapping(
    value: ConfigValueType, roles: Sequence[Role], stored_mapping: Sequence[ConfigValueType]
) -> bool:
    """
    Return whether a role mapping can be stored.

    :param value: The entries of the role mapping option.
    :param roles: The roles a new user can get.
    :param stored_mapping: The entries that are stored already, which are not checked again.
    """
    if isinstance(value, list):
        value = [str(entry) for entry in value if entry not in stored_mapping]
    try:
        check_role_mapping(value or [], roles)
    except RoleMappingError:
        return False
    return True
