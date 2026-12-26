"""Rules for what the result of a provider's action may hand to a client."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from music_assistant_models.enums import ProviderTier

from music_assistant.constants import MASS_LOGGER_NAME

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigActionResult

    from music_assistant.models.provider import Provider

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.action_result")


def checked_action_result(
    provider: Provider, result: ConfigActionResult, *, from_player_settings: bool = False
) -> ConfigActionResult:
    """
    Return the action result of a provider without what a client may not open.

    The url of a community provider is only opened over https. A built-in provider keeps an http
    url, as it may open an address on the server itself. A path of the provider's page is only
    opened when the provider declares a page, the calling user holds the scope of that page, and
    the path is relative and stays inside the page (a query is allowed). What may not be opened
    is left out of a copy of the result, with a warning in the log; the result is returned as it
    is in any other case.

    :param provider: The provider instance that answered the action.
    :param result: The result it answered, which is never changed.
    :param from_player_settings: Whether it answers an action of a player's settings, which
        never opens a page.
    """
    if (
        result.open_url
        and provider.manifest.tier == ProviderTier.COMMUNITY
        and urlsplit(result.open_url).scheme.lower() != "https"
    ):
        LOGGER.warning(
            "Provider %s answered a url that is not https, which is not opened: %s",
            provider.instance_id,
            result.open_url,
        )
        result = replace(result, open_url=None)
    if result.open_page and (
        problem := _page_path_problem(provider, result.open_page, from_player_settings)
    ):
        LOGGER.warning(
            "Provider %s answered a path of its page that is not opened, as %s: %s",
            provider.instance_id,
            problem,
            result.open_page,
        )
        result = replace(result, open_page=None)
    return result


def _page_path_problem(provider: Provider, path: str, from_player_settings: bool) -> str | None:
    """Return why a path of the provider's page may not be opened, or None when it may."""
    # imported here: the webserver helpers pull in the full auth stack,
    # which must not be imported with the config controller at startup
    from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
        get_current_user,
        has_scope,
    )

    if from_player_settings:
        return "a player's settings open no page"
    if (page := provider.manifest.page) is None:
        return "it declares no page"
    # no user context means an internal (server-side) caller, which is trusted
    if (user := get_current_user()) is not None and not has_scope(user, page.scope):
        return f"the user lacks the {page.scope} scope of the page"
    if not _is_relative_page_path(path):
        return "it is not a relative path inside the page"
    return None


def _is_relative_page_path(path: str) -> bool:
    """Return True when a path is relative to a page and stays inside it; a query is allowed."""
    parts = urlsplit(path)
    # a proxy that decodes the path before it resolves dot segments (Home Assistant's Ingress)
    # turns an encoded slash or backslash in it into a way out of the page; the query plays no
    # part in that
    if "%2f" in parts.path.lower() or "%5c" in parts.path.lower():
        return False
    page_path = unquote(parts.path)
    return (
        not parts.scheme
        and not parts.netloc
        and not page_path.startswith(("/", "\\"))
        and ".." not in page_path.replace("\\", "/").split("/")
    )
