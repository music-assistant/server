"""Tests for the Home Assistant helpers of the webserver auth providers."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from hass_client.exceptions import NotConnected
from music_assistant_models.errors import AuthenticationFailed

from music_assistant.controllers.webserver.helpers.auth_providers import get_ha_user_role


async def test_the_role_check_names_a_home_assistant_plugin_that_is_not_connected() -> None:
    """A role check while the plugin lost its connection says so instead of an empty error."""
    hass_prov = MagicMock(available=True)
    hass_prov.hass.send_command = AsyncMock(side_effect=NotConnected())
    mass = MagicMock()
    mass.get_provider_ready_event.return_value.wait = AsyncMock()
    mass.get_provider.return_value = hass_prov

    with pytest.raises(
        AuthenticationFailed,
        match=r"^Failed to check HA admin status: the Home Assistant plugin is not connected$",
    ):
        await get_ha_user_role(mass, "ha-user-id")
