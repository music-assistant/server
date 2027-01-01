"""Tests for the MilkDrop visualizer provider's viewer-facing API commands."""

from __future__ import annotations

import logging
from typing import Any, cast
from unittest.mock import Mock

from music_assistant_models.enums import DashboardType

from music_assistant.providers.milkdrop_visualizer.provider import (
    ALIAS_ROUTE,
    ALIAS_WEBRTC_CHANNEL,
    CAPABILITY_COMMAND,
    MAX_REPORT_FIELD_LEN,
    MilkdropVisualizerProvider,
)


def _provider() -> tuple[MilkdropVisualizerProvider, Mock]:
    """Return a provider and its logger without full setup."""
    provider = MilkdropVisualizerProvider.__new__(MilkdropVisualizerProvider)
    logger = Mock()
    mocked = cast("Any", provider)
    mocked.logger = logger
    mocked.mass = Mock()
    return provider, logger


async def test_viewer_settings_follow_provider_lifetime() -> None:
    """Each dashboard gets its own switch and shared appearance until the plugin unloads."""
    provider, _logger = _provider()
    mocked = cast("Any", provider)
    mocked._unregister_handles = []
    unregister = [Mock(), Mock()]
    register = mocked.mass.dashboard.register_settings_provider
    register.side_effect = unregister

    await provider.loaded_in_mass()

    registered = [call.args[0] for call in mocked.mass.register_api_command.call_args_list]
    assert registered == [CAPABILITY_COMMAND]
    keys = dict(call.args for call in register.call_args_list)
    now_playing = keys[DashboardType.NOW_PLAYING]
    party = keys[DashboardType.PARTY]
    assert now_playing - party == {"dashboard.now_playing.show_visualizer"}
    assert party - now_playing == {"dashboard.party.show_visualizer"}
    assert "visualizer_preset" in now_playing & party
    assert "visualizer_enabled" not in now_playing | party

    await provider.unload(is_removed=True)
    for callback in unregister:
        callback.assert_called_once_with()
    mocked.mass.register_api_command.return_value.assert_called_once_with()


async def test_the_alias_route_leads_to_the_visualizer_of_the_server() -> None:
    """Apps that know MilkDrop's own address get the server's route, which outlives the plugin."""
    provider, _logger = _provider()
    mocked = cast("Any", provider)
    mocked._unregister_handles = []
    relay = mocked.mass.streams.visualizer_relay

    await provider.loaded_in_mass()

    mocked.mass.webserver.register_dynamic_route.assert_called_once_with(
        ALIAS_ROUTE, relay.handle_ws, "GET", webrtc_channel=ALIAS_WEBRTC_CHANNEL
    )
    assert (ALIAS_ROUTE, ALIAS_WEBRTC_CHANNEL) == ("/milkdrop_visualizer", "milkdrop_visualizer")

    await provider.unload()

    mocked.mass.webserver.register_dynamic_route.return_value.assert_called_once_with()
    relay.close.assert_not_called()


async def test_failed_capability_report_is_logged_as_a_warning_with_trimmed_fields() -> None:
    """A report with an error is one warning line, and a viewer cannot forge or flood log lines."""
    provider, logger = _provider()

    await provider.report_capability(
        webgl2=False,
        renderer="none",
        user_agent="x" * 900,
        gpu="gpu\nforged",
        error="boom\nViewer error: forged",
        dashboard_id="chromecast_abc",
    )

    logger.log.assert_called_once()
    assert logger.log.call_args.args[0] == logging.WARNING
    assert logger.log.call_args.args[2:] == (
        "chromecast_abc",
        False,
        "none",
        "gpu forged",
        "x" * MAX_REPORT_FIELD_LEN,
        "boom Viewer error: forged",
    )


async def test_capability_report_without_an_error_is_logged_at_debug() -> None:
    """A healthy report stays a debug line."""
    provider, logger = _provider()

    await provider.report_capability(webgl2=True, renderer="milkdrop", dashboard_id="dash1")

    logger.log.assert_called_once()
    assert logger.log.call_args.args[0] == logging.DEBUG


async def test_capability_report_without_webgl2_is_logged_as_a_warning() -> None:
    """A display that cannot render is the point of the report, so it is not buried at debug."""
    provider, logger = _provider()

    await provider.report_capability(webgl2=False, dashboard_id="dash1")

    assert logger.log.call_args.args[0] == logging.WARNING
