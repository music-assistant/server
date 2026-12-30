"""Authentication of the requests to the builtin MCP server."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.auth import AuthProviderType, Scope
from yarl import URL

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    current_user,
    get_authenticated_user,
    has_scope,
    resolve_impersonated_user,
    set_current_token,
    set_current_user,
    set_impersonated_user,
)

from .registry import ToolError

if TYPE_CHECKING:
    from aiohttp import web
    from music_assistant_models.auth import User

    from music_assistant.mass import MusicAssistant

# The path of the MCP endpoint on the webserver
MCP_PATH: Final = "/mcp"
# The key in the _meta of a tools/call request that holds the id of the Home Assistant user
# the call is made for, as Home Assistant sends it (reverse-DNS prefix, as the MCP spec asks)
META_HA_USER_ID: Final = "io.home-assistant/user_id"


def get_issuer(mass: MusicAssistant) -> str | None:
    """
    Return the address OAuth clients know this server by, None when they can not sign in to it.

    That is the External URL, when it uses https and has no path.

    :param mass: The Music Assistant instance.
    """
    url = URL(mass.webserver.external_url or "")
    if url.scheme != "https" or not url.host or url.raw_path not in ("", "/"):
        return None
    return str(url.origin())


def get_request_issuer(mass: MusicAssistant, request: web.Request) -> str | None:
    """
    Return the issuer when the request came in on its address, else None.

    :param mass: The Music Assistant instance.
    :param request: The aiohttp request.
    """
    issuer = get_issuer(mass)
    host = request.headers.get("X-Forwarded-Host") or request.host
    try:
        return issuer if issuer == str(URL(f"https://{host}").origin()) else None
    except ValueError:
        return None


def get_resource(issuer: str) -> str:
    """
    Return the URL that names the MCP endpoint in the access token of an OAuth client.

    :param issuer: The address OAuth clients know this server by.
    """
    return f"{issuer}{MCP_PATH}"


async def authenticate_request(request: web.Request) -> User | None:
    """
    Authenticate the request and set the user and token of the request context.

    :param request: The aiohttp request.
    :return: The authenticated user, None when the request is not authenticated.
    """
    token: str | None = None
    issuer = get_issuer(request.app["mass"])
    user = await get_authenticated_user(request, get_resource(issuer) if issuer else None)
    auth_header = request.headers.get("Authorization", "")
    if user and auth_header.lower().startswith("bearer "):
        token = auth_header[7:]
    set_current_user(user)
    set_current_token(token)
    set_impersonated_user(None)
    return user


async def impersonate_home_assistant_user(mass: MusicAssistant, params: dict[str, Any]) -> None:
    """
    Act as the Home Assistant user named in the _meta of a tools/call request, if linked.

    Only applies to a request of a user that may act for another user (the users.impersonate
    scope), such as the Home Assistant system user. A Home Assistant user that is not linked
    to a Music Assistant user leaves the request running as the authenticated user.

    :param mass: The Music Assistant instance.
    :param params: The params of the tools/call request.
    :raises ToolError: When the linked Music Assistant account is disabled.
    """
    authenticated_user = current_user.get()
    if authenticated_user is None or not has_scope(authenticated_user, Scope.USERS_IMPERSONATE):
        return
    meta = params.get("_meta")
    ha_user_id = meta.get(META_HA_USER_ID) if isinstance(meta, dict) else None
    if not isinstance(ha_user_id, str) or not ha_user_id:
        return
    linked_user = await mass.webserver.auth.get_user_by_provider_link(
        AuthProviderType.HOME_ASSISTANT, ha_user_id, include_disabled=True
    )
    if linked_user is None:
        return
    if not linked_user.enabled:
        raise ToolError(f"The Music Assistant account of {linked_user.username} is disabled")
    set_impersonated_user(
        await resolve_impersonated_user(
            mass, AuthProviderType.HOME_ASSISTANT, ha_user_id, required=False
        )
    )
