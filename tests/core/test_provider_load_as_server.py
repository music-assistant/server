"""Tests that a provider loads as the server, whoever (re)loads it."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.auth import User, UserRole

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.mass import MusicAssistant


async def test_a_provider_a_user_reloads_loads_as_the_server() -> None:
    """A provider, its dependents and what they start load as the server, not as the user."""
    mass = object.__new__(MusicAssistant)
    mass._tracked_timers = {}
    mass.safe_mode = False
    mass.config = MagicMock()
    users_by_instance: dict[str, User | None] = {}
    listeners: list[asyncio.Task[None]] = []

    async def _listen(instance_id: str) -> None:
        users_by_instance[f"{instance_id} listener"] = get_current_user()

    async def _load_provider(conf: Any, **_kwargs: Any) -> None:
        users_by_instance[conf.instance_id] = get_current_user()
        # a listener a provider starts while it loads runs on after the load
        listeners.append(asyncio.create_task(_listen(conf.instance_id)))

    mass._load_provider = _load_provider  # type: ignore[method-assign]
    provider_conf = MagicMock(instance_id="plex--1", domain="plex")
    dependent_conf = MagicMock(instance_id="plex_connect--1", domain="plex_connect", enabled=True)
    mass.config.get_provider_configs = AsyncMock(return_value=[dependent_conf])
    mass.config.get_provider_config = AsyncMock(return_value=dependent_conf)
    mass.get_provider_manifest = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(depends_on="plex", builtin=False)
    )
    user = User(user_id="user-a", username="a", role=UserRole.USER)

    with user_auth_context(user):
        await mass.load_provider_config(provider_conf)
        # the call that reloaded the provider goes on as its own user
        assert get_current_user() is user
    await asyncio.gather(*listeners)

    assert users_by_instance == {
        "plex--1": None,
        "plex--1 listener": None,
        "plex_connect--1": None,
        "plex_connect--1 listener": None,
    }
