"""
Tests for launching the Sendspin Cast App from the Chromecast Sendspin bridge.

Regression tests for https://github.com/music-assistant/support/issues/4653, where a
Raumfeld One M with old Cast firmware refused the launch with CAST_INIT_TIMEOUT and the
bridge carried on regardless: it retried sending its config to an app that was not
running, logged the app as launched, and left the play command waiting 30 seconds for a
ready report that could never come.

A refused launch must fail the waiting command straight away with the receiver's reason.

And for https://github.com/music-assistant/support/issues/7225, where an LG soundbar on
Cast firmware 1.21 never answered the launch, so every play over Sendspin waited 30 seconds
and failed. A device that refuses or never answers the launch is no longer offered Sendspin,
unless the launch was cancelled or the connection to the device dropped.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.errors import PlayerCommandFailed
from pychromecast.error import UnsupportedNamespace

from music_assistant.providers.chromecast import sendspin_bridge as bridge_module
from music_assistant.providers.chromecast.constants import (
    CONF_SENDSPIN_UNSUPPORTED,
    SENDSPIN_CAST_APP_ID,
)
from music_assistant.providers.chromecast.sendspin_bridge import SendspinChromecastBridge
from tests.common import use_real_create_task

# How the receiver answers the launch: it starts the app, refuses it with a LAUNCH_ERROR,
# loses the connection before it answers, or never answers at all.
LaunchReply = Literal["start", "refuse", "drop", "silence"]


def _make_bridge(
    reply: LaunchReply, refusal_reason: str | None = None
) -> tuple[SendspinChromecastBridge, list[dict[str, Any]]]:
    """
    Build a bridge for a Cast device whose receiver answers the launch as given.

    :param reply: How the receiver answers the launch of the Sendspin Cast App.
    :param refusal_reason: LAUNCH_ERROR reason reported by the receiver.
    :return: The bridge, and the list collecting the messages sent to the Cast app.
    """
    mass = MagicMock()
    # the launch runs in an executor and is acknowledged from that thread, so the real
    # running loop is needed to bridge back to the waiting coroutine
    mass.loop = asyncio.get_running_loop()
    use_real_create_task(mass)
    mass.streams.publish_ip = "192.168.1.10"
    mass.config.get_protocol_value = MagicMock(return_value=None)

    cast_player = MagicMock()
    cast_player.protocol_id = "cc_player"
    cast_player.display_name = "Esszimmer"
    cast_player.cc.app_id = None
    receiver = cast_player.cc.socket_client.receiver_controller
    receiver.launch_failure.reason = refusal_reason
    sent_messages: list[dict[str, Any]] = []

    def launch_app(app_id: str, *, force_launch: bool, callback_function: Any) -> None:  # noqa: ARG001
        if reply == "start":
            cast_player.cc.app_id = app_id
            callback_function(True, {"type": "RECEIVER_STATUS"})
        elif reply == "refuse":
            callback_function(False, {"type": "LAUNCH_ERROR", "reason": refusal_reason})
        elif reply == "drop":
            # pychromecast fails the pending request without a launch error of the receiver
            receiver.launch_failure = None
            callback_function(False, None)

    def send_app_message(namespace: str, message: dict[str, Any]) -> None:
        if cast_player.cc.app_id != SENDSPIN_CAST_APP_ID:
            raise UnsupportedNamespace(f"Namespace {namespace} is not supported by current app")
        sent_messages.append(message)

    receiver.launch_app = launch_app
    cast_player.cc.socket_client.send_app_message = send_app_message

    provider = MagicMock()
    provider.mass = mass
    provider.logger = logging.getLogger("test.cast_bridge")
    provider.bridge_manager.evaluate_bridge = AsyncMock()
    bridge = SendspinChromecastBridge(provider, cast_player, MagicMock(), "spb_aabbccddeeff")
    return bridge, sent_messages


def _assert_sendspin_offered(bridge: SendspinChromecastBridge, offered: bool) -> None:
    """
    Assert whether the device is still offered Sendspin.

    :param bridge: The bridge of the device.
    :param offered: Whether the device should still be offered Sendspin.
    """
    set_value = cast("MagicMock", bridge.mass.config.set_protocol_value)
    evaluate_bridge = cast("AsyncMock", bridge.provider.bridge_manager.evaluate_bridge)
    if offered:
        set_value.assert_not_called()
        evaluate_bridge.assert_not_called()
    else:
        set_value.assert_called_once_with("cc_player", CONF_SENDSPIN_UNSUPPORTED, True)
        evaluate_bridge.assert_awaited_once_with(bridge.cast_player)


async def test_refused_launch_fails_the_waiting_command() -> None:
    """The receiver's refusal reaches the waiting command with its reason, without delay."""
    bridge, _ = _make_bridge("refuse", refusal_reason="CAST_INIT_TIMEOUT")
    ready = bridge.reset_cast_app_ready()

    await bridge._launch_sendspin_app()

    assert ready.done()
    with pytest.raises(PlayerCommandFailed, match="CAST_INIT_TIMEOUT"):
        ready.result()


async def test_refused_launch_is_not_treated_as_a_running_app() -> None:
    """No config is sent to an app that did not start, and it is not marked active."""
    bridge, sent_messages = _make_bridge("refuse", refusal_reason="CAST_INIT_TIMEOUT")
    bridge.reset_cast_app_ready()

    await bridge._launch_sendspin_app()

    assert sent_messages == []
    assert bridge._cast_app_was_active is False


async def test_refusal_without_a_reason_still_fails() -> None:
    """A receiver that gives no reason still fails the waiting command."""
    bridge, _ = _make_bridge("refuse")
    ready = bridge.reset_cast_app_ready()

    await bridge._launch_sendspin_app()

    with pytest.raises(PlayerCommandFailed, match="no reason given"):
        ready.result()


async def test_accepted_launch_asks_for_the_identity() -> None:
    """A started app is asked for its identity and is left to report ready on its own."""
    bridge, sent_messages = _make_bridge("start")
    ready = bridge.reset_cast_app_ready()

    await bridge._launch_sendspin_app()

    assert [message["type"] for message in sent_messages] == ["identify"]
    assert bridge._cast_app_was_active is True
    # readiness comes from the app's own status reports, not from the launch
    assert not ready.done()
    _assert_sendspin_offered(bridge, True)


@pytest.mark.parametrize("refusal_reason", ["CAST_INIT_TIMEOUT", None])
async def test_refused_launch_stops_offering_sendspin(refusal_reason: str | None) -> None:
    """A device that refuses the app is recorded as unable to run it, and loses its output."""
    bridge, _ = _make_bridge("refuse", refusal_reason=refusal_reason)
    bridge.reset_cast_app_ready()

    await bridge._launch_sendspin_app()

    _assert_sendspin_offered(bridge, False)


async def test_unanswered_launch_stops_offering_sendspin() -> None:
    """A device that never answers the launch is recorded as unable to run the app."""
    bridge, sent_messages = _make_bridge("silence")
    bridge.reset_cast_app_ready()

    with patch.object(bridge_module, "APP_LAUNCH_TIMEOUT", 0.05):
        await bridge._launch_sendspin_app()

    assert sent_messages == []
    assert bridge._cast_app_was_active is False
    _assert_sendspin_offered(bridge, False)


async def test_unanswered_launch_fails_the_waiting_command() -> None:
    """The waiting command fails before the bridge is removed, which would cancel it instead."""
    bridge, _ = _make_bridge("silence")
    ready = bridge.reset_cast_app_ready()

    with patch.object(bridge_module, "APP_LAUNCH_TIMEOUT", 0.05):
        await bridge._launch_sendspin_app()

    assert ready.done()
    with pytest.raises(PlayerCommandFailed, match="did not answer the launch"):
        ready.result()


async def test_cancelled_launch_keeps_offering_sendspin() -> None:
    """A launch that gave way to the launch of another app says nothing about the device."""
    bridge, _ = _make_bridge("refuse", refusal_reason="CANCELLED")
    ready = bridge.reset_cast_app_ready()

    await bridge._launch_sendspin_app()

    with pytest.raises(PlayerCommandFailed, match="CANCELLED"):
        ready.result()
    _assert_sendspin_offered(bridge, True)


async def test_launch_failed_by_a_lost_connection_keeps_offering_sendspin() -> None:
    """A launch that failed because the connection to the device dropped is no refusal."""
    bridge, _ = _make_bridge("drop")
    ready = bridge.reset_cast_app_ready()

    await bridge._launch_sendspin_app()

    with pytest.raises(PlayerCommandFailed):
        ready.result()
    _assert_sendspin_offered(bridge, True)


async def test_launch_cancelled_by_stopping_the_bridge_keeps_offering_sendspin() -> None:
    """A launch cut short by the bridge stopping (player removed, shutdown) does not count."""
    bridge, _ = _make_bridge("silence")
    bridge.reset_cast_app_ready()
    loop = asyncio.get_running_loop()
    launch_sent = asyncio.Event()

    def launch_app(*_args: Any, **_kwargs: Any) -> None:
        loop.call_soon_threadsafe(launch_sent.set)

    receiver = cast("MagicMock", bridge.cast_player).cc.socket_client.receiver_controller
    receiver.launch_app = launch_app
    launch_task = asyncio.create_task(bridge._launch_sendspin_app())
    bridge._launch_task = launch_task
    await launch_sent.wait()

    await bridge.stop()

    assert launch_task.cancelled()
    _assert_sendspin_offered(bridge, True)
