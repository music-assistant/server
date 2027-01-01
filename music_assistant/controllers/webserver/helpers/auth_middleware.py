"""Authentication helpers for HTTP requests and WebSocket connections."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import TracebackType
from typing import TYPE_CHECKING, Any, Final, Self, cast

from music_assistant_models.auth import AuthProviderType, Scope, User, UserRole
from music_assistant_models.errors import (
    AuthenticationFailed,
    InsufficientPermissions,
    InvalidDataError,
    UserNotFoundError,
)

from music_assistant.constants import (
    HASSIO_SUPERVISOR_IP,
    HOMEASSISTANT_SYSTEM_USER,
    MASS_LOGGER_NAME,
)

from .auth_providers import (
    HomeAssistantLinkRefused,
    get_ha_user_details,
    get_ha_user_role,
    get_or_create_ha_user,
)

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.auth")

if TYPE_CHECKING:
    from aiohttp import web

    from music_assistant import MusicAssistant
    from music_assistant.models.player import Player

# Context key for storing authenticated user in request
USER_CONTEXT_KEY = "authenticated_user"
# API websocket query parameter and Sendspin auth message field with which a browser
# identifies itself over Home Assistant Ingress
INGRESS_CLIENT_KEY: Final = "ingress_client_key"

# Scopes of the guest role, which only reads players and queues
_GUEST_SCOPES: Final[frozenset[Scope]] = frozenset(
    {
        Scope.LIBRARY_READ,
        Scope.PLAYERS_READ,
        Scope.QUEUES_READ,
        Scope.PROVIDERS_READ,
        Scope.CONFIG_PLAYERS_READ,
    }
)
# Scopes every other role holds
_BASE_SCOPES: Final[frozenset[Scope]] = _GUEST_SCOPES | {
    Scope.PLAYERS_CONTROL,
    Scope.QUEUES_CONTROL,
}
_MEMBER_SCOPES: Final[frozenset[Scope]] = _BASE_SCOPES | {
    Scope.LIBRARY_WRITE,
    Scope.CONFIG_PROVIDERS_READ,
    Scope.CONFIG_CORE_READ,
    Scope.USERS_INVITE,
    Scope.SYSTEM_READ,
}

# Scopes granted to each of the builtin user roles, which are defined here and never stored.
# Roles are identified by their (string) role id, admins may create custom roles as well
# (see set_custom_role_scopes): a role id that is neither builtin nor custom grants no scopes.
ROLE_SCOPES: Final[Mapping[str, frozenset[Scope]]] = {
    UserRole.ADMIN: frozenset({Scope.ALL}),
    UserRole.USER: _MEMBER_SCOPES | {Scope.CONFIG_PROVIDERS_OWN},
    UserRole.GUEST: _GUEST_SCOPES,
    # service accounts (such as the Home Assistant integration) get slightly
    # elevated rights over a regular user, but can not own a music source
    UserRole.SERVICE: (
        _MEMBER_SCOPES | {Scope.CONFIG_PLAYERS_WRITE, Scope.USERS_READ, Scope.USERS_IMPERSONATE}
    ),
}

# Scopes that stay with the builtin admin role, as each one reaches past a household member
# into accounts, the private things of other members or the server itself: users.manage sets
# the password of any user, users.impersonate acts as any user, library.manage manages every
# playlist including private ones, config.providers.write reconfigures every provider
# including the Home Assistant plugin that signs users in, config.core.write changes the
# addresses and sign-up settings of the server and system.manage runs its maintenance
CUSTOM_ROLE_FORBIDDEN_SCOPES: Final[frozenset[Scope]] = frozenset(
    {
        Scope.ALL,
        Scope.UNKNOWN,
        Scope.USERS_MANAGE,
        Scope.USERS_IMPERSONATE,
        Scope.LIBRARY_MANAGE,
        Scope.CONFIG_PROVIDERS_WRITE,
        Scope.CONFIG_CORE_WRITE,
        Scope.SYSTEM_MANAGE,
    }
)
# Scopes a custom role holds along with a scope that is of no use without them
_CUSTOM_ROLE_IMPLIED_SCOPES: Final[Mapping[Scope, frozenset[Scope]]] = {
    Scope.CONFIG_PLAYERS_WRITE: frozenset({Scope.CONFIG_PLAYERS_READ}),
    Scope.CONFIG_PROVIDERS_OWN: frozenset({Scope.CONFIG_PROVIDERS_READ}),
}
# Scopes granted to each of the custom roles, by role id (see set_custom_role_scopes)
_custom_role_scopes: Final[dict[str, frozenset[Scope]]] = {}

# ContextVar for tracking current user and token across async calls
current_user: ContextVar[User | None] = ContextVar("current_user", default=None)
current_token: ContextVar[str | None] = ContextVar("current_token", default=None)
# ContextVar to impersonate another user. Admin permissions required. Used in HA context.
impersonated_user: ContextVar[User | None] = ContextVar("impersonated_user", default=None)
# ContextVar for tracking the sendspin player associated with the current connection
sendspin_player_id: ContextVar[str | None] = ContextVar("sendspin_player_id", default=None)
# ContextVar for tracking the websocket client id associated with the current connection
current_client_id: ContextVar[str | None] = ContextVar("current_client_id", default=None)
# ContextVar for tracking the network address a stateless API request came from.
# A reverse proxy or Home Assistant Ingress presents its own address for every client
# behind it, so this identifies a caller far less precisely than a client id does.
current_peer_address: ContextVar[str | None] = ContextVar("current_peer_address", default=None)


async def get_authenticated_user(request: web.Request, resource: str | None = None) -> User | None:
    """
    Get authenticated user from request.

    :param request: The aiohttp request.
    :param resource: The URL of the resource the request is for, to also accept a token that only
        works with that resource.
    """
    # Return the user resolved by an earlier call on this same request
    if USER_CONTEXT_KEY in request:
        return cast("User | None", request[USER_CONTEXT_KEY])

    mass: MusicAssistant = request.app["mass"]

    # Check for Home Assistant Ingress connections
    if is_request_from_ingress_proxy(request):
        user = await resolve_ingress_user(mass, request.headers)
        # Store in request context
        request[USER_CONTEXT_KEY] = user
        return user

    # Try to authenticate from Authorization header
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        return None

    # Expected format: "Bearer <token>"
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None

    token = parts[1]

    # Authenticate with token (works for both user tokens and API keys)
    user = await mass.webserver.auth.authenticate_with_token(token, resource)
    if user:
        # Security: Deny homeassistant system user on regular (non-Ingress) webserver
        if not is_request_from_ingress(request) and user.username == HOMEASSISTANT_SYSTEM_USER:
            # Reject system user on regular webserver (should only use Ingress server)
            return None

        # Store in request context
        request[USER_CONTEXT_KEY] = user

    return user


async def resolve_ingress_user(mass: MusicAssistant, headers: Mapping[str, str]) -> User | None:
    """
    Resolve the user of a Home Assistant Ingress request, creating it on a first sign-in.

    A Home Assistant account without a username (one that signs in to Home Assistant only
    through another auth provider, such as OpenID Connect) is never matched to an existing user
    by name: it gets a user of its own on its first sign-in.

    :param mass: The MusicAssistant instance.
    :param headers: The request headers Home Assistant Ingress sets.
    :return: The user, or None when the headers name no Home Assistant user, the user is not
        linked yet and Home Assistant can not confirm it or may not link it to the user of
        that name, or its account is disabled.
    """
    ingress_user_id = headers.get("X-Remote-User-ID")
    ingress_username = headers.get("X-Remote-User-Name")
    ingress_display_name = headers.get("X-Remote-User-Display-Name")

    # The Supervisor sends the username only for an account that has one in Home Assistant
    if not ingress_user_id:
        return None
    user_label = ingress_username or ingress_user_id

    ha_username, ha_display_name, picture_path = await get_ha_user_details(mass, ingress_user_id)
    linked_user = await mass.webserver.auth.get_user_by_provider_link(
        AuthProviderType.HOME_ASSISTANT, ingress_user_id, include_disabled=True
    )
    if linked_user is None and not await _is_confirmed_ha_account(
        mass, ingress_user_id, ingress_username, ha_username
    ):
        LOGGER.warning(
            "Refused Home Assistant Ingress sign-in for %s: "
            "Home Assistant could not confirm the user",
            user_label,
        )
        return None
    # Ingress users are created on first sign-in, as HA already authenticated them
    try:
        user = await get_or_create_ha_user(
            mass,
            ingress_user_id,
            # an account without a username gets its user ID, as on the Home Assistant login
            ha_username or ingress_username or ingress_user_id,
            ha_display_name or ingress_display_name,
            picture_path,
            allow_create=True,
            match_username=bool(ha_username),
        )
    except HomeAssistantLinkRefused:
        return None
    if user and not user.enabled:
        LOGGER.warning(
            "Refused Home Assistant Ingress sign-in for %s: "
            "the Music Assistant account %s is disabled",
            user_label,
            user.username,
        )
        return None
    return user


def has_scope(user: User, scope: Scope | tuple[Scope, ...]) -> bool:
    """
    Check if the given user is granted the given scope (through its role).

    :param user: The user to check.
    :param scope: The scope required, or a tuple of scopes of which one suffices.
    """
    role_scopes = ROLE_SCOPES.get(user.role)
    if role_scopes is None:
        role_scopes = _custom_role_scopes.get(user.role, frozenset())
    if Scope.ALL in role_scopes:
        return True
    if isinstance(scope, tuple):
        return any(one in role_scopes for one in scope)
    return scope in role_scopes


def custom_role_scopes(scopes: Iterable[Scope]) -> list[Scope]:
    """
    Return the sorted scopes a custom role holds when it is granted the given scopes.

    A custom role always reads the library, players, player settings, queues and providers,
    controls players and queues, and holds the scopes that a granted scope is of no use without.

    :param scopes: The scopes to grant the custom role.
    :raises InvalidDataError: If a custom role can not be granted one of the scopes.
    """
    granted = set(scopes)
    if refused := granted & CUSTOM_ROLE_FORBIDDEN_SCOPES:
        raise InvalidDataError(
            f"A custom role can not be granted {', '.join(sorted(refused))}",
            translation_key="role_scope_not_allowed",
        )
    for scope in list(granted):
        granted |= _CUSTOM_ROLE_IMPLIED_SCOPES.get(scope, frozenset())
    return sorted(granted | _BASE_SCOPES)


def set_custom_role_scopes(role_scopes: Mapping[str, Iterable[Scope]]) -> None:
    """
    Set the scopes granted by the custom roles, replacing the ones set before.

    :param role_scopes: The scopes each custom role grants, by role id.
    """
    _custom_role_scopes.clear()
    _custom_role_scopes.update(
        {role_id: frozenset(scopes) for role_id, scopes in role_scopes.items()}
    )


async def resolve_impersonated_user(
    mass: MusicAssistant,
    provider_type: AuthProviderType,
    provider_user_id: str,
    required: bool = True,
    required_scope: Scope | tuple[Scope, ...] | None = None,
) -> User | None:
    """
    Resolve and validate the user to impersonate for the current call.

    A builtin user is looked up by user_id or username, users of other auth providers
    by their provider link. The authenticated caller may always impersonate itself,
    impersonating another user requires the users.impersonate scope. The target must hold
    the command's required scope itself, so impersonation never grants more than its role.

    :param mass: The MusicAssistant instance.
    :param provider_type: The auth provider the user reference belongs to.
    :param provider_user_id: The user's id at that provider.
    :param required: Raise if the user cannot be found, instead of
        resolving to None (no impersonation).
    :param required_scope: The scope(s) the command requires, None for no check.
    """
    authenticated_user = current_user.get()
    if authenticated_user is None:
        raise InsufficientPermissions("Authentication is necessary to impersonate another user.")
    if provider_type == AuthProviderType.BUILTIN:
        # a builtin identity is the MA account itself: resolve directly instead of through
        # the provider link table, whose builtin rows hold credentials (password hashes)
        target_user = await mass.webserver.auth.get_user(provider_user_id)
        if target_user is None:
            target_user = await mass.webserver.auth.get_user_by_username(provider_user_id)
    else:
        target_user = await mass.webserver.auth.get_user_by_provider_link(
            provider_type, provider_user_id
        )
    if target_user is None:
        if not required:
            return None
        if provider_type == AuthProviderType.BUILTIN:
            raise UserNotFoundError(
                f"A user with user id or name {provider_user_id} is not available.",
                translation_args=[provider_user_id],
            )
        raise UserNotFoundError(
            f"A user linked to {provider_type.value} user id {provider_user_id} is not available.",
            translation_args=[provider_user_id],
        )
    if target_user.user_id != authenticated_user.user_id and not has_scope(
        authenticated_user, Scope.USERS_IMPERSONATE
    ):
        raise InsufficientPermissions(
            "The users.impersonate scope is required to impersonate another user."
        )
    if required_scope and not has_scope(target_user, required_scope):
        scopes = required_scope if isinstance(required_scope, tuple) else (required_scope,)
        raise InsufficientPermissions(
            f"The impersonated user lacks the {' or '.join(map(str, scopes))} scope"
        )
    return target_user


async def resolve_command_impersonation(
    mass: MusicAssistant,
    args: dict[str, Any],
    required_scope: Scope | tuple[Scope, ...] | None = None,
) -> User | None:
    """
    Pop and resolve the optional impersonation argument for an API command invocation.

    The user argument is either a user_id/username string, or a dict referencing the
    user by auth provider: {"provider": ..., "user_id": ..., "required": ...}.

    Returns the user to impersonate for the command, or None if no
    impersonation was requested.

    :param mass: The MusicAssistant instance.
    :param args: The (mutable) arguments dict of the incoming command.
    :param required_scope: The scope(s) the command requires; the impersonated user
        must hold it as well, so impersonation never grants more than its own role.
    """
    user_arg = args.pop("user", None)
    # username is accepted as (deprecated) alias for user
    username_arg = args.pop("username", None)
    # deliberately treat None and empty values as "no impersonation requested":
    # optional fields in automations/scripts commonly template to an empty string
    target = user_arg or username_arg
    if not target:
        return None
    if isinstance(target, Mapping):
        return await resolve_impersonated_user(
            mass, *_parse_provider_user_arg(target), required_scope=required_scope
        )
    return await resolve_impersonated_user(
        mass, AuthProviderType.BUILTIN, str(target), required_scope=required_scope
    )


def _parse_provider_user_arg(value: Mapping[str, Any]) -> tuple[AuthProviderType, str, bool]:
    """Validate and unpack the dict form of the user impersonation argument."""
    provider = value.get("provider")
    user_id = value.get("user_id")
    required = value.get("required", True)
    # explicit membership check: AuthProviderType coerces unknown values to UNKNOWN, and
    # UNKNOWN itself names no provider a user could be linked to
    if (
        not isinstance(provider, str)
        or provider not in AuthProviderType
        or provider == AuthProviderType.UNKNOWN
    ):
        raise InvalidDataError(f"Invalid auth provider type: {provider}")
    if not isinstance(user_id, str) or not user_id:
        raise InvalidDataError("A user_id is required to impersonate a user by auth provider.")
    if not isinstance(required, bool):
        raise InvalidDataError("The required field of the user argument must be a boolean.")
    return AuthProviderType(provider), user_id, required


def get_current_user() -> User | None:
    """
    Get the current authenticated user from context.

    :return: The current user or None if not authenticated.
    """
    if impersonated_user := get_impersonated_user():
        return impersonated_user
    return current_user.get()


def is_own_client_player(player: Player | None) -> bool:
    """
    Return whether the given player is the private client player the caller connected on.

    A private client player (browser session, desktop or mobile app) is bound to the
    connections of the browser or app it runs in, so its owner may always use it regardless
    of their player filter. Only private players qualify, so a shared speaker never counts.
    Another user the caller acts as never connected on it, so it does not count for them.

    :param player: The player to check, or None.
    """
    # a connection is bound to the id of its client's own protocol, attached to its player
    client_protocol = (
        player.attached_protocols.get(get_sendspin_player_id() or "") if player else None
    )
    if client_protocol is None or not client_protocol.private:
        return False
    acting_user = get_impersonated_user()
    authenticated_user = current_user.get()
    return acting_user is None or (
        authenticated_user is not None and acting_user.user_id == authenticated_user.user_id
    )


def player_access_filter(user: User | None) -> list[str] | None:
    """
    Return the player ids the user is limited to, or None when unrestricted.

    An empty player_filter, or the full-access Scope.ALL, leaves the user unrestricted.
    The private client player exemption is per player and not reflected here; use
    has_player_access for an access decision that honors it.

    :param user: The user to check, or None for an unauthenticated caller.
    """
    if user is None or has_scope(user, Scope.ALL):
        return None
    return user.player_filter or None


def has_player_access(user: User | None, player_id: str, player: Player | None = None) -> bool:
    """
    Return whether the given user may use the player (or queue) with the given id.

    A user limited to a player_filter may only use the players in it; an empty filter,
    or the full-access Scope.ALL, leaves the user unrestricted. A user may always use the
    private client player they connected on, even when it is not in their filter.

    :param user: The user to check, or None for an unauthenticated caller.
    :param player_id: The id of the player (or queue) to check access to.
    :param player: The player looked up for that id, when available. Its own id is checked
        instead of the given one (which may be a legacy id), and it honors the private
        client exemption.
    """
    allowed = player_access_filter(user)
    checked_id = player.player_id if player else player_id
    return allowed is None or checked_id in allowed or is_own_client_player(player)


def set_current_user(user: User | None) -> None:
    """
    Set the current authenticated user in context.

    :param user: The user to set as current.
    """
    current_user.set(user)


def get_impersonated_user() -> User | None:
    """
    Get the current impersonated user from context.

    :return: The current impersonated user or None if not existing.
    """
    return impersonated_user.get()


def set_impersonated_user(user: User | None) -> None:
    """
    Set the current impersonated user in context.

    :param user: The user to set as impersonated.
    """
    impersonated_user.set(user)


@contextmanager
def user_auth_context(user: User | None) -> Iterator[None]:
    """
    Run the enclosed block as the given user instead of the requesting one.

    :param user: The user to run the block as; None for the server itself.
    """
    current_user_token = current_user.set(user)
    impersonated_user_token = impersonated_user.set(None)
    try:
        yield
    finally:
        impersonated_user.reset(impersonated_user_token)
        current_user.reset(current_user_token)


@contextmanager
def system_auth_context() -> Iterator[None]:
    """Run the enclosed block as the server itself, without the requesting user."""
    with user_auth_context(None):
        yield


def get_current_token() -> str | None:
    """
    Get the current authentication token from context.

    :return: The current token or None if not authenticated.
    """
    return current_token.get()


def set_current_token(token: str | None) -> None:
    """
    Set the current authentication token in context.

    :param token: The token to set as current.
    """
    current_token.set(token)


def get_sendspin_player_id() -> str | None:
    """
    Get the sendspin player ID associated with the current connection.

    :return: The sendspin player ID or None if not a sendspin connection.
    """
    return sendspin_player_id.get()


def set_sendspin_player_id(player_id: str | None) -> None:
    """
    Set the sendspin player ID for the current connection.

    :param player_id: The sendspin player ID to set.
    """
    sendspin_player_id.set(player_id)


def get_current_client_id() -> str | None:
    """
    Get the websocket client id associated with the current connection.

    :return: The client id, or None if not called from within a websocket command.
    """
    return current_client_id.get()


def set_current_client_id(client_id: str | None) -> None:
    """
    Set the websocket client id for the current connection.

    :param client_id: The client id to set.
    """
    current_client_id.set(client_id)


def get_current_peer_address() -> str | None:
    """
    Get the network address the current stateless API request came from.

    :return: The peer address, or None if the caller is not a stateless API request.
    """
    return current_peer_address.get()


def set_current_peer_address(peer_address: str | None) -> None:
    """
    Set the network address for the current stateless API request.

    :param peer_address: The peer address to set.
    """
    current_peer_address.set(peer_address)


def is_request_from_ingress_proxy(request: web.Request) -> bool:
    """
    Check if request was relayed by the Home Assistant Ingress proxy.

    Only such a request may carry trusted X-Remote-User headers: it must arrive on the
    internal ingress TCP site from the Supervisor's address.

    :param request: The aiohttp request.
    """
    if not is_request_from_ingress(request):
        return False
    peername = request.transport.get_extra_info("peername") if request.transport else None
    return bool(peername and peername[0] == HASSIO_SUPERVISOR_IP)


def is_request_from_ingress(request: web.Request) -> bool:
    """
    Check if request arrived on the internal ingress TCP site (172.30.32.x:8094).

    The site is only reachable from the host network, which is where the Home Assistant
    integration connects with the system user token.

    :param request: The aiohttp request.
    """
    # Check if ingress site is configured in the app
    ingress_site_params = request.app.get("ingress_site")
    if not ingress_site_params:
        # No ingress site configured, can't be an ingress request
        return False

    try:
        # Security: Verify the request came through the ingress site by checking socket
        # to prevent bypassing authentication on the regular webserver
        transport = request.transport
        if transport:
            sockname = transport.get_extra_info("sockname")
            if sockname and len(sockname) >= 2:
                server_ip, server_port = sockname[0], sockname[1]
                expected_ip, expected_port = ingress_site_params
                # Request must match the ingress site's bind address and port
                return bool(server_ip == expected_ip and server_port == expected_port)
    except TypeError, ValueError:
        pass

    return False


class ImpersonatedUser:
    """
    Optional impersonated user context manager, for use by internal (server) code.

    API commands should instead be registered with the allow_impersonation flag,
    which handles impersonation centrally in the command dispatch.

    Nested use possible: passing None for the user is a no-op which preserves
    any impersonation already active in the current context.
    """

    def __init__(self, mass: MusicAssistant, user: str | None) -> None:
        """
        Initialize ImpersonatedUser.

        :param mass: The MusicAssistant instance.
        :param user: The user_id or username of the user to impersonate, or None for a no-op.
        """
        self.mass = mass
        self.user = user
        self.previous_impersonated_user = impersonated_user.get()

    async def __aenter__(self) -> Self:
        """Set the impersonated user if applicable."""
        if self.user is None:
            # no-op: nothing to impersonate (e.g. playback from a hardware button
            # or an external protocol without a user context)
            return self
        set_impersonated_user(
            await resolve_impersonated_user(self.mass, AuthProviderType.BUILTIN, self.user)
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        """Unset the impersonated user."""
        set_impersonated_user(self.previous_impersonated_user)
        return None


async def _is_confirmed_ha_account(
    mass: MusicAssistant,
    ha_user_id: str,
    ingress_username: str | None,
    ha_username: str | None,
) -> bool:
    """
    Return whether Home Assistant confirms the account of an Ingress user not linked yet.

    :param mass: The MusicAssistant instance.
    :param ha_user_id: The Home Assistant user ID from the Ingress headers.
    :param ingress_username: The username from the Ingress headers, if any.
    :param ha_username: The username Home Assistant returned for the user ID, if any.
    """
    if ha_username is not None:
        return True
    if ingress_username:
        # the account has a username, so Home Assistant must confirm that one
        return False
    try:
        await get_ha_user_role(mass, ha_user_id)
    except AuthenticationFailed:
        return False
    return True
