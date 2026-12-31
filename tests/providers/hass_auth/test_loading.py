"""Tests for loading the Home Assistant sign-in along with the hass provider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.provider import ProviderManifest

from music_assistant import providers
from music_assistant.constants import CONF_PROVIDERS
from music_assistant.controllers.config.migrations import migrate
from music_assistant.controllers.webserver import WebserverController
from music_assistant.helpers.util import load_provider_module
from music_assistant.models.auth_provider import AuthProvider
from music_assistant.models.plugin import PluginProvider
from music_assistant.testing import full_mass_context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderModuleType

PROVIDERS_DIR = Path(providers.__file__).parent
SIGN_IN = "homeassistant"


class StubHass(PluginProvider):
    """Stand-in for the hass provider, configured with a URL but not connected."""

    url = "http://ha.local:8123"


class StubHassPlayers(PluginProvider):
    """Stand-in for hass_players that records whether it loads after the sign-in."""

    sign_in_listed_at_init: bool | None = None

    async def handle_async_init(self) -> None:
        """Record whether the Home Assistant sign-in is listed already."""
        self.sign_in_listed_at_init = SIGN_IN in await _listed_sign_ins(self.mass)


@pytest.fixture
async def mass_with_manifests(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicAssistant]:
    """
    Provide a minimal server that knows hass, hass_players and hass_auth by their manifests.

    Only hass_auth runs its own code, the other two are stand-ins.

    :param mass_minimal: The minimal server to extend.
    """
    mass = mass_minimal
    mass.webserver = WebserverController(mass)
    mass.webserver.config = await mass.config.get_core_config("webserver")
    mass.music = MagicMock(unschedule_provider_sync=AsyncMock())
    mass.players = MagicMock(release_provider_sources=AsyncMock(), on_provider_unload=AsyncMock())
    mass.discovery = MagicMock(run_provider_discovery=AsyncMock())
    await mass.webserver.auth.setup()
    mass._provider_manifests.clear()
    for domain in ("hass", "hass_players", "hass_auth"):
        manifest = json.loads((PROVIDERS_DIR / domain / "manifest.json").read_text())
        mass._provider_manifests[domain] = ProviderManifest.from_dict(manifest)

    async def load_module(manifest: ProviderManifest) -> ProviderModuleType | MagicMock:
        stubs = {"hass": StubHass, "hass_players": StubHassPlayers}
        if stub := stubs.get(manifest.domain):
            return MagicMock(setup=AsyncMock(side_effect=stub))
        return await load_provider_module(manifest)

    with patch("music_assistant.mass.load_provider_module", load_module):
        try:
            yield mass
        finally:
            for instance_id in list(mass._providers):
                await mass.unload_provider(instance_id)
            await mass.webserver.auth.close()


async def test_without_hass_the_sign_in_waits_without_an_error(
    mass_with_manifests: MusicAssistant,
) -> None:
    """On an install without hass the provider is configured but not loaded, and no error shows."""
    mass = mass_with_manifests

    await mass._load_builtin_providers()

    config = await mass.config.get_provider_config("hass_auth")
    assert config.enabled
    assert config.last_error is None
    assert mass.get_provider("hass_auth") is None
    assert await _listed_sign_ins(mass) == ["builtin"]


async def test_the_sign_in_follows_the_hass_provider(mass_with_manifests: MusicAssistant) -> None:
    """The sign-in is listed while hass is loaded, also after hass reloads."""
    mass = mass_with_manifests
    await mass.config.create_builtin_provider_config("hass")
    await mass._load_builtin_providers()

    # the second load is a reload
    for _ in range(2):
        await mass.load_provider("hass")
        assert await _listed_sign_ins(mass) == ["builtin", SIGN_IN]

    await mass.unload_provider("hass")
    assert await _listed_sign_ins(mass) == ["builtin"]


async def test_a_disabled_sign_in_stays_out(mass_with_manifests: MusicAssistant) -> None:
    """A sign-in an administrator disabled does not return at a restart or a reload of hass."""
    mass = mass_with_manifests
    await mass.config.create_builtin_provider_config("hass")
    await mass._load_builtin_providers()
    mass.config.set(f"{CONF_PROVIDERS}/hass_auth/enabled", False)

    await mass._load_builtin_providers()
    await mass.load_provider("hass")

    assert mass.get_provider("hass") is not None
    assert await _listed_sign_ins(mass) == ["builtin"]


async def test_the_sign_in_loads_before_the_other_dependents_of_hass(
    mass_with_manifests: MusicAssistant,
) -> None:
    """The sign-in does not wait for hass_players, also when that was configured earlier."""
    mass = mass_with_manifests
    await mass.config.create_builtin_provider_config("hass")
    await mass.config.create_builtin_provider_config("hass_players")
    await mass._load_builtin_providers()

    await mass.load_provider("hass")

    hass_players = mass.get_provider("hass_players")
    assert isinstance(hass_players, StubHassPlayers)
    assert hass_players.sign_in_listed_at_init is True


async def test_the_stored_self_registration_becomes_the_create_users_option(
    mass_with_manifests: MusicAssistant,
) -> None:
    """Settings with self-registration off and no sign-in config yet start with create users off."""
    mass = mass_with_manifests
    await mass.config.create_builtin_provider_config("hass_auth")
    default_config = mass.config.get(f"{CONF_PROVIDERS}/hass_auth")
    mass.config.remove(f"{CONF_PROVIDERS}/hass_auth")
    mass.config.set("core/webserver/values/auth_allow_self_registration", False)

    await migrate(mass.config._data)
    await mass.config.create_builtin_provider_config("hass")
    await mass._load_builtin_providers()
    await mass.load_provider("hass")

    sign_in = mass.get_provider("hass_auth")
    assert isinstance(sign_in, AuthProvider)
    assert sign_in.get_config_value("create_users") is False
    config = await mass.config.get_provider_config("hass_auth")
    assert config.to_raw() == {
        **default_config,
        "values": {"create_users": False},
        "default_name": default_config["name"],
    }


async def test_safe_mode_starts_without_the_sign_in(tmp_path: Path) -> None:
    """In safe mode hass is not loaded, so the server starts without the sign-in or an error."""
    data_path = tmp_path / "data"
    data_path.mkdir()
    hass_conf = {"type": "plugin", "domain": "hass", "instance_id": "hass", "enabled": True}
    (data_path / "settings.json").write_text(
        json.dumps(
            {
                CONF_PROVIDERS: {"hass": hass_conf},
                "core": {"webserver": {"values": {"auth_allow_self_registration": False}}},
            }
        )
    )

    async with full_mass_context(tmp_path, safe_mode=True) as mass:
        assert mass.get_provider("hass") is None
        # the options of a sign-in that is not loaded are kept as they are stored
        assert mass.config.get(f"{CONF_PROVIDERS}/hass_auth/values") == {"create_users": False}
        assert (await mass.config.get_provider_config("hass_auth")).last_error is None
        assert await _listed_sign_ins(mass) == ["builtin"]


async def _listed_sign_ins(mass: MusicAssistant) -> list[str]:
    """
    Return the ids of the sign-in methods clients are offered.

    :param mass: The server to ask.
    """
    return [p["provider_id"] for p in await mass.webserver.auth.get_login_providers()]
