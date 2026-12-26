"""Tests for the door to the default text engine."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.errors import (
    ActionUnavailable,
    RateLimited,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
)

from music_assistant.helpers.throttle_retry import MAX_RETRY_AFTER

from .common import Clock, create_text_plugin, set_up_controller

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Return the clock of the AI controller."""
    return Clock(monkeypatch)


async def test_the_default_engine_replies(mass_minimal: MusicAssistant) -> None:
    """A prompt goes to the default text engine, whose reply comes back as it is."""
    plugin = create_text_plugin("alpha", "bravo")
    plugin.ai_query.return_value = " the reply "
    controller = await set_up_controller(mass_minimal, plugin)

    assert await controller.query_text_engine("the prompt", timeout=5) == " the reply "
    plugin.ai_query.assert_awaited_once_with("the prompt", engine_id="alpha")


async def test_no_engine(mass_minimal: MusicAssistant) -> None:
    """Without a default text engine there is nothing to ask."""
    controller = await set_up_controller(mass_minimal)

    with pytest.raises(ActionUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)

    assert exc_info.value.translation_key == "no_text_engine"
    assert exc_info.value.translation_owner == "core.ai"


async def test_ceiling_for_the_whole_server(mass_minimal: MusicAssistant, clock: Clock) -> None:
    """The engine gets ten calls in any minute, a call above that is refused."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    await controller.query_text_engine("prompt", timeout=5)
    clock.now += 30
    for _ in range(9):
        await controller.query_text_engine("prompt", timeout=5)

    clock.now += 29
    with pytest.raises(ResourceBusyError) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)
    assert exc_info.value.translation_key == "text_engine_busy"
    assert plugin.ai_query.await_count == 10

    # only the first call is a minute old
    clock.now += 1
    await controller.query_text_engine("prompt", timeout=5)
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)
    assert plugin.ai_query.await_count == 11


async def test_back_off_after_an_engine_error(mass_minimal: MusicAssistant, clock: Clock) -> None:
    """An engine that failed is left alone for a minute, another engine is not."""
    plugin = create_text_plugin("alpha", "bravo")
    plugin.ai_query.side_effect = ValueError("out of credits")
    controller = await set_up_controller(mass_minimal, plugin)

    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)
    assert exc_info.value.translation_key == "text_engine_failed"
    assert "out of credits" not in str(exc_info.value)

    plugin.ai_query.side_effect = None
    clock.now += 59
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)
    assert plugin.ai_query.await_count == 1

    mass_minimal.config.set_raw_core_config_value("ai", "text_engine", "plugin_a/bravo")
    await controller.query_text_engine("prompt", timeout=5)
    mass_minimal.config.set_raw_core_config_value("ai", "text_engine", "plugin_a/alpha")

    clock.now += 1
    await controller.query_text_engine("prompt", timeout=5)
    assert plugin.ai_query.await_count == 3


async def test_a_timeout_of_the_engine_itself_is_an_error(mass_minimal: MusicAssistant) -> None:
    """An engine that gives up before the deadline failed, so it is left alone."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = TimeoutError
    controller = await set_up_controller(mass_minimal, plugin)

    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)

    assert exc_info.value.translation_key == "text_engine_failed"
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)


async def test_back_off_as_long_as_the_engine_asks(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """An engine gets the wait it asks for, but at least a minute and at most a day."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for asked, wait in ((120, 120), (5, 60), (MAX_RETRY_AFTER + 100, MAX_RETRY_AFTER)):
        plugin.ai_query.reset_mock()
        plugin.ai_query.side_effect = RateLimited("slow down", backoff_time=asked)
        with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
            await controller.query_text_engine("prompt", timeout=5)
        assert exc_info.value.translation_key == "text_engine_failed"
        plugin.ai_query.side_effect = None

        clock.now += wait - 1
        with pytest.raises(ResourceBusyError):
            await controller.query_text_engine("prompt", timeout=5)
        plugin.ai_query.assert_awaited_once()

        clock.now += 1
        await controller.query_text_engine("prompt", timeout=5)
        assert plugin.ai_query.await_count == 2


async def test_a_reply_the_engine_cancels_is_an_error(mass_minimal: MusicAssistant) -> None:
    """An engine that loses its connection and cancels the reply failed, so it is left alone."""
    reply: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def wait_for_reply(_prompt: str, **_kwargs: str) -> str:
        return await reply

    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = wait_for_reply
    controller = await set_up_controller(mass_minimal, plugin)
    asyncio.get_running_loop().call_soon(reply.cancel)

    # a CancelledError that gets out would end the test as cancelled, not as failed
    result = (
        await asyncio.gather(
            controller.query_text_engine("prompt", timeout=5), return_exceptions=True
        )
    )[0]

    assert isinstance(result, ResourceTemporarilyUnavailable)
    assert result.translation_key == "text_engine_failed"
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)


async def test_a_cancelled_caller(mass_minimal: MusicAssistant) -> None:
    """A caller that is cancelled stays cancelled, and the engine did not fail."""
    asked = asyncio.Event()

    async def never_reply(_prompt: str, **_kwargs: str) -> str:
        asked.set()
        await asyncio.Event().wait()
        return ""

    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = never_reply
    controller = await set_up_controller(mass_minimal, plugin)
    caller = asyncio.create_task(controller.query_text_engine("prompt", timeout=5))
    await asked.wait()

    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    plugin.ai_query.side_effect = None
    plugin.ai_query.return_value = "reply"
    assert await controller.query_text_engine("prompt", timeout=5) == "reply"


async def test_deadline(mass_minimal: MusicAssistant) -> None:
    """A call that takes too long is cancelled, and the engine can be called again."""
    cancelled = asyncio.Event()

    async def never_reply(_prompt: str, **_kwargs: str) -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return ""

    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = never_reply
    controller = await set_up_controller(mass_minimal, plugin)

    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=0.01)
    assert exc_info.value.translation_key == "text_engine_timeout"
    assert cancelled.is_set()

    plugin.ai_query.side_effect = None
    plugin.ai_query.return_value = "reply"
    assert await controller.query_text_engine("prompt", timeout=5) == "reply"


async def test_engine_error_is_not_logged(
    mass_minimal: MusicAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Only the kind of error of an engine is logged and passed on, not its text."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = ValueError("bad reply: SECRET-REPLY")
    controller = await set_up_controller(mass_minimal, plugin)
    # not in the call itself, as a traceback shows that line
    prompt = "SECRET-PROMPT"

    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.query_text_engine(prompt, timeout=5)
    # a caller may log the error with its traceback
    controller.logger.error("Failed", exc_info=exc_info.value)

    assert "The AI engine plugin_a/alpha failed: ValueError" in caplog.text
    assert "SECRET" not in caplog.text
