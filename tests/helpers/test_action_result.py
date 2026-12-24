"""Tests for what the result of a provider's action may hand to a client."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from music_assistant_models.auth import Scope, UserRole
from music_assistant_models.config_entries import ConfigActionResult
from music_assistant_models.enums import ProviderTier
from music_assistant_models.provider import ProviderPage

from music_assistant.helpers.action_result import checked_action_result
from tests.common import as_user

PAGE = ProviderPage(label="Picture frame", scope=Scope.LIBRARY_READ)


def _provider(tier: ProviderTier = ProviderTier.COMMUNITY, page: ProviderPage | None = None) -> Any:
    """Return a stand-in provider instance of the given tier, declaring the given page."""
    return SimpleNamespace(instance_id="frame--1", manifest=SimpleNamespace(tier=tier, page=page))


@pytest.mark.parametrize(
    ("tier", "url", "kept"),
    [
        (ProviderTier.COMMUNITY, "https://example.org/connect", True),
        (ProviderTier.COMMUNITY, "HTTPS://example.org/connect", True),
        (ProviderTier.COMMUNITY, "http://example.org/connect", False),
        (ProviderTier.COMMUNITY, "ftp://example.org/connect", False),
        (ProviderTier.COMMUNITY, "/mcp/connect", False),
        (ProviderTier.CORE, "http://192.168.1.5:8095/mcp/connect", True),
    ],
)
def test_open_url_https_only_for_community_providers(
    caplog: pytest.LogCaptureFixture, tier: ProviderTier, url: str, kept: bool
) -> None:
    """A community provider's url is only opened over https; a built-in one keeps http."""
    answered = ConfigActionResult(message="done", open_url=url)

    with caplog.at_level(logging.WARNING):
        result = checked_action_result(_provider(tier), answered)

    assert result.open_url == (url if kept else None)
    assert result.message == "done"
    assert ("not https" in caplog.text) is not kept


@pytest.mark.parametrize(
    "path",
    [
        "item",
        "item?uri=library%3A//track/1",
        "item?uri=library%3A%2F%2Ftrack%2F1",
        "?uri=spotify%3A//track/1",
        "chapters/edit?back=../list",
        "./item",
        "item.json",
    ],
)
def test_open_page_kept_for_a_relative_path(caplog: pytest.LogCaptureFixture, path: str) -> None:
    """A relative path inside the page, with or without a query, is opened."""
    answered = ConfigActionResult(message="done", open_page=path)

    with as_user([], role=UserRole.GUEST), caplog.at_level(logging.WARNING):
        result = checked_action_result(_provider(page=PAGE), answered)

    assert result is answered
    assert result.open_page == path
    assert not caplog.text


@pytest.mark.parametrize(
    "path",
    [
        "/api",
        " /api",
        "\\api",
        "//example.org/page",
        "https://example.org/page",
        "javascript:alert(1)",
        "../api",
        "item/../../api",
        "item\\..\\..\\api",
        "%2e%2e/api",
        "..%2Fapi",
        "..%2fapi",
        "item%5C..%5Capi",
        "item%2F..%2F..%2Fapi?uri=x",
    ],
)
def test_open_page_dropped_for_a_path_outside_the_page(
    caplog: pytest.LogCaptureFixture, path: str
) -> None:
    """A path that is absolute, has a scheme, or can leave the page is not opened."""
    answered = ConfigActionResult(message="done", open_page=path)

    with as_user([], role=UserRole.GUEST), caplog.at_level(logging.WARNING):
        result = checked_action_result(_provider(page=PAGE), answered)

    assert result.open_page is None
    assert result.message == "done"
    assert "not a relative path inside the page" in caplog.text


def test_open_page_dropped_without_a_page(caplog: pytest.LogCaptureFixture) -> None:
    """A provider that declares no page opens no path of one."""
    answered = ConfigActionResult(open_page="item")

    with as_user([], role=UserRole.ADMIN), caplog.at_level(logging.WARNING):
        result = checked_action_result(_provider(page=None), answered)

    assert result.open_page is None
    assert "declares no page" in caplog.text


@pytest.mark.parametrize(
    ("role", "kept"),
    [(UserRole.GUEST, False), (UserRole.USER, True), (UserRole.ADMIN, True)],
)
def test_open_page_needs_the_scope_of_the_page(
    caplog: pytest.LogCaptureFixture, role: UserRole, kept: bool
) -> None:
    """A path of the page is only opened for a user who holds the scope of the page."""
    page = ProviderPage(label="Picture frame", scope=Scope.LIBRARY_WRITE)
    answered = ConfigActionResult(open_page="item")

    with as_user([], role=role), caplog.at_level(logging.WARNING):
        result = checked_action_result(_provider(page=page), answered)

    assert result.open_page == ("item" if kept else None)
    assert ("lacks the library.write scope" in caplog.text) is not kept


def test_open_page_kept_for_the_server_itself() -> None:
    """Without a calling user the server itself ran the action, so the path is kept."""
    page = ProviderPage(label="Picture frame", scope=Scope.LIBRARY_WRITE)
    answered = ConfigActionResult(open_page="item")

    assert checked_action_result(_provider(page=page), answered) is answered


def test_open_page_dropped_from_player_settings(caplog: pytest.LogCaptureFixture) -> None:
    """An action of a player's settings opens no page, whatever the provider declares."""
    answered = ConfigActionResult(message="done", open_page="item")

    with as_user([], role=UserRole.ADMIN), caplog.at_level(logging.WARNING):
        result = checked_action_result(_provider(page=PAGE), answered, from_player_settings=True)

    assert result.open_page is None
    assert result.message == "done"
    assert "player's settings open no page" in caplog.text


def test_result_of_the_provider_never_changed() -> None:
    """What is dropped is dropped on a copy, so a result the provider hands to others keeps it."""
    answered = ConfigActionResult(open_url="http://example.org/connect", open_page="/api")

    result = checked_action_result(_provider(page=PAGE), answered)

    assert result is not answered
    assert (result.open_url, result.open_page) == (None, None)
    assert (answered.open_url, answered.open_page) == ("http://example.org/connect", "/api")
    kept = ConfigActionResult(open_url="https://example.org/connect", open_page="item")
    assert checked_action_result(_provider(page=PAGE), kept) is kept
