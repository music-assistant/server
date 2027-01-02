"""
Close functions of the server to the code of providers.

What counts is the module that makes the call. All code runs in one process, so this stops
mistakes, not intent.
"""

from __future__ import annotations

import logging
import sys
from functools import wraps
from inspect import iscoroutinefunction, markcoroutinefunction
from typing import TYPE_CHECKING, Any, NoReturn, cast

from music_assistant_models.errors import ProviderPermissionDenied

if TYPE_CHECKING:
    from collections.abc import Callable

LOGGER = logging.getLogger(__name__)

_PROVIDER_MODULES = "music_assistant.providers."
_logged_refusals: set[str] = set()


def check_provider_caller[Method: Callable[..., Any]](
    check: Callable[[Any, str], None],
) -> Callable[[Method], Method]:
    """
    Return a decorator that has every call of a method by the code of a provider checked first.

    :param check: Gets the object of the method and the domain of the provider that calls it,
        and calls `refuse_provider` when that provider may not.
    """

    def decorate(method: Method) -> Method:
        @wraps(method)
        def checked_method(self: Any, *args: Any, **kwargs: Any) -> Any:
            # an async function or generator is called like any other, so the frame above is
            # the code that makes the call, whoever awaits or reads it later
            caller = sys._getframe(1).f_globals.get("__name__", "")
            if caller.startswith(_PROVIDER_MODULES):
                check(self, caller.removeprefix(_PROVIDER_MODULES).partition(".")[0])
            return method(self, *args, **kwargs)

        if iscoroutinefunction(method):
            markcoroutinefunction(checked_method)
        return cast("Method", checked_method)

    return decorate


def refuse_provider(message: str) -> NoReturn:
    """
    Refuse the call of a provider, and log each message once as the provider may hide the error.

    :param message: Which provider may not do what, and what to use instead.
    :raises ProviderPermissionDenied: Always.
    """
    if message not in _logged_refusals:
        _logged_refusals.add(message)
        LOGGER.error(message)
    raise ProviderPermissionDenied(message)
