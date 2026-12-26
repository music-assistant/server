"""Constants for the OpenID Connect sign-in provider."""

from __future__ import annotations

from typing import Final

# collected by the setup flow
CONF_PRESET: Final = "preset"
CONF_ISSUER: Final = "issuer"
CONF_CLIENT_ID: Final = "client_id"
CONF_CLIENT_SECRET: Final = "client_secret"  # noqa: S105 - config key
CONF_CLIENT_AUTH_METHOD: Final = "token_endpoint_auth_method"
# options
CONF_SCOPES: Final = "scopes"
CONF_USERNAME_CLAIM: Final = "username_claim"
CONF_DISPLAY_NAME_CLAIM: Final = "display_name_claim"
CONF_GROUPS_CLAIM: Final = "groups_claim"
CONF_CREATE_USERS: Final = "create_users"
CONF_DEFAULT_ROLE: Final = "default_role"
CONF_ROLE_MAPPING: Final = "role_mapping"

DEFAULT_SCOPES: Final = "openid profile email"
DEFAULT_USERNAME_CLAIM: Final = "preferred_username"
DEFAULT_DISPLAY_NAME_CLAIM: Final = "name"
DEFAULT_GROUPS_CLAIM: Final = "groups"
