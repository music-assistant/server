"""Core controller that casts Music Assistant dashboards to display devices."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from weakref import WeakValueDictionary

from music_assistant_models.auth import Scope
from music_assistant_models.dashboard import DashboardDevice, DashboardSession
from music_assistant_models.enums import DashboardType, EventType
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidCommand,
    MusicAssistantError,
)

from music_assistant.constants import APP_MA_HOST
from music_assistant.controllers.webserver.auth import TOKEN_GUEST_EXPIRATION
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_client_id,
    get_current_user,
    has_scope,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.build_info import release_channel
from music_assistant.helpers.guest_access import get_or_create_guest_user
from music_assistant.models.core_controller import CORE_DOCS_URL, CoreController

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

DASHBOARD_VIEWER_USERNAME = "dashboard_viewer"
DASHBOARD_VIEWER_DISPLAY_NAME = "Dashboard Viewer"
DASHBOARD_CODE_EXPIRY_HOURS = 1
# A viewer can exchange the code for a full guest token just before the code expires.
URL_DASHBOARD_EXPIRY_SECONDS = timedelta(
    hours=DASHBOARD_CODE_EXPIRY_HOURS, days=TOKEN_GUEST_EXPIRATION
).total_seconds()
URL_DASHBOARD_ID_PREFIX = "url_"
# every real dashboard type, i.e. what a registration supports when not given explicitly
ALL_DASHBOARD_TYPES = frozenset(t for t in DashboardType if t != DashboardType.UNKNOWN)

# the frontend's router leaves these literal in a query value; escaped, it never matches
ROUTE_SAFE_CHARS = ":!'()*@,;$/"

# route query param carrying the per-session secret that authorizes viewer_preferences
VIEWER_KEY_PARAM = "viewer_key"
VIEWER_KEY_BYTES = 16

# the Now Playing dashboard's own setting, available without any plugin
NOW_PLAYING_WAVEFORM_KEY = "dashboard.now_playing.show_waveform"


@dataclass
class _Cast:
    """A dashboard cast: its public session plus what stays private to the controller."""

    session: DashboardSession
    # secret carried in the launched url, authorizes viewer_preferences
    viewer_key: str
    # the user who cast it, whose preferences the viewer follows
    owner_id: str | None


@dataclass
class _RegisteredDashboard:
    """A dashboard endpoint tracked by the controller, either API- or callback-registered."""

    device: DashboardDevice
    # callbacks set for in-server registrations (e.g. chromecast); API registrations use events
    on_show: Callable[[DashboardType, str | None], Awaitable[None]] | None = None
    on_hide: Callable[[], Awaitable[None]] | None = None
    client_id: str | None = None  # websocket connection that owns an API registration


class DashboardController(CoreController):
    """Casts Music Assistant dashboards (e.g. Party mode) to display devices."""

    domain: str = "dashboard"

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the DashboardController."""
        super().__init__(mass)
        self.manifest.name = "Dashboard"
        self.manifest.description = "Casts Music Assistant dashboards to display devices."
        self.manifest.documentation = CORE_DOCS_URL
        self._dashboards: dict[str, _RegisteredDashboard] = {}
        self._operation_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # casts on screen, listed as sessions
        self._casts: dict[str, _Cast] = {}
        # launches in flight; each one suspends the key of the cast it replaces
        self._pending_casts: dict[str, _Cast] = {}
        # URL dashboards follow the owner's preferences but never appear in the session list.
        self._url_dashboards: dict[str, _Cast] = {}
        self._settings_providers: list[tuple[DashboardType, frozenset[str]]] = []
        self.register_settings_provider(
            DashboardType.NOW_PLAYING, frozenset({NOW_PLAYING_WAVEFORM_KEY})
        )
        mass.webserver.auth.subscribe_user_preferences_changed(self.notify_user_preferences_changed)

    @api_command("dashboard/register")
    async def register_dashboard(
        self,
        dashboard_id: str,
        name: str,
        supported_types: set[DashboardType] | None = None,
        provider_domain_hint: str | None = None,
    ) -> None:
        """
        Register the calling client as a dashboard endpoint.

        :param dashboard_id: Unique id chosen by the registering client.
        :param name: Display name for the dashboard endpoint.
        :param supported_types: Dashboard types this endpoint can show, defaults to all
            when omitted; an explicitly empty set is rejected.
        :param provider_domain_hint: Optional provider domain used to resolve the endpoint's icon.
        :raises InvalidCommand: If not called from a websocket client, if supported_types
            is an empty set, or if dashboard_id is already registered by another owner.
        """
        client_id = get_current_client_id()
        if client_id is None:
            msg = "Registering a dashboard is only available for websocket clients"
            raise InvalidCommand(msg)
        if supported_types is not None and not supported_types:
            msg = "supported_types cannot be an empty set"
            raise InvalidCommand(msg)

        existing = self._dashboards.get(dashboard_id)
        if existing is not None and existing.client_id != client_id:
            msg = f"Dashboard {dashboard_id} is already registered by another owner"
            raise InvalidCommand(msg)

        device = DashboardDevice(
            dashboard_id=dashboard_id,
            name=name,
            supported_types=set(supported_types)
            if supported_types is not None
            else set(ALL_DASHBOARD_TYPES),
            provider_domain_hint=provider_domain_hint,
        )
        self._dashboards[dashboard_id] = _RegisteredDashboard(device=device, client_id=client_id)
        # don't spam subscribers when a re-registration changed nothing
        if existing is None or existing.device != device:
            self._signal_dashboards_updated()

    @api_command("dashboard/unregister")
    async def unregister_dashboard(self, dashboard_id: str) -> None:
        """
        Unregister a dashboard endpoint, dropping any active session for it.

        :param dashboard_id: Id of a registered dashboard endpoint.
        :raises InvalidCommand: If not called from a websocket client, or if dashboard_id
            is registered by another owner.
        """
        client_id = get_current_client_id()
        if client_id is None:
            msg = "Unregistering a dashboard is only available for websocket clients"
            raise InvalidCommand(msg)

        existing = self._dashboards.get(dashboard_id)
        if existing is None:
            return
        if existing.client_id != client_id:
            msg = f"Dashboard {dashboard_id} is registered by another owner"
            raise InvalidCommand(msg)

        del self._dashboards[dashboard_id]
        had_session = self._forget_session(dashboard_id) is not None
        self._signal_dashboards_updated()
        if had_session:
            self._signal_sessions_updated()

    @api_command("dashboard/dashboards")
    async def get_dashboards(self, dashboard: DashboardType | None = None) -> list[DashboardDevice]:
        """
        Return all registered dashboard endpoints.

        :param dashboard: When given, only return endpoints that support this dashboard type.
        """
        devices = [registration.device for registration in self._dashboards.values()]
        if dashboard is None:
            return devices
        return [device for device in devices if dashboard in device.supported_types]

    @api_command("dashboard/sessions")
    async def get_dashboard_sessions(self) -> list[DashboardSession]:
        """Return all active dashboard cast sessions."""
        return self._list_sessions()

    @api_command("dashboard/show", required_scope=Scope.USERS_INVITE)
    async def show_dashboard(
        self,
        dashboard_id: str,
        dashboard: DashboardType,
        player_id: str | None = None,
    ) -> None:
        """
        Show a Music Assistant dashboard on a registered dashboard endpoint.

        :param dashboard_id: Id of a registered dashboard endpoint, as returned
            by `dashboard/dashboards`.
        :param dashboard: Dashboard to show.
        :param player_id: Player to show, required when dashboard is NOW_PLAYING.
        :raises InvalidCommand: If dashboard_id is unknown, doesn't support this dashboard,
            or the dashboard/player_id combination isn't routable.
        """
        async with self._operation_locks.setdefault(dashboard_id, asyncio.Lock()):
            registration = self._dashboards.get(dashboard_id)
            if registration is None:
                msg = f"Unknown dashboard: {dashboard_id}"
                raise InvalidCommand(msg)
            if dashboard not in registration.device.supported_types:
                msg = f"Dashboard {dashboard_id} does not support {dashboard}"
                raise InvalidCommand(msg)
            self._dashboard_route(dashboard, player_id)
            await self._launch_cast(registration, dashboard, player_id)

    @api_command("dashboard/hide", required_scope=Scope.USERS_INVITE)
    async def hide_dashboard(self, dashboard_id: str) -> None:
        """
        Hide a Music Assistant dashboard from a registered dashboard endpoint.

        :param dashboard_id: Id of a registered dashboard endpoint, as returned
            by `dashboard/dashboards`.
        """
        async with self._operation_locks.setdefault(dashboard_id, asyncio.Lock()):
            registration = self._dashboards.get(dashboard_id)
            if registration is not None and registration.on_hide is not None:
                try:
                    await registration.on_hide()
                except MusicAssistantError:
                    # the endpoint may simply not have been showing a dashboard: not fatal
                    self.logger.debug(
                        "Dashboard %s could not hide its dashboard", dashboard_id, exc_info=True
                    )
            elif registration is not None:
                self.mass.signal_event(EventType.DASHBOARD_HIDE, object_id=dashboard_id)

            self._forget_session(dashboard_id)
            self._signal_sessions_updated()

    @api_command("dashboard/viewer_preferences", required_scope=Scope.PROVIDERS_READ)
    async def get_viewer_preferences(
        self,
        dashboard_id: str,
        viewer_key: str,
    ) -> dict[str, Any]:
        """
        Return the dashboard settings a dashboard viewer should render with.

        A dashboard session runs as the shared viewer user, which has no
        preferences and no way to set any; it follows the preferences of the
        user who cast it instead. PROVIDERS_READ (held by guests) so the
        viewer itself can read this, and the viewer_key from its launched url is what
        authorizes it. Only the saved values of the settings registered for the
        cast's dashboard type are returned; unset settings are left out.

        :param dashboard_id: The viewer's own dashboard id, carried in the launched
            url; identifies its session when several displays show the same dashboard.
        :param viewer_key: The session's secret, carried in the launched url.
        :raises InsufficientPermissions: If the dashboard has no viewer key or it does not match.
        """
        cast = self._current_cast(dashboard_id)
        if cast is None or not secrets.compare_digest(cast.viewer_key, viewer_key):
            msg = "Insufficient permissions to read viewer preferences"
            raise InsufficientPermissions(msg)
        if cast.owner_id is None:
            return {}
        owner = await self.mass.webserver.auth.get_user(cast.owner_id)
        if owner is None:
            return {}
        return _filter_preferences(owner.preferences, self._settings_keys(cast.session.dashboard))

    @api_command("dashboard/get_url")
    async def get_url_for_dashboard(
        self, dashboard: DashboardType, player_id: str | None = None, prefer_local: bool = False
    ) -> str:
        """
        Return a fully-qualified dashboard URL for a client to load itself.

        With no matching display, a user holding the users.invite scope gets a URL
        dashboard that follows their dashboard settings.

        :param dashboard: Dashboard to load.
        :param player_id: Player to show, required when dashboard is NOW_PLAYING.
        :param prefer_local: Return the plain local base url form (native LAN viewers
            that are not bound by the https/remote-access requirement).
        :raises InsufficientPermissions: If the caller has neither the required scope
            nor a matching active session of its own.
        """
        dashboard_id = self._resolve_caller_dashboard_id(dashboard, player_id)
        return await self.resolve_dashboard_url(
            dashboard, player_id, dashboard_id=dashboard_id, prefer_local=prefer_local
        )

    def register_dashboard_handler(
        self,
        device: DashboardDevice,
        on_show: Callable[[DashboardType, str | None], Awaitable[None]],
        on_hide: Callable[[], Awaitable[None]],
    ) -> Callable[[], None]:
        """
        Register an in-server dashboard endpoint (e.g. chromecast) with show/hide callbacks.

        :param device: Metadata for the dashboard endpoint being registered.
        :param on_show: Called with (dashboard, player_id) to show a dashboard.
        :param on_hide: Called to hide whatever dashboard is currently showing.
        :return: Callable that unregisters the endpoint and drops its active session.
        """
        dashboard_id = device.dashboard_id
        existing = self._dashboards.get(dashboard_id)
        self._dashboards[dashboard_id] = _RegisteredDashboard(
            device=device, on_show=on_show, on_hide=on_hide
        )
        # don't spam subscribers when a re-registration changed nothing
        if existing is None or existing.device != device:
            self._signal_dashboards_updated()

        def unregister() -> None:
            self._dashboards.pop(dashboard_id, None)
            had_session = self._forget_session(dashboard_id) is not None
            self._signal_dashboards_updated()
            if had_session:
                self._signal_sessions_updated()

        return unregister

    def register_settings_provider(
        self, dashboard: DashboardType, keys: frozenset[str]
    ) -> Callable[[], None]:
        """
        Hand viewers of a dashboard type the casting user's saved values for these preferences.

        Viewers re-fetch `dashboard/viewer_preferences` on the sessions-updated event,
        so registering or unregistering reaches a showing display live.

        :param dashboard: Dashboard type whose viewers read these preferences.
        :param keys: User preference keys to hand those viewers.
        :return: Callable that removes the registration again.
        """
        registration = (dashboard, keys)
        self._settings_providers.append(registration)
        self._signal_settings_changed(dashboard)

        def unregister() -> None:
            self._settings_providers.remove(registration)
            self._signal_settings_changed(dashboard)

        return unregister

    def handle_client_disconnected(self, client_id: str) -> None:
        """Drop all dashboard registrations (and sessions) owned by a disconnected client."""
        stale_ids = [
            dashboard_id
            for dashboard_id, registration in self._dashboards.items()
            if registration.client_id == client_id
        ]
        if not stale_ids:
            return

        sessions_changed = False
        for dashboard_id in stale_ids:
            del self._dashboards[dashboard_id]
            if self._forget_session(dashboard_id) is not None:
                sessions_changed = True

        self._signal_dashboards_updated()
        if sessions_changed:
            self._signal_sessions_updated()

    def notify_user_preferences_changed(
        self,
        user_id: str,
        previous: dict[str, Any] | None,
        current: dict[str, Any] | None,
    ) -> None:
        """
        Signal active dashboard sessions when their owner changed a setting their viewers read.

        Viewers re-fetch `dashboard/viewer_preferences` on the sessions-updated
        event, so a preference change reaches a cast display live.

        :param user_id: The user whose preferences were just updated.
        :param previous: The user's preferences before the update.
        :param current: The user's preferences after the update.
        """
        for cast in self._active_casts():
            if cast.owner_id != user_id:
                continue
            keys = self._settings_keys(cast.session.dashboard)
            if _filter_preferences(previous, keys) != _filter_preferences(current, keys):
                self._signal_sessions_updated()
                return

    def end_session(self, dashboard_id: str, reason: str) -> None:
        """
        End the active session for an endpoint that stopped showing its dashboard.

        A launch still in flight on the endpoint is left alone.

        :param dashboard_id: Id of a registered dashboard endpoint.
        :param reason: Human-readable cause, logged as a warning.
        """
        cast = self._casts.pop(dashboard_id, None)
        if cast is None:
            return
        self.logger.warning("Dashboard session on %s ended: %s", cast.session.name, reason)
        self._signal_sessions_updated()

    async def resolve_dashboard_url(
        self,
        dashboard: DashboardType,
        player_id: str | None,
        *,
        dashboard_id: str | None = None,
        prefer_local: bool = False,
    ) -> str:
        """
        Build the fully-qualified URL a dashboard endpoint should load to show a dashboard.

        By default an https base url or else an https external url (reverse-proxied server,
        same origin) is preferred over remote access (the app.music-assistant.io signaling
        portal), as cast receivers require https. The portal url also carries the server's
        local base url, for viewers that can connect to it directly. With ``prefer_local``
        the server's own base url is always returned, plain http included: native apps on
        the LAN are not bound by the cast receiver's https requirement. In-server consumers
        (e.g. the chromecast provider) call this to resolve the url themselves.

        :param dashboard: Dashboard to show.
        :param player_id: Player to show, required when dashboard is NOW_PLAYING.
        :param dashboard_id: The id of the cast the url is for, carried in the url
            so the viewer can identify its own session (e.g. for viewer_preferences).
        :param prefer_local: Return the plain local base url instead of the https/remote form.
        :raises ActionUnavailable: If no https base url, https external url or remote access is
            configured (never raised when ``prefer_local`` is set).
        """
        route = self._dashboard_route(dashboard, player_id, dashboard_id)
        base_url = self.mass.webserver.base_url
        if prefer_local:
            # native LAN apps talk straight to this server, no https/remote gate needed
            query = {"dashboard": await self._get_dashboard_code(), "path": route}
            return f"{base_url}?{urlencode(query)}"
        remote_access = self.mass.webserver.remote_access
        external_url = self.mass.webserver.external_url or ""
        https_url = next(
            (url for url in (base_url, external_url) if url.startswith("https://")), None
        )
        if not https_url and not (remote_access.is_enabled and remote_access.remote_id):
            msg = (
                "Remote access, an https base url or an https external url is required "
                "to cast dashboards"
            )
            raise ActionUnavailable(
                msg,
                translation_key="remote_access_required",
                translation_owner=self.translation_owner,
            )

        dashboard_code = await self._get_dashboard_code()
        if https_url:
            # same origin: the receiver talks straight to this server, no remote_id needed
            query = {"dashboard": dashboard_code, "path": route}
            return f"{https_url}?{urlencode(query)}"

        query = {
            "remote_id": remote_access.remote_id,
            "local_url": base_url,
            "dashboard": dashboard_code,
            "path": route,
        }
        channel = self._frontend_channel()
        return f"{APP_MA_HOST}/{channel}/?{urlencode(query)}"

    async def _launch_cast(
        self, registration: _RegisteredDashboard, dashboard: DashboardType, player_id: str | None
    ) -> None:
        """Launch a cast and publish its session only after the device accepts it."""
        dashboard_id = registration.device.dashboard_id
        session = DashboardSession(
            dashboard_id=dashboard_id,
            name=registration.device.name,
            dashboard=dashboard,
            player_id=player_id,
        )
        user = get_current_user()
        cast = _Cast(
            session=session,
            viewer_key=secrets.token_urlsafe(VIEWER_KEY_BYTES),
            owner_id=user.user_id if user else None,
        )
        if registration.on_show is not None:
            # The viewer can request preferences before the device finishes launching.
            self._pending_casts[dashboard_id] = cast
            try:
                await registration.on_show(dashboard, player_id)
            finally:
                pending = self._pending_casts.pop(dashboard_id, None)
            if pending is None:  # the device unregistered during launch
                return
        else:
            self.mass.signal_event(EventType.DASHBOARD_SHOW, object_id=dashboard_id, data=session)
        self._casts[dashboard_id] = cast
        self._signal_sessions_updated()

    def _resolve_caller_dashboard_id(
        self, dashboard: DashboardType, player_id: str | None
    ) -> str | None:
        """Resolve the caller's display or create a URL dashboard if permitted."""
        client_id = get_current_client_id()
        if client_id is not None:
            match_id = None
            for dashboard_id, registration in self._dashboards.items():
                if registration.client_id != client_id:
                    continue
                cast = self._casts.get(dashboard_id)
                if cast is None:
                    continue
                session = cast.session
                if session.dashboard != dashboard:
                    continue
                if dashboard == DashboardType.NOW_PLAYING and session.player_id != player_id:
                    continue
                if match_id is not None:
                    # The connection may show this dashboard, but we cannot tell which display.
                    return None
                match_id = dashboard_id
            if match_id is not None:
                return match_id

        user = get_current_user()
        if user is not None and has_scope(user, Scope.USERS_INVITE):
            return self._create_url_dashboard(dashboard, player_id, user.user_id)
        msg = "Insufficient permissions to resolve a dashboard url"
        raise InsufficientPermissions(msg)

    def _create_url_dashboard(
        self, dashboard: DashboardType, player_id: str | None, owner_id: str
    ) -> str:
        """Create a URL dashboard and return its id."""
        dashboard_id = URL_DASHBOARD_ID_PREFIX + secrets.token_urlsafe(VIEWER_KEY_BYTES)
        session = DashboardSession(
            dashboard_id=dashboard_id,
            name="URL dashboard",
            dashboard=dashboard,
            player_id=player_id,
        )
        self._url_dashboards[dashboard_id] = _Cast(
            session=session,
            viewer_key=secrets.token_urlsafe(VIEWER_KEY_BYTES),
            owner_id=owner_id,
        )
        self.mass.call_later(
            URL_DASHBOARD_EXPIRY_SECONDS, self._url_dashboards.pop, dashboard_id, None
        )
        return dashboard_id

    async def _get_dashboard_code(self) -> str:
        """Mint a fresh one-time code a cast receiver can exchange for a viewer token."""
        # exchanged viewer tokens are fixed-lifetime guest tokens; a re-cast mints a fresh code
        user = await get_or_create_guest_user(
            self.mass, DASHBOARD_VIEWER_USERNAME, DASHBOARD_VIEWER_DISPLAY_NAME
        )
        code, _expires_at = await self.mass.webserver.auth.generate_join_code(
            user,
            expires_in_hours=DASHBOARD_CODE_EXPIRY_HOURS,
            max_uses=1,
            device_name="Dashboard Receiver",
        )
        return code

    def _dashboard_route(
        self, dashboard: DashboardType, player_id: str | None, dashboard_id: str | None = None
    ) -> str:
        """
        Map a dashboard type to its frontend route.

        :param dashboard: Dashboard to show.
        :param player_id: Player to show, required when dashboard is NOW_PLAYING.
        :param dashboard_id: When given, carried as a route query param so the viewer
            can identify its own session, plus the secret viewer key of its current cast.
        :raises InvalidCommand: If dashboard is NOW_PLAYING without a player_id, or unsupported.
        """
        query: dict[str, str] = {}
        if dashboard == DashboardType.PARTY:
            route = "/party"
        elif dashboard == DashboardType.NOW_PLAYING:
            if not player_id:
                msg = "player_id is required to show the now_playing dashboard"
                raise InvalidCommand(msg)
            route = "/now-playing"
            query["player"] = player_id
        elif dashboard == DashboardType.MUSIC_QUIZ:
            # the viewer-only kiosk view: the host page needs USERS_INVITE, which a
            # dashboard viewer never has
            route = "/music-quiz/dashboard"
        else:
            msg = f"Unsupported dashboard type: {dashboard}"
            raise InvalidCommand(msg)
        if dashboard_id is not None:
            query["dashboard_id"] = dashboard_id
            if (cast := self._current_cast(dashboard_id)) is not None:
                query[VIEWER_KEY_PARAM] = cast.viewer_key
        if not query:
            return route
        return f"{route}?{urlencode(query, safe=ROUTE_SAFE_CHARS)}"

    def _frontend_channel(self) -> str:
        """Derive the app.music-assistant.io frontend channel from the server version."""
        return release_channel(self.mass.version)

    def _signal_dashboards_updated(self) -> None:
        """Signal the current list of registered dashboard endpoints to subscribers."""
        self.mass.signal_event(
            EventType.DASHBOARDS_UPDATED,
            data=[registration.device for registration in self._dashboards.values()],
        )

    def _signal_sessions_updated(self) -> None:
        """Signal the current list of dashboard cast sessions to subscribers."""
        self.mass.signal_event(EventType.DASHBOARD_SESSIONS_UPDATED, data=self._list_sessions())

    def _signal_settings_changed(self, dashboard: DashboardType) -> None:
        """Signal sessions updated when a cast of this dashboard type is active."""
        if any(cast.session.dashboard == dashboard for cast in self._active_casts()):
            self._signal_sessions_updated()

    def _list_sessions(self) -> list[DashboardSession]:
        """Return the public sessions of the casts on screen."""
        return [cast.session for cast in self._casts.values()]

    def _current_cast(self, dashboard_id: str) -> _Cast | None:
        """Return the cast with the valid viewer key for a registered or URL dashboard."""
        return (
            self._pending_casts.get(dashboard_id)
            or self._casts.get(dashboard_id)
            or self._url_dashboards.get(dashboard_id)
        )

    def _active_casts(self) -> list[_Cast]:
        """Return active and pending casts, including URL dashboards."""
        return [
            *self._casts.values(),
            *self._pending_casts.values(),
            *self._url_dashboards.values(),
        ]

    def _settings_keys(self, dashboard: DashboardType) -> frozenset[str]:
        """Return all preference keys registered for a dashboard type."""
        return frozenset().union(
            *(keys for registered, keys in self._settings_providers if registered == dashboard)
        )

    def _forget_session(self, dashboard_id: str) -> DashboardSession | None:
        """Drop a dashboard's cast and any launch in flight, returning the shown session if any."""
        self._pending_casts.pop(dashboard_id, None)
        cast = self._casts.pop(dashboard_id, None)
        return cast.session if cast else None


def _filter_preferences(preferences: dict[str, Any] | None, keys: frozenset[str]) -> dict[str, Any]:
    """Return the saved values of the given keys from a user's preferences."""
    return {key: value for key, value in (preferences or {}).items() if key in keys}
