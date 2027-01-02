"""Tests for the door to the text engines."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidDataError,
    RateLimited,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
)

from music_assistant.helpers.throttle_retry import MAX_RETRY_AFTER
from music_assistant.models.plugin import PluginProvider

from .common import Clock, create_text_plugin, set_up_controller

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from music_assistant.controllers.ai import AIController
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.plugin import WebSearchMode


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
    plugin.ai_query_with_web_search.assert_not_called()


async def test_a_given_engine_replies(mass_minimal: MusicAssistant) -> None:
    """A prompt goes to the engine the caller gives, also when that is not the default."""
    plugin = create_text_plugin("alpha", "bravo")
    controller = await set_up_controller(mass_minimal, plugin)
    _, bravo = await plugin.get_ai_engines()

    await controller.query_text_engine("the prompt", timeout=5, engine=bravo)

    plugin.ai_query.assert_awaited_once_with("the prompt", engine_id="bravo")


@pytest.mark.parametrize("web_search", ["allow", "force"])
async def test_a_web_search_goes_to_the_engine(
    mass_minimal: MusicAssistant, web_search: WebSearchMode
) -> None:
    """A call that may or must search the web reaches the engine with that mode."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query_with_web_search.return_value = "the reply"
    controller = await set_up_controller(mass_minimal, plugin)

    reply = await controller.query_text_engine("prompt", timeout=5, web_search=web_search)

    assert reply == "the reply"
    plugin.ai_query_with_web_search.assert_awaited_once_with(
        "prompt", engine_id="alpha", web_search=web_search
    )
    plugin.ai_query.assert_not_called()


async def test_an_engine_without_web_search_replies_through_its_plain_query() -> None:
    """A plugin that only implements ai_query also answers a call that asks for a search."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.return_value = "the reply"

    reply = await PluginProvider.ai_query_with_web_search(
        plugin, "prompt", engine_id="alpha", web_search="force"
    )

    assert reply == "the reply"
    plugin.ai_query.assert_awaited_once_with("prompt", engine_id="alpha")


async def test_no_engine(mass_minimal: MusicAssistant) -> None:
    """Without a default text engine there is nothing to ask."""
    controller = await set_up_controller(mass_minimal)

    with pytest.raises(ActionUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)

    assert exc_info.value.translation_key == "no_text_engine"
    assert exc_info.value.translation_owner == "core.ai"


async def test_ceiling_of_an_engine(mass_minimal: MusicAssistant, clock: Clock) -> None:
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


async def test_the_ceiling_of_one_engine_leaves_another_alone(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """An engine whose calls are used does not keep another engine from being called."""
    plugin = create_text_plugin("alpha", "bravo")
    controller = await set_up_controller(mass_minimal, plugin)
    alpha, bravo = await plugin.get_ai_engines()
    for _ in range(10):
        await controller.query_text_engine("prompt", timeout=5, engine=alpha)
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5, engine=alpha)

    for _ in range(10):
        await controller.query_text_engine("prompt", timeout=5, engine=bravo)

    assert plugin.ai_query.await_count == 20
    assert clock.waits == []


async def test_no_back_off_after_a_first_error(mass_minimal: MusicAssistant) -> None:
    """A single error can be a hiccup, so the engine can be called again right away."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = [ValueError("out of credits"), "reply"]
    controller = await set_up_controller(mass_minimal, plugin)

    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)
    assert exc_info.value.translation_key == "text_engine_failed"
    assert exc_info.value.backoff_time == 0
    assert "out of credits" not in str(exc_info.value)

    assert await controller.query_text_engine("prompt", timeout=5) == "reply"


async def test_back_off_while_the_engine_keeps_failing(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """From its second error in a row an engine gets one call a minute, another engine is free."""
    plugin = create_text_plugin("alpha", "bravo")
    plugin.ai_query.side_effect = ValueError
    controller = await set_up_controller(mass_minimal, plugin)
    _, bravo = await plugin.get_ai_engines()
    assert await _fail(controller) == 0

    for _ in range(3):
        assert await _fail(controller) == 60
        plugin.ai_query.reset_mock()
        clock.now += 59
        with pytest.raises(ResourceBusyError):
            await controller.query_text_engine("prompt", timeout=5)
        plugin.ai_query.assert_not_awaited()
        clock.now += 1

    assert await _fail(controller) == 60
    plugin.ai_query.side_effect = None
    await controller.query_text_engine("prompt", timeout=5, engine=bravo)


async def test_a_reply_ends_a_row_of_errors(mass_minimal: MusicAssistant, clock: Clock) -> None:
    """The first error after a reply starts no back off again."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    plugin.ai_query.side_effect = ValueError
    assert await _fail(controller) == 0
    assert await _fail(controller) == 60
    clock.now += 60
    plugin.ai_query.side_effect = None
    await controller.query_text_engine("prompt", timeout=5)

    plugin.ai_query.side_effect = ValueError
    assert await _fail(controller) == 0
    assert await _fail(controller) == 60


async def test_a_passed_deadline_is_no_error_and_no_reply(mass_minimal: MusicAssistant) -> None:
    """A passed deadline starts no back off, and leaves a row of errors as it was."""

    async def never_reply(_prompt: str, **_kwargs: str) -> str:
        await asyncio.Event().wait()
        return ""

    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)

    async def pass_deadline() -> None:
        plugin.ai_query.side_effect = never_reply
        with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
            await controller.query_text_engine("prompt", timeout=0.01)
        assert exc_info.value.translation_key == "text_engine_timeout"
        plugin.ai_query.side_effect = ValueError

    await pass_deadline()
    await pass_deadline()
    assert await _fail(controller) == 0
    await pass_deadline()
    assert await _fail(controller) == 60


async def test_a_refused_request_is_no_error_and_no_reply(mass_minimal: MusicAssistant) -> None:
    """A request the engine refuses starts no back off, and leaves a row of errors as it was."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)

    async def refuse() -> None:
        plugin.ai_query.side_effect = InvalidDataError("the prompt is too long")
        assert await _fail(controller) == 0
        plugin.ai_query.side_effect = ValueError

    await refuse()
    await refuse()
    assert await _fail(controller) == 0
    await refuse()
    assert await _fail(controller) == 60


async def test_a_timeout_of_the_engine_itself_is_an_error(mass_minimal: MusicAssistant) -> None:
    """An engine that gives up before the deadline failed, so it is left alone when it repeats."""
    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = TimeoutError
    controller = await set_up_controller(mass_minimal, plugin)
    await _fail(controller)

    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)

    assert exc_info.value.translation_key == "text_engine_failed"
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)


async def test_back_off_as_long_as_the_engine_asks(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """An engine gets the wait it asks for at once, at least a minute and at most a day."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for error, wait in (
        (RateLimited("slow down", backoff_time=120), 120),
        (RateLimited("slow down", backoff_time=5), 60),
        (RateLimited("slow down", backoff_time=MAX_RETRY_AFTER + 100), MAX_RETRY_AFTER),
        (ResourceTemporarilyUnavailable("later"), 60),
    ):
        plugin.ai_query.reset_mock()
        plugin.ai_query.side_effect = error
        with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
            await controller.query_text_engine("prompt", timeout=5)
        assert exc_info.value.translation_key == "text_engine_failed"
        assert exc_info.value.backoff_time == wait
        plugin.ai_query.side_effect = None

        clock.now += wait - 1
        with pytest.raises(ResourceBusyError):
            await controller.query_text_engine("prompt", timeout=5)
        plugin.ai_query.assert_awaited_once()

        clock.now += 1
        await controller.query_text_engine("prompt", timeout=5)
        assert plugin.ai_query.await_count == 2


async def test_a_longer_back_off_stays(mass_minimal: MusicAssistant, clock: Clock) -> None:
    """A call that fails while the engine asked for a longer wait does not shorten that wait."""
    fail_late = asyncio.Event()

    async def fail(prompt: str, **_kwargs: str) -> str:
        if prompt == "late":
            await fail_late.wait()
            raise ValueError
        raise RateLimited("slow down", backoff_time=120)

    plugin = create_text_plugin("alpha")
    plugin.ai_query.side_effect = fail
    controller = await set_up_controller(mass_minimal, plugin)
    late = asyncio.create_task(controller.query_text_engine("late", timeout=5))
    await _let_run()
    with pytest.raises(ResourceTemporarilyUnavailable):
        await controller.query_text_engine("prompt", timeout=5)
    clock.now += 0.6
    fail_late.set()
    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await late
    # rounded up, so a caller that waits this long is not refused
    assert exc_info.value.backoff_time == 120

    clock.now += 119
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)
    assert plugin.ai_query.await_count == 2


async def test_a_reply_the_engine_cancels_is_an_error(mass_minimal: MusicAssistant) -> None:
    """An engine that loses its connection and cancels the reply failed."""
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
    # the first of a row of errors
    plugin.ai_query.side_effect = ValueError
    assert await _fail(controller) == 60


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

    plugin.ai_query.side_effect = ValueError
    assert await _fail(controller) == 0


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
    assert exc_info.value.backoff_time == 0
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


async def test_background_calls_leave_room_for_people(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """Background calls wait after five in a minute, a person can still use the other five."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for _ in range(5):
        await _query_in_background(controller)
    waiting = asyncio.create_task(_query_in_background(controller))
    await _let_run()
    assert clock.waits == [60]

    for _ in range(5):
        await controller.query_text_engine("prompt", timeout=5)
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)
    assert plugin.ai_query.await_count == 10

    clock.now += 59
    await _let_run()
    assert plugin.ai_query.await_count == 10
    clock.now += 1
    await waiting
    assert plugin.ai_query.await_count == 11


async def test_a_background_call_waits_for_the_ceiling(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """A background call also waits when people used all calls, and counts for the ceiling."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    await controller.query_text_engine("prompt", timeout=5)
    clock.now += 20
    for _ in range(9):
        await controller.query_text_engine("prompt", timeout=5)
    waiting = asyncio.create_task(_query_in_background(controller))
    await _let_run()
    assert clock.waits == [40]

    clock.now += 40
    await waiting

    assert plugin.ai_query.await_count == 11
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)


async def test_a_person_can_take_the_room_a_background_call_waits_for(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """A background call waits on when the room it waited for is gone, within the ceiling."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    await controller.query_text_engine("prompt", timeout=5)
    clock.now += 20
    for _ in range(9):
        await controller.query_text_engine("prompt", timeout=5)
    waiting = asyncio.create_task(_query_in_background(controller))
    await _let_run()

    clock.now += 40
    await controller.query_text_engine("prompt", timeout=5)
    await _let_run()
    assert clock.waits == [40, 20]
    assert plugin.ai_query.await_count == 11

    clock.now += 20
    await waiting
    assert plugin.ai_query.await_count == 12


async def test_the_wait_is_not_part_of_the_deadline(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """The deadline of a background call covers the reply of the engine only."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for _ in range(5):
        await _query_in_background(controller)
    waiting = asyncio.create_task(
        controller.query_text_engine("late", timeout=0.01, background=True)
    )
    # longer than the deadline on the clock of the event loop, which is not the one of the test
    await asyncio.sleep(0.05)
    assert not waiting.done()

    clock.now += 60
    await waiting

    plugin.ai_query.assert_awaited_with("late", engine_id="alpha")


async def test_background_calls_wait_in_line(mass_minimal: MusicAssistant, clock: Clock) -> None:
    """Background calls that wait are made in the order they were asked for."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    await _query_in_background(controller)
    clock.now += 30
    for _ in range(4):
        await _query_in_background(controller)
    first = asyncio.create_task(_query_in_background(controller, "first"))
    await _let_run()
    plugin.ai_query.reset_mock()

    # room for one, which a call that starts right then does not take from the one that waits
    clock.now += 30
    second = asyncio.Task(
        _query_in_background(controller, "second"),
        loop=asyncio.get_running_loop(),
        eager_start=True,
    )
    await first
    await _let_run()
    assert _get_prompts(plugin) == ["first"]
    assert not second.done()

    clock.now += 30
    await second
    assert _get_prompts(plugin) == ["first", "second"]


async def test_no_background_call_while_the_engine_backs_off(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """A background call is refused at once while the engine backs off, not kept waiting."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for _ in range(5):
        await _query_in_background(controller)
    waiting = asyncio.create_task(_query_in_background(controller))
    await _let_run()
    plugin.ai_query.side_effect = RateLimited("slow down", backoff_time=120)
    with pytest.raises(ResourceTemporarilyUnavailable):
        await controller.query_text_engine("prompt", timeout=5)
    plugin.ai_query.side_effect = None
    plugin.ai_query.reset_mock()

    # neither its own limit nor the call ahead of it keeps it waiting
    async with asyncio.timeout(1):
        with pytest.raises(ResourceBusyError) as exc_info:
            await _query_in_background(controller)
    assert exc_info.value.translation_key == "text_engine_busy"

    # the engine still backs off when it is the turn of the call that waits
    clock.now += 60
    with pytest.raises(ResourceBusyError):
        await waiting
    plugin.ai_query.assert_not_awaited()

    # none of the refused calls counted
    clock.now += 60
    for _ in range(5):
        await _query_in_background(controller)
    assert clock.waits == [60]


async def test_no_background_call_to_an_engine_that_is_gone(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """A background call is not made when its engine is gone by the time its turn comes."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for _ in range(5):
        await _query_in_background(controller)
    waiting = asyncio.create_task(_query_in_background(controller))
    await _let_run()
    plugin.ai_query.reset_mock()

    plugin.get_ai_engines.return_value = []
    clock.now += 60
    with pytest.raises(ActionUnavailable) as exc_info:
        await waiting

    assert exc_info.value.translation_key == "no_text_engine"
    plugin.ai_query.assert_not_awaited()


async def test_a_cancelled_background_call_leaves_the_line(
    mass_minimal: MusicAssistant, clock: Clock
) -> None:
    """A waiting call that is cancelled counts for no limit and gives its place to the next."""
    plugin = create_text_plugin("alpha")
    controller = await set_up_controller(mass_minimal, plugin)
    for _ in range(5):
        await _query_in_background(controller)
    first = asyncio.create_task(_query_in_background(controller, "first"))
    second = asyncio.create_task(_query_in_background(controller, "second"))
    await _let_run()
    plugin.ai_query.reset_mock()

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    clock.now += 60
    await second

    assert _get_prompts(plugin) == ["second"]
    waits = len(clock.waits)
    for _ in range(4):
        await _query_in_background(controller)
    for _ in range(5):
        await controller.query_text_engine("prompt", timeout=5)
    assert len(clock.waits) == waits
    with pytest.raises(ResourceBusyError):
        await controller.query_text_engine("prompt", timeout=5)


async def _fail(controller: AIController) -> int:
    """Ask the default text engine, which fails, and return the back off the error tells."""
    with pytest.raises(ResourceTemporarilyUnavailable) as exc_info:
        await controller.query_text_engine("prompt", timeout=5)
    assert exc_info.value.translation_key == "text_engine_failed"
    return exc_info.value.backoff_time


async def _query_in_background(controller: AIController, prompt: str = "prompt") -> str:
    """Ask the default text engine something no person waits for."""
    return await controller.query_text_engine(prompt, timeout=5, background=True)


async def _let_run() -> None:
    """Let the tasks that can run do so, without moving the clock of the AI controller."""
    for _ in range(10):
        await asyncio.sleep(0)


def _get_prompts(plugin: MagicMock) -> list[str]:
    """Return the prompts the engines of a plugin were asked, in order."""
    return [call.args[0] for call in plugin.ai_query.await_args_list]
