"""WebSocket client handler for Music Assistant API."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
from concurrent import futures
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

from aiohttp import WSMsgType, web
from music_assistant_models.api import (
    CommandMessage,
    ErrorResultMessage,
    MessageType,
    SuccessResultMessage,
)
from music_assistant_models.auth import Scope, User
from music_assistant_models.enums import EventType
from music_assistant_models.errors import (
    AuthenticationRequired,
    InsufficientPermissions,
    InvalidCommand,
    InvalidToken,
    MusicAssistantError,
)
from music_assistant_models.event import MassEvent
from music_assistant_models.favorite_update import FavoriteUpdate
from music_assistant_models.media_items import MediaItem, Playlist

from music_assistant.constants import (
    HOMEASSISTANT_SYSTEM_USER,
    ROOM_CORRECTION_BLIND_EVENT_ID,
    VERBOSE_LOG_LEVEL,
)
from music_assistant.helpers.api import (
    APICommandHandler,
    api_error_message,
    parse_arguments,
    redact_json_secrets,
    redact_secrets,
    run_api_command,
)
from music_assistant.helpers.provider_access import access_allows, with_derived_provider_filter
from music_assistant.helpers.throttle_retry import RequestPriority, set_request_priority

from .helpers.api_output import api_output_context, client_error_text
from .helpers.auth_middleware import (
    INGRESS_CLIENT_KEY,
    has_scope,
    is_request_from_ingress,
    is_request_from_ingress_proxy,
    player_access_filter,
    resolve_command_impersonation,
    resolve_ingress_user,
    set_current_client_id,
    set_current_token,
    set_current_user,
    set_impersonated_user,
    set_sendspin_player_id,
)
from .helpers.login_flow import (
    AuthTransport,
    get_request_origin,
    set_auth_request_context_resolver,
)

if TYPE_CHECKING:
    from music_assistant.controllers.webserver import WebserverController

MAX_PENDING_MSG = 512
CANCELLATION_ERRORS: Final = (asyncio.CancelledError, futures.CancelledError)
# the events whose object id is the id of a queue
QUEUE_EVENTS: Final = frozenset(
    {
        EventType.QUEUE_ADDED,
        EventType.QUEUE_ITEMS_UPDATED,
        EventType.QUEUE_TIME_UPDATED,
        EventType.QUEUE_UPDATED,
    }
)


class WebsocketClientHandler:
    """Handle an active websocket client connection."""

    def __init__(self, webserver: WebserverController, request: web.Request) -> None:
        """Initialize an active connection."""
        self.webserver = webserver
        self.mass = webserver.mass
        self.request = request
        self.client_id = uuid4().hex
        self.wsock = web.WebSocketResponse(heartbeat=25)
        self._to_write: asyncio.Queue[str | None] = asyncio.Queue(maxsize=MAX_PENDING_MSG)
        self._handle_task: asyncio.Task[Any] | None = None
        self._writer_task: asyncio.Task[None] | None = None
        self._logger = webserver.logger
        self._authenticated_user: User | None = (
            None  # Will be set after auth command or from Ingress
        )
        self._current_token: str | None = None  # Will be set after auth command
        self._token_id: str | None = None  # Will be set after auth for tracking revocation
        self._sendspin_player_id: str | None = None  # Set if client is a sendspin web player
        # id of the private client player the bound sendspin player is attached to
        self._own_player_id: str | None = None
        self._locale: str | None = None  # UI locale declared by the client (auth arg / set_locale)
        self._is_ingress = is_request_from_ingress(request)
        self._is_ingress_proxy = is_request_from_ingress_proxy(request)
        # Home Assistant user and browser key an Ingress connection came in with
        self._ingress_user_id: str | None = None
        self._ingress_client_key: str | None = None
        if self._is_ingress_proxy:
            self._ingress_user_id = request.headers.get("X-Remote-User-ID") or None
            self._ingress_client_key = request.query.get(INGRESS_CLIENT_KEY) or None
        self._events_unsub_callback: Any = None  # Will be set after authentication
        # uris of the personal playlists this client was told are gone
        self._hidden_playlists: set[str] = set()
        # the WebRTC session this connection says it belongs to, which only holds for the
        # connection the gateway opened for that session (see webrtc_session_id)
        self._claimed_webrtc_session_id: str | None = request.query.get("webrtc_session_id")
        # the socket address this connection came from
        self._connected_from: tuple[Any, ...] | None = (
            request.transport.get_extra_info("peername") if request.transport else None
        )
        # try to dynamically detect the base_url of a client if proxied or behind Ingress
        self.base_url: str | None = None
        if forward_host := request.headers.get("X-Forwarded-Host"):
            ingress_path = request.headers.get("X-Ingress-Path", "")
            forward_proto = request.headers.get("X-Forwarded-Proto", request.protocol)
            self.base_url = f"{forward_proto}://{forward_host}{ingress_path}"

    @property
    def token_id(self) -> str | None:
        """Return the id of the auth token this client authenticated with, if any."""
        return self._token_id

    @property
    def authenticated_user(self) -> User | None:
        """Return the user this client authenticated as, if any."""
        return self._authenticated_user

    @property
    def webrtc_session_id(self) -> str | None:
        """Return the id of the WebRTC session this client connected through, if any."""
        if self.webserver.remote_access.is_gateway_connection(
            self._claimed_webrtc_session_id, self._connected_from
        ):
            return self._claimed_webrtc_session_id
        return None

    @property
    def auth_transport(self) -> AuthTransport:
        """Return how this client reaches the server."""
        if self._is_ingress_proxy:
            return AuthTransport.INGRESS
        if self.webrtc_session_id:
            return AuthTransport.REMOTE
        return AuthTransport.DIRECT

    @property
    def auth_origin(self) -> str | None:
        """Return the origin (scheme and host) the client says it used to reach the server."""
        return get_request_origin(self.request)

    def matches_token(self, token: str) -> bool:
        """
        Return True if this client authenticated with the given access token.

        :param token: The access token to compare against.
        """
        return self._current_token == token

    def matches_ingress_client(self, ha_user_id: str, client_key: str) -> bool:
        """
        Return True if this client came in through Home Assistant Ingress from the given browser.

        :param ha_user_id: Id of the Home Assistant user the browser is signed in as.
        :param client_key: The key the browser identifies itself with.
        """
        return self._ingress_user_id == ha_user_id and self._ingress_client_key == client_key

    def bind_sendspin_player(self, player_id: str) -> None:
        """
        Bind a sendspin web player to this connection.

        :param player_id: Id of the sendspin player this connection owns.
        """
        if player_id == self._sendspin_player_id:
            return
        self._sendspin_player_id = player_id
        self._own_player_id = None
        user = self._authenticated_user
        self._logger.debug(
            "Set sendspin player %s for websocket client of user %s",
            player_id,
            user.username if user else "unknown",
        )

    async def disconnect(self) -> None:
        """Disconnect client and wait for its writer to finish."""
        self.cancel()
        if self._writer_task is not None:
            await self._writer_task

    def cancel(self) -> None:
        """Cancel the connection, without waiting for its writer to finish."""
        if self._handle_task is not None:
            self._handle_task.cancel()
        if self._writer_task is not None:
            self._writer_task.cancel()

    async def handle_client(self) -> web.WebSocketResponse:
        """Handle a websocket response."""
        # ruff: noqa: PLR0915
        request = self.request
        wsock = self.wsock
        try:
            async with asyncio.timeout(10):
                await wsock.prepare(request)
        except TimeoutError:
            self._logger.warning("Timeout preparing request from %s", request.remote)
            return wsock

        self._logger.log(VERBOSE_LOG_LEVEL, "Connection from %s", request.remote)
        self._handle_task = asyncio.current_task()
        self._writer_task = self.mass.create_task(self._writer())

        # send server(version) info when client connects
        server_info = self.mass.get_server_info()
        await self._send_message(server_info)

        # Block until onboarding is complete
        if not self.webserver.auth.has_users and not self._is_ingress:
            await self._send_message(
                ErrorResultMessage(
                    "connection", 503, "Setup required", translation_key="setup_required"
                )
            )
            await wsock.close()
            return wsock

        disconnect_warn = None

        try:
            # For Ingress connections, auto-create/link user and subscribe to events immediately
            # For regular connections (and Ingress without a signed-in user), events will be
            # subscribed after successful authentication
            if self._is_ingress_proxy:
                await self._handle_ingress_auth()

            while not wsock.closed:
                msg = await wsock.receive()

                if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break

                if msg.type != WSMsgType.TEXT:
                    continue

                if self._logger.isEnabledFor(VERBOSE_LOG_LEVEL):
                    self._logger.log(
                        VERBOSE_LOG_LEVEL, "Received: %s", redact_json_secrets(msg.data)
                    )

                try:
                    command_msg = CommandMessage.from_json(msg.data)
                except ValueError:
                    disconnect_warn = "Received invalid JSON"
                    break

                await self._handle_command(command_msg)

        except asyncio.CancelledError:
            self._logger.debug("Connection closed by client")

        except Exception:
            self._logger.exception("Unexpected error inside websocket API")

        finally:
            # Handle connection shutting down.
            if self._events_unsub_callback:
                self._events_unsub_callback()
                self._logger.log(VERBOSE_LOG_LEVEL, "Unsubscribed from events")

            # Unregister from webserver tracking
            self.webserver.unregister_websocket_client(self)

            # Drop any dashboard registrations owned by this connection
            self.mass.dashboard.handle_client_disconnected(self.client_id)

            try:
                self._to_write.put_nowait(None)
                # Make sure all error messages are written before closing
                await self._writer_task
                await wsock.close()
            except asyncio.QueueFull:  # can be raised by put_nowait
                self._writer_task.cancel()

            finally:
                if disconnect_warn is None:
                    self._logger.log(VERBOSE_LOG_LEVEL, "Disconnected")
                else:
                    self._logger.warning("Disconnected: %s", disconnect_warn)

        return wsock

    async def _handle_command(self, msg: CommandMessage) -> None:
        """Handle an incoming command from the client."""
        self._logger.log(VERBOSE_LOG_LEVEL, "Handling command %s", msg.command)

        # Handle special "auth" command
        if msg.command == "auth":
            await self._handle_auth_command(msg)
            return

        # Handle special "translations/set_locale" command (updates connection state)
        if msg.command == "translations/set_locale":
            await self._handle_set_locale_command(msg)
            return

        # work out handler for the given path/command
        handler = self.mass.command_handlers.get(msg.command)

        if handler is None:
            await self._send_message(
                ErrorResultMessage(
                    msg.message_id,
                    InvalidCommand.error_code,
                    f"Invalid command: {msg.command}",
                    translation_key="invalid_command",
                )
            )
            self._logger.warning("Invalid command: %s", msg.command)
            return

        # Put this connection's identity in context for the API methods. ContextVars live
        # for as long as the connection does, so every command sets all of them: an
        # unauthenticated handler must see this connection's own (possibly absent) user
        # rather than whatever the command before it left behind.
        set_current_client_id(self.client_id)
        set_current_user(self._authenticated_user)
        set_current_token(self._current_token)
        set_sendspin_player_id(self._sendspin_player_id)
        set_auth_request_context_resolver(lambda: (self.auth_transport, self.auth_origin))
        set_request_priority(RequestPriority.NORMAL)

        # Check authentication if required
        if handler.authenticated or handler.required_scope:
            # For Ingress, user should already be set from _handle_ingress_auth
            # For regular connections, user must be set via auth command
            if self._authenticated_user is None:
                await self._send_message(
                    ErrorResultMessage(
                        msg.message_id,
                        AuthenticationRequired.error_code,
                        "Authentication required. Please send auth command first.",
                        translation_key="authentication_required",
                    )
                )
                return

            # Check scope if required
            if handler.required_scope and not has_scope(
                self._authenticated_user, handler.required_scope
            ):
                await self._send_message(
                    ErrorResultMessage(
                        msg.message_id,
                        InsufficientPermissions.error_code,
                        f"This command requires the {handler.required_scope_label} scope",
                        translation_key="insufficient_permissions",
                    )
                )
                return

        # schedule task to handle the command
        self.mass.create_task(self._run_handler(handler, msg))

    async def _run_handler(self, handler: APICommandHandler, msg: CommandMessage) -> None:
        """Run command handler and send response."""
        try:
            # handle the optional impersonation argument for impersonation-enabled commands
            if handler.allow_impersonation and msg.args:
                if impersonation_user := await resolve_command_impersonation(
                    self.mass, msg.args, handler.required_scope
                ):
                    set_impersonated_user(impersonation_user)
            args = parse_arguments(handler.signature, handler.type_hints, msg.args)
            result: Any = run_api_command(self.mass, handler, args)
            if hasattr(result, "__anext__"):
                # handle async generator (for really large listings)
                items: list[Any] = []
                async for item in result:
                    items.append(item)
                    if len(items) >= 500:
                        await self._send_message(
                            SuccessResultMessage(msg.message_id, items, partial=True)
                        )
                        items = []
                result = items
            elif inspect.iscoroutine(result):
                result = await result
            await self._send_message(SuccessResultMessage(msg.message_id, result))
        except MusicAssistantError as err:
            # Expected operational errors (player unavailable, queue empty, etc.)
            # Log at warning level since these are normal error responses, not crashes.
            self._logger.warning("%s: %s", msg.command, err)
            # the error's message is the English fallback; the translation_key (per-type default
            # or a provider override) localizes `details` to the connection locale at
            # serialization.
            await self._send_message(api_error_message(msg.message_id, err))
        except Exception as err:
            if self._logger.isEnabledFor(logging.DEBUG):
                self._logger.exception(
                    "Error handling message: %s", replace(msg, args=redact_secrets(msg.args))
                )
            else:
                self._logger.error("Error handling message: %s: %s", msg.command, str(err))
            err_msg = client_error_text(self.mass, err)
            await self._send_message(
                ErrorResultMessage(msg.message_id, getattr(err, "error_code", 999), err_msg)
            )

    async def _writer(self) -> None:
        """Write outgoing messages."""
        # Exceptions if Socket disconnected or cancelled by connection handler
        with suppress(RuntimeError, ConnectionResetError, *CANCELLATION_ERRORS):
            while not self.wsock.closed:
                if (process := await self._to_write.get()) is None:
                    break

                if callable(process):
                    message: str = process()
                else:
                    message = process
                if self._logger.isEnabledFor(VERBOSE_LOG_LEVEL):
                    self._logger.log(VERBOSE_LOG_LEVEL, "Writing: %s", redact_json_secrets(message))
                await self.wsock.send_str(message)

    async def _send_message(self, message: MessageType) -> None:
        """
        Send a message to the client (for large response messages).

        Runs JSON serialization in executor to avoid blocking for large messages.
        Closes connection if the client is not reading the messages.

        Async friendly.
        """
        # Run JSON serialization in executor to avoid blocking for large messages.
        # The resolvers of api_output_context are bound in the executor thread, inside a copy
        # of this context, so that nested models can inject `proxy_id`, localize
        # human-readable fields and name each queue by its player via their
        # `__post_serialize__` hooks.
        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()
        _message = await loop.run_in_executor(
            None, ctx.run, self._to_client_json, message, self._locale
        )

        try:
            self._to_write.put_nowait(_message)
        except asyncio.QueueFull:
            self._logger.error("Client exceeded max pending messages: %s", MAX_PENDING_MSG)

            self.cancel()

    def _send_message_sync(self, message: MessageType) -> None:
        """
        Send a message from a sync context (for small messages like events).

        Serializes inline without executor overhead since events are typically small.
        """
        _message = self._to_client_json(message, self._locale)

        try:
            self._to_write.put_nowait(_message)
        except asyncio.QueueFull:
            self._logger.error("Client exceeded max pending messages: %s", MAX_PENDING_MSG)

            self.cancel()

    async def _handle_auth_command(self, msg: CommandMessage) -> None:
        """
        Handle WebSocket authentication command.

        :param msg: The auth command message with access token.
        """
        # Extract token from args (support both 'token' and 'access_token' for backward compat)
        token = msg.args.get("token") if msg.args else None
        if not token:
            token = msg.args.get("access_token") if msg.args else None
        if not token:
            await self._send_message(
                ErrorResultMessage(
                    msg.message_id,
                    AuthenticationRequired.error_code,
                    "token required in args",
                )
            )
            return

        # Authenticate with token
        user = await self.webserver.auth.authenticate_with_token(token)
        if not user:
            await self._send_message(
                ErrorResultMessage(
                    msg.message_id,
                    InvalidToken.error_code,
                    "Invalid or expired token",
                    translation_key="invalid_token",
                )
            )
            return

        # Security: Deny homeassistant system user on regular (non-Ingress) webserver
        if not self._is_ingress and user.username == HOMEASSISTANT_SYSTEM_USER:
            await self._send_message(
                ErrorResultMessage(
                    msg.message_id,
                    InvalidToken.error_code,
                    "Home Assistant system user not allowed on regular webserver",
                )
            )
            return

        # Get token_id for tracking revocation events
        token_id = await self.webserver.auth.get_token_id_from_token(token)

        # Store authenticated user, token, and token_id
        self._authenticated_user = user
        self._current_token = token
        self._token_id = token_id
        self._logger.info("WebSocket client authenticated as %s", user.username)

        # Optionally store the UI locale declared with the auth command and warm it up
        if msg.args and (locale := msg.args.get("locale")):
            self._locale = locale
            await self.mass.translations.ensure_locale_loaded(locale)

        # Send success response
        await self._send_message(
            SuccessResultMessage(
                msg.message_id,
                {
                    "authenticated": True,
                    "user": with_derived_provider_filter(self.mass, user).to_dict(),
                },
            )
        )

        # Subscribe to events after successful authentication
        self._subscribe_to_events()

        # Register with webserver for tracking
        self.webserver.register_websocket_client(self)
        # the player of this browser or app may have connected before this sign-in
        self.webserver.bind_own_sendspin_player(self)

    async def _handle_set_locale_command(self, msg: CommandMessage) -> None:
        """
        Handle the WebSocket set_locale command (updates the connection's UI locale).

        :param msg: The set_locale command message; expects a "locale" arg.
        """
        locale = msg.args.get("locale") if msg.args else None
        if not locale:
            await self._send_message(
                ErrorResultMessage(
                    msg.message_id,
                    InvalidCommand.error_code,
                    "locale required in args",
                )
            )
            return
        self._locale = locale
        await self.mass.translations.ensure_locale_loaded(locale)
        await self._send_message(SuccessResultMessage(msg.message_id, {"locale": locale}))

    async def _handle_ingress_auth(self) -> None:
        """Handle authentication for Ingress connections (auto-create/link user, subscribe)."""
        if user := await resolve_ingress_user(self.mass, self.request.headers):
            self._authenticated_user = user
            self._logger.debug("Ingress user authenticated: %s", user.username)
            self._subscribe_to_events()
            # the player of this browser may have connected before this connection
            self.webserver.bind_own_sendspin_player(self)
        else:
            # No (enabled) HA user - allow homeassistant system user to connect with token
            # This allows the Home Assistant integration to connect via the internal network
            # The token authentication happens in _handle_auth_command
            self._logger.debug("Ingress connection without a signed-in user, expecting token auth")

    def _is_own_private_player(self, object_id: str | None) -> bool:
        """
        Return whether the object is the private client player bound to this connection.

        Binding can happen before the sendspin player attaches, so its player is looked up
        whenever an event arrives, and the last one found is kept so the owner still
        receives its player's removal event. A bound player that is not private, such as a
        shared speaker, never counts, so it stays filtered.

        :param object_id: The id of the player an event is about (a queue event is about the
            player of the queue), or the event's object id; None for an event without one.
        """
        if object_id is None or self._sendspin_player_id is None:
            return False
        protocol = self.mass.players.get_protocol(self._sendspin_player_id)
        if protocol is not None and protocol.private and protocol.player is not None:
            self._own_player_id = protocol.player.player_id
        return object_id == self._own_player_id

    def _subscribe_to_events(self) -> None:
        """Subscribe to Mass events and forward them to the client."""
        if self._events_unsub_callback is not None:
            # Already subscribed
            return

        def handle_event(event: MassEvent) -> None:
            # a client knows a queue by the id of its player, and access goes by that player
            if event.object_id and event.event in QUEUE_EVENTS:
                player_id = self.mass.player_queues.player_id_for(event.object_id)
                if player_id != event.object_id:
                    event = replace(event, object_id=player_id)
            object_id = event.object_id
            # the blind block of a room correction session is filtered by its player too
            blind_block = (
                event.event == EventType.PROVIDER_EVENT
                and event.object_id == ROOM_CORRECTION_BLIND_EVENT_ID
            )
            if event.event == EventType.ROOM_CORRECTION_SESSION_UPDATED:
                # a room correction session is an object of its own, filtered by its player
                object_id = event.data.player_id
            elif blind_block:
                object_id = event.data["player_id"]
            # Latch the bound player's private status on every event, before applying the
            # filter: the user may be unrestricted now and restricted later, and the flag
            # must already be set so the owner still receives the player's removal event.
            own_private_player = self._is_own_private_player(object_id)
            # filter events for objects the user has no access to
            player_filter = player_access_filter(self._authenticated_user)
            if (
                player_filter is not None
                and (
                    blind_block
                    or event.event
                    in (
                        EventType.PLAYER_ADDED,
                        EventType.PLAYER_REMOVED,
                        EventType.PLAYER_UPDATED,
                        EventType.PLAYER_DSP_CONFIG_UPDATED,
                        EventType.PLAYER_DSP_APPLIED,
                        EventType.PLAYER_SLEEP_TIMER_UPDATED,
                        EventType.QUEUE_ADDED,
                        EventType.QUEUE_ITEMS_UPDATED,
                        EventType.QUEUE_TIME_UPDATED,
                        EventType.QUEUE_UPDATED,
                        EventType.ROOM_CORRECTION_SETTING_UPDATED,
                        EventType.ROOM_CORRECTION_PROFILES_UPDATED,
                        EventType.ROOM_CORRECTION_SESSION_UPDATED,
                    )
                )
                and object_id
                and object_id not in player_filter
                # the private client player bound to this connection is always allowed
                and not own_private_player
            ):
                return

            if event.event == EventType.SETUP_FLOW_UPDATED:
                # setup flow steps carry prefilled values, OAuth urls and the
                # flow_id guarding the unauthenticated callback route - only
                # users who could interact with the flow may receive them
                user = self._authenticated_user
                if user is None:
                    return
                access = (
                    self.mass.config.get_setup_flow_access(event.object_id)
                    if event.object_id
                    else None
                )
                if access is None:
                    # flow already popped (terminal step race): the flow kind is no
                    # longer known, so require both config scopes to be safe
                    if not has_scope(user, Scope.CONFIG_PROVIDERS_WRITE) or not has_scope(
                        user, Scope.CONFIG_PLAYERS_WRITE
                    ):
                        return
                elif not access.allows(user):
                    return

            if isinstance(event.data, Playlist) and not self._forward_playlist_event(
                event, event.data
            ):
                return

            if isinstance(event.data, FavoriteUpdate) and (
                self._authenticated_user is None
                or event.data.user_id != self._authenticated_user.user_id
            ):
                # a like or dislike is the business of its own user only
                return

            if event.event == EventType.BOOKMARKS_UPDATED and (
                self._authenticated_user is None or event.data != self._authenticated_user.user_id
            ):
                # as are bookmarks; the data is the id of the user they belong to
                return

            if event.event == EventType.USER_UPDATED and (
                self._authenticated_user is None
                or event.object_id != self._authenticated_user.user_id
            ):
                # as is a change to the user itself; the object id is the id of that user
                return

            if isinstance(event.data, MediaItem) and event.data.favorite is not None:
                # a library item carries the favorite state of the user that touched it; every
                # client keeps its own and learns of changes through the favorite event
                event = MassEvent(
                    event=event.event,
                    object_id=event.object_id,
                    data=replace(event.data, favorite=None),
                )

            if event.event == EventType.TASKS_UPDATED:
                if self._authenticated_user is None:
                    return
                task_data = self.mass.tasks.list_tasks_for_user(self._authenticated_user)
                self._send_message_sync(
                    MassEvent(
                        event=event.event,
                        object_id=event.object_id,
                        data=task_data,
                    )
                )
                return

            if event.event == EventType.PROVIDERS_UPDATED:
                # the payload is signalled unfiltered, so narrow it down to the
                # music sources this client's user may see
                if self._authenticated_user is None:
                    return
                provider_data = self.mass.get_providers_for_user(self._authenticated_user)
                self._send_message_sync(
                    MassEvent(
                        event=event.event,
                        object_id=event.object_id,
                        data=provider_data,
                    )
                )
                return

            self._send_message_sync(event)

        self._events_unsub_callback = self.mass.subscribe(handle_event)
        self._logger.debug("Subscribed to events")

    def _forward_playlist_event(self, event: MassEvent, playlist: Playlist) -> bool:
        """
        Return whether an event about a playlist may reach this client as it was signalled.

        A personal playlist is only announced to the users who may see it. A client whose
        user may no longer see it is instead told once that the playlist is gone, so it
        drops the row it may still hold.

        :param event: The event about the playlist.
        :param playlist: The playlist the event carries.
        """
        uri = event.object_id
        if playlist.access is None or access_allows(playlist.access, self._authenticated_user):
            if uri:
                self._hidden_playlists.discard(uri)
            return True
        if not uri or uri in self._hidden_playlists:
            return False
        self._hidden_playlists.add(uri)
        # only an update can take a playlist away from a client that still holds it; one
        # created or removed out of sight was never held, nor is anything held before login
        if event.event == EventType.MEDIA_ITEM_UPDATED and self._authenticated_user:
            self._send_message_sync(MassEvent(event=EventType.MEDIA_ITEM_DELETED, object_id=uri))
        return False

    def _to_client_json(self, message: MessageType, locale: str | None) -> str:
        """
        Serialize a message the way this client receives it.

        :param message: The message to serialize.
        :param locale: The UI locale of the client at the time the message was handed over.
        """
        with api_output_context(self.mass, locale):
            return message.to_json()
