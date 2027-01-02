"""Helpers for dealing with API's to interact with Music Assistant."""

from __future__ import annotations

import importlib
import inspect
import logging
import pkgutil
import re
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import MISSING, dataclass
from datetime import datetime
from enum import Enum
from functools import cache
from types import FunctionType, MethodType, NoneType, UnionType
from typing import TYPE_CHECKING, Any, Final, TypeVar, Union, get_args, get_origin, get_type_hints

from mashumaro.exceptions import MissingField
from music_assistant_models.api import ErrorResultMessage
from music_assistant_models.media_items.media_item import MediaItem

from music_assistant.helpers.json import JSON_DECODE_EXCEPTIONS, json_dumps, json_loads
from music_assistant.helpers.util import try_parse_bool

if TYPE_CHECKING:
    from music_assistant_models.auth import Scope
    from music_assistant_models.errors import MusicAssistantError

    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)

_F = TypeVar("_F", bound=Callable[..., Any])

# Cache for resolved type alias strings to avoid repeated imports
_TYPE_ALIAS_CACHE: dict[str, Any] = {}
_MODEL_TYPE_CACHE: dict[str, Any] = {}
_MAX_TYPE_HINT_RESOLVE_ATTEMPTS = 32
# Attribute of a method's function that holds its resolved type hints
_RESOLVED_TYPE_HINTS_ATTRIBUTE: Final = "_api_command_type_hints"

# the arguments, by name, that hold the id of a player (or of several) in the commands
# that have them; a client names a queue by the id of its player
PLAYER_ID_ARGUMENTS: Final[frozenset[str]] = frozenset(
    {
        "player_id",
        "queue_id",
        "target_player",
        "source_queue_id",
        "target_queue_id",
        "venue_player_id",
        "web_player_id",
        "player_ids",
        "child_player_ids",
        "player_ids_to_add",
        "player_ids_to_remove",
        "members",
        "player_filter",
    }
)
# the arguments, by name, that hold the id of a queue in the commands that have them; a client
# sends the id of the queue's player there
QUEUE_ID_ARGUMENTS: Final[frozenset[str]] = frozenset(
    {"queue_id", "source_queue_id", "target_queue_id"}
)

_REDACTED = "<redacted>"
_EMBEDDED_IMAGE_PREFIX = "data:image/"
_SECRET_KEY_SUFFIXES = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "auth",
    "authorization",
    "credential",
    "credentials",
    "cookie",
    "apikey",
    "api_key",
    "app_key",
    "client_key",
    "access_key",
    "private_key",
)
# a config values map (its secure entries can have any key), a guest join code or sign-in
# code, a PKCE code verifier, and the code a device signs in with
_SECRET_KEYS = ("values", "code", "code_verifier", "device_code")
_RE_JWT = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*")
# without \u escapes, every redaction needs one of these in the (lowercased) message text:
# the end of a secret key, a whole secret key, a JWT or an embedded image
_SECRET_HINTS = (
    *(f'{suffix}"' for suffix in _SECRET_KEY_SUFFIXES),
    *(f'"{key}"' for key in _SECRET_KEYS),
    "eyj",
    _EMBEDDED_IMAGE_PREFIX,
)


@dataclass
class APICommandHandler:
    """Model for an API command handler."""

    command: str
    signature: inspect.Signature
    type_hints: dict[str, Any]
    target: Callable[..., Coroutine[Any, Any, Any] | AsyncGenerator[Any, Any]]
    authenticated: bool = True
    # a tuple lists scopes of which one suffices, None means any authenticated user
    required_scope: Scope | tuple[Scope, ...] | None = None
    allow_impersonation: bool = False  # If True, the command accepts a 'user' argument
    alias: bool = False  # If True, this is an alias for backward compatibility

    @property
    def required_scope_label(self) -> str | None:
        """Return the required scope(s) as text, None when any authenticated user may call."""
        if self.required_scope is None:
            return None
        if isinstance(self.required_scope, tuple):
            return " or ".join(str(scope) for scope in self.required_scope)
        return str(self.required_scope)

    @classmethod
    def parse(
        cls,
        command: str,
        func: Callable[..., Coroutine[Any, Any, Any] | AsyncGenerator[Any, Any]],
        authenticated: bool = True,
        required_scope: Scope | tuple[Scope, ...] | None = None,
        allow_impersonation: bool = False,
        alias: bool = False,
    ) -> APICommandHandler:
        """
        Parse APICommandHandler by providing a function.

        :param command: The command name/path.
        :param func: The function to handle the command.
        :param authenticated: Whether authentication is required (default: True).
        :param required_scope: Scope required to execute the command, a tuple of scopes
            of which the caller needs one, None for any authenticated user.
            ``Scope.ALL`` (``*``) means administrators only.
        :param allow_impersonation: Whether the command accepts a 'user' argument
            to execute the command on behalf of another user (default: False).
        :param alias: Whether this is an alias for backward compatibility (default: False).
        """
        type_hints = _get_type_hints_for_api_command(func)
        # workaround for generic typevar ItemCls that needs to be resolved
        # to the real media item type. TODO: find a better way to do this
        # without this hack
        # Import type aliases to compare against
        from music_assistant_models.config_entries import (  # noqa: PLC0415
            ConfigValueType as config_value_type,  # noqa: N813
        )
        from music_assistant_models.media_items import (  # noqa: PLC0415
            MediaItemType as media_item_type,  # noqa: N813
        )

        for key, value in type_hints.items():
            # Handle generic types (list, tuple, dict, etc.) that may contain TypeVars
            # For example: list[ItemCls] should become list[Artist]
            # For example: dict[str, ConfigValueType] should preserve ConfigValueType
            origin = get_origin(value)
            if origin in (list, tuple, set, frozenset, dict):
                args = get_args(value)
                if args:
                    new_args, changed = _resolve_generic_type_args(
                        args, func, config_value_type, media_item_type
                    )
                    if changed:
                        # Reconstruct the generic type with resolved TypeVars
                        type_hints[key] = origin[tuple(new_args)]
                continue

            # Handle Union types that may contain TypeVars
            # For example: _ConfigValueT | ConfigValueType should become just "ConfigValueType"
            # when _ConfigValueT is bound to ConfigValueType
            if origin is Union or origin is UnionType:
                args = get_args(value)
                # Check if union contains a TypeVar
                # If the TypeVar's bound is a union that was flattened into the current union,
                # we can just use the bound type for documentation purposes
                typevar_found = False
                for i, arg in enumerate(args):
                    if isinstance(arg, TypeVar) and arg.__bound__ is not None:
                        typevar_found = True
                        type_hints[key] = _resolve_typevar_in_union(arg, func, args, i)
                        break
                if typevar_found:
                    continue
            if not hasattr(value, "__name__"):
                continue
            if value.__name__ == "ItemCls":
                type_hints[key] = func.__self__.item_cls  # type: ignore[attr-defined]
            # Resolve TypeVars to their bound type for API documentation
            # This handles cases like _ConfigValueT which should show as ConfigValueType
            elif isinstance(value, TypeVar):
                if value.__bound__ is not None:
                    type_hints[key] = value.__bound__
        signature = inspect.signature(func)
        # the 'user' argument of impersonation-enabled commands is injected by the
        # command dispatch, so it may not clash with the handler's own arguments
        if allow_impersonation and not signature.parameters.keys().isdisjoint(("user", "username")):
            msg = f"Command {command} allows impersonation but accepts a user(name) argument"
            raise RuntimeError(msg)
        return APICommandHandler(
            command=command,
            signature=signature,
            type_hints=type_hints,
            target=func,
            authenticated=authenticated,
            required_scope=required_scope,
            allow_impersonation=allow_impersonation,
            alias=alias,
        )


def api_command(
    command: str,
    authenticated: bool = True,
    required_scope: Scope | tuple[Scope, ...] | None = None,
    allow_impersonation: bool = False,
    alias: bool = False,
) -> Callable[[_F], _F]:
    """
    Decorate a function as API route/command.

    :param command: The command name/path.
    :param authenticated: Whether authentication is required (default: True).
    :param required_scope: Scope required to execute the command, a tuple of scopes
        of which the caller needs one, None means any authenticated user.
        ``Scope.ALL`` (``*``) means administrators only.
    :param allow_impersonation: Whether the command accepts a 'user' argument
        to execute the command on behalf of another user (default: False).
    :param alias: Whether this is a backward-compatible alias (default: False).
        Aliases remain functional but are hidden from the API documentation.
    """

    def decorate(func: _F) -> _F:
        func.api_cmd = command  # type: ignore[attr-defined]
        func.api_authenticated = authenticated  # type: ignore[attr-defined]
        func.api_required_scope = required_scope  # type: ignore[attr-defined]
        func.api_allow_impersonation = allow_impersonation  # type: ignore[attr-defined]
        func.api_alias = alias  # type: ignore[attr-defined]
        return func

    return decorate


def parse_arguments(
    func_sig: inspect.Signature,
    func_types: dict[str, Any],
    args: dict[str, Any] | None,
    strict: bool = False,
) -> dict[str, Any]:
    """Parse (and convert) incoming arguments to correct types."""
    if args is None:
        args = {}
    final_args = {}
    # ignore extra args if not strict
    if strict:
        for key in args:
            if key not in func_sig.parameters:
                raise KeyError(f"Invalid parameter: '{key}'")
    # parse arguments to correct type
    for name, param in func_sig.parameters.items():
        value_type = func_types[name]
        # Skip type[X] parameters — these are for static type checking only
        # and must not be resolved from API input.
        if _is_type_hint(value_type):
            continue
        value = args.get(name)
        default = MISSING if param.default is inspect.Parameter.empty else param.default
        try:
            final_args[name] = parse_value(name, value, value_type, default)
        except TypeError:
            # retry one more time with allow_value_convert=True
            final_args[name] = parse_value(
                name, value, value_type, default, allow_value_convert=True
            )
    return final_args


def run_api_command(
    mass: MusicAssistant, handler: APICommandHandler, args: Mapping[str, Any]
) -> Any:
    """
    Call the handler of an API command, with the ids in its arguments resolved.

    The legacy player ids are resolved, and each queue that is named by its player gets the
    id of its own.

    :param mass: The MusicAssistant instance.
    :param handler: The handler of the command.
    :param args: The arguments of the command, by name.
    :return: What the handler returns, which may be a coroutine or an async generator.
    """
    return handler.target(**resolve_queue_ids(mass, resolve_player_ids(mass, args)))


def api_error_message(message_id: str, error: MusicAssistantError) -> ErrorResultMessage:
    """
    Return the message that reports an error of a command to an API client.

    :param message_id: The id of the command the error answers.
    :param error: The error the command raised.
    """
    return ErrorResultMessage(
        message_id,
        error.error_code,
        str(error) or error.__class__.__name__,
        translation_key=error.translation_key,
        translation_args=error.translation_args,
        translation_owner=error.translation_owner,
        data=error.data,
    )


def resolve_player_ids(mass: MusicAssistant, args: Mapping[str, Any]) -> dict[str, Any]:
    """
    Return the arguments of an API command with the legacy player ids in them resolved.

    A player keeps answering to its legacy ids: in the arguments named in
    PLAYER_ID_ARGUMENTS, each of them is replaced by the id of its player.

    :param mass: The MusicAssistant instance.
    :param args: The arguments of the command, by name.
    """
    resolved = dict(args)
    for name in PLAYER_ID_ARGUMENTS.intersection(args):
        value = args[name]
        if isinstance(value, str):
            resolved[name] = mass.players.resolve_player_id(value)
        elif isinstance(value, list):
            resolved[name] = [
                mass.players.resolve_player_id(item) if isinstance(item, str) else item
                for item in value
            ]
    return resolved


def resolve_queue_ids(mass: MusicAssistant, args: Mapping[str, Any]) -> dict[str, Any]:
    """
    Return the arguments of an API command with each queue in them named by its own id.

    A client names a queue by the id of its player: in the arguments named in
    QUEUE_ID_ARGUMENTS, each such player id is replaced by the id of that player's queue.

    :param mass: The MusicAssistant instance.
    :param args: The arguments of the command, by name, with their legacy player ids resolved.
    """
    resolved = dict(args)
    for name in QUEUE_ID_ARGUMENTS.intersection(args):
        if isinstance(value := args[name], str):
            resolved[name] = mass.player_queues.queue_id_for(value)
    return resolved


def parse_utc_timestamp(datetime_string: str) -> datetime:
    """Parse datetime from string."""
    return datetime.fromisoformat(datetime_string)


def parse_value(
    name: str,
    value: Any,
    value_type: Any,
    default: Any = MISSING,
    allow_value_convert: bool = False,
) -> Any:
    """Try to parse a value from raw (json) data and type annotations."""
    # Resolve string type hints early for proper handling
    if isinstance(value_type, str):
        value_type = _resolve_string_type(value_type)
        # If still a string after resolution, return value as-is
        if isinstance(value_type, str):
            LOGGER.debug("Unknown string type hint: %s, returning value as-is", value_type)
            return value

    if isinstance(value, dict) and hasattr(value_type, "from_dict"):
        # Only validate media_type for actual MediaItem subclasses, not for other classes
        # like StreamDetails that have a media_type field for a different purpose
        if (
            "media_type" in value
            and value_type.__name__ != "ItemMapping"
            and issubclass(value_type, MediaItem)
            and value["media_type"] != value_type.media_type
        ):
            msg = "Invalid MediaType"
            raise ValueError(msg)
        return value_type.from_dict(value)

    if value is None and not isinstance(default, type(MISSING)):
        return default
    if value is None and value_type is NoneType:
        return None
    origin = get_origin(value_type)
    if origin is tuple and (subtypes := get_args(value_type)) and subtypes[-1] is not Ellipsis:
        return _parse_fixed_length_tuple(name, value, value_type, subtypes, allow_value_convert)
    # a list subclass such as UniqueList is rebuilt as its own type
    if origin in (tuple, list, set, frozenset, Sequence, Iterable) or (
        isinstance(origin, type) and issubclass(origin, list)
    ):
        return _parse_sequence(name, value, value_type, origin, allow_value_convert)
    if origin is dict:
        return _parse_dict(name, value, value_type, allow_value_convert)
    if origin is Union or origin is UnionType:
        return _parse_union(name, value, value_type, allow_value_convert)
    if origin is type:
        # type[X] parameters are skipped in parse_arguments so this branch
        # should not be reachable from API input. Reject as a safeguard.
        msg = f"Cannot resolve type from string: {value!r}"
        raise ValueError(msg)
    if value_type is Any:
        return value
    if value is None and value_type is not NoneType:
        msg = f"`{name}` of type `{value_type}` is required."
        raise KeyError(msg)

    try:
        # an enum that falls back to a member for an unknown value would take a list or a dict
        if issubclass(value_type, Enum) and not isinstance(value, list | dict):
            return value_type(value)
        if issubclass(value_type, datetime):
            assert isinstance(value, str)  # for type checking
            return parse_utc_timestamp(value)
    except TypeError:
        # happens if value_type is not a class
        pass

    if allow_value_convert:
        value = _convert_common_value(value, value_type)

    if not isinstance(value, value_type):
        # all options failed, raise exception
        msg = (
            f"Value of type {type(value)} is invalid for {name}, "
            f"expected value of type {value_type}"
        )
        raise TypeError(msg)
    return value


def redact_secrets(data: Any) -> Any:
    """
    Return a copy of API message data with its secrets replaced by a placeholder, for logging.

    Hides every string under a secret-looking key (passwords, tokens, keys, join codes) or a
    config ``values`` map, every JWT and every embedded image. The keys and all other values
    stay readable.

    :param data: Decoded API message data (dicts, lists and scalars).
    """
    return _redact_secrets(data, secret=False)


def redact_json_secrets(message: str | bytes) -> str:
    """
    Return a JSON API message with its secrets replaced by a placeholder, for logging.

    Hides the same values as redact_secrets; a message that is not valid JSON but could hold
    a secret is replaced as a whole.

    :param message: The message in JSON, as sent over the API.
    """
    text = message.decode(errors="replace") if isinstance(message, bytes) else message
    lowered = text.lower()
    if "\\u" not in text and not any(hint in lowered for hint in _SECRET_HINTS):
        return text
    try:
        return json_dumps(_redact_secrets(json_loads(text), secret=False))
    except JSON_DECODE_EXCEPTIONS:
        return _REDACTED


def _resolve_string_type(type_str: str) -> Any:
    """
    Resolve a string type reference back to the actual type.

    This is needed when type aliases like ConfigValueType are converted to strings
    during type hint resolution to avoid isinstance() errors with complex unions.

    Uses a module-level cache to avoid repeated imports.

    :param type_str: String name of the type (e.g., "ConfigValueType").
    :return: The actual type object, or the string if resolution fails.
    """
    # Check cache first
    if type_str in _TYPE_ALIAS_CACHE:
        return _TYPE_ALIAS_CACHE[type_str]

    type_alias_map = {
        "ConfigValueType": ("music_assistant_models.config_entries", "ConfigValueType"),
        "MediaItemType": ("music_assistant_models.media_items", "MediaItemType"),
    }

    if type_str not in type_alias_map:
        # Cache the string itself for unknown types
        _TYPE_ALIAS_CACHE[type_str] = type_str
        return type_str

    module_name, type_name = type_alias_map[type_str]
    try:
        module = importlib.import_module(module_name)
        resolved_type = getattr(module, type_name)
        # Cache the successfully resolved type
        _TYPE_ALIAS_CACHE[type_str] = resolved_type
        return resolved_type
    except (ImportError, AttributeError) as err:
        LOGGER.warning("Failed to resolve type alias %s: %s", type_str, err)
        # Cache the string to avoid repeated failed attempts
        _TYPE_ALIAS_CACHE[type_str] = type_str
        return type_str


@cache
def _get_model_module_names() -> tuple[str, ...]:
    """Return all module names from the music_assistant_models package."""
    try:
        music_assistant_models = importlib.import_module("music_assistant_models")
    except ImportError:
        return ()
    try:
        return tuple(
            mod.name
            for mod in pkgutil.walk_packages(
                music_assistant_models.__path__, prefix="music_assistant_models."
            )
        )
    except Exception:  # noqa: BLE001 - importing a module can raise anything
        return ()


def _resolve_model_type(name: str) -> Any | None:
    """Resolve a type from the music_assistant_models package by name."""
    if name in _MODEL_TYPE_CACHE:
        return _MODEL_TYPE_CACHE[name]

    try:
        music_assistant_models = importlib.import_module("music_assistant_models")
    except ImportError:
        _MODEL_TYPE_CACHE[name] = None
        return None

    if hasattr(music_assistant_models, name):
        resolved = getattr(music_assistant_models, name)
        _MODEL_TYPE_CACHE[name] = resolved
        return resolved

    for module_name in _get_model_module_names():
        try:
            module = importlib.import_module(module_name)
            if hasattr(module, name):
                resolved = getattr(module, name)
                _MODEL_TYPE_CACHE[name] = resolved
                return resolved
        except ImportError:
            continue

    _MODEL_TYPE_CACHE[name] = None
    return None


def _extract_name_error_symbol(error: NameError) -> str | None:
    """Extract the missing symbol name from NameError messages."""
    msg = str(error)
    if "name '" in msg and "' is not defined" in msg:
        return msg.split("name '", 1)[1].split("'", 1)[0]
    return None


def _get_type_hints_for_api_command(func: Callable[..., Any]) -> dict[str, Any]:
    """
    Get type hints for API command handlers with fallback for model types.

    We need this because API command handlers are often declared in controllers with
    type-only imports under TYPE_CHECKING (to avoid runtime cycles), e.g.:
      from typing import TYPE_CHECKING
      if TYPE_CHECKING:
          from music_assistant_models.background_task import BackgroundTask

    Without this fallback, get_type_hints() raises NameError when evaluating
    forward refs like "BackgroundTask" at runtime during API registration.
    """
    # All instances share the function of a method, so its hints are resolved once and kept there.
    # Each caller gets a copy, because it fills in types that differ per instance.
    function_attributes: dict[str, Any] | None = None
    if isinstance(func, MethodType) and isinstance(func.__func__, FunctionType):
        function_attributes = vars(func.__func__)
        resolved_hints = function_attributes.get(_RESOLVED_TYPE_HINTS_ATTRIBUTE)
        if resolved_hints is not None:
            return dict(resolved_hints)
    globalns = dict(getattr(func, "__globals__", {}))
    localns: dict[str, Any] = {}
    for _attempt in range(_MAX_TYPE_HINT_RESOLVE_ATTEMPTS):
        try:
            type_hints = get_type_hints(func, globalns=globalns, localns=localns)
        except NameError as err:
            missing_name = _extract_name_error_symbol(err)
            if not missing_name:
                raise
            resolved = _resolve_model_type(missing_name)
            if resolved is None:
                raise
            globalns[missing_name] = resolved
            continue
        if function_attributes is not None:
            function_attributes[_RESOLVED_TYPE_HINTS_ATTRIBUTE] = type_hints
        return dict(type_hints)
    msg = f"Exceeded type hint resolution attempts for API command {func.__qualname__}"
    raise RuntimeError(msg)


def _resolve_generic_type_args(
    args: tuple[Any, ...],
    func: Callable[..., Coroutine[Any, Any, Any] | AsyncGenerator[Any, Any]],
    config_value_type: Any,
    media_item_type: Any,
) -> tuple[list[Any], bool]:
    """
    Resolve TypeVars and type aliases in generic type arguments.

    :param args: Type arguments from a generic type (e.g., from list[T] or dict[K, V])
    :param func: The function being analyzed
    :param config_value_type: The ConfigValueType type alias to compare against
    :param media_item_type: The MediaItemType type alias to compare against
    :return: Tuple of (resolved_args, changed) where changed is True if any args were modified
    """
    new_args: list[Any] = []
    changed = False

    for arg in args:
        # Check if arg matches ConfigValueType union (type alias that was expanded)
        if arg == config_value_type:
            # Replace with string reference to preserve type alias
            new_args.append("ConfigValueType")
            changed = True
        # Check if arg matches MediaItemType union (type alias that was expanded)
        elif arg == media_item_type:
            # Replace with string reference to preserve type alias
            new_args.append("MediaItemType")
            changed = True
        elif isinstance(arg, TypeVar):
            # For ItemCls, resolve to concrete type
            if arg.__name__ == "ItemCls" and hasattr(func, "__self__"):
                if hasattr(func.__self__, "item_cls"):
                    new_args.append(func.__self__.item_cls)
                    changed = True
                else:
                    new_args.append(arg)
            # For ConfigValue TypeVars, resolve to string name
            elif "ConfigValue" in arg.__name__:
                new_args.append("ConfigValueType")
                changed = True
            else:
                new_args.append(arg)
        # Check if arg is a Union containing a TypeVar
        elif get_origin(arg) in (Union, UnionType):
            union_args = get_args(arg)
            for union_arg in union_args:
                if isinstance(union_arg, TypeVar) and union_arg.__bound__ is not None:
                    # Resolve the TypeVar in the union
                    union_arg_index = union_args.index(union_arg)
                    resolved = _resolve_typevar_in_union(
                        union_arg, func, union_args, union_arg_index
                    )
                    new_args.append(resolved)
                    changed = True
                    break
            else:
                # No TypeVar found in union, keep as-is
                new_args.append(arg)
        else:
            new_args.append(arg)

    return new_args, changed


def _resolve_typevar_in_union(
    arg: TypeVar,
    func: Callable[..., Coroutine[Any, Any, Any] | AsyncGenerator[Any, Any]],
    args: tuple[Any, ...],
    i: int,
) -> Any:
    """
    Resolve a TypeVar found in a Union to its concrete type.

    :param arg: The TypeVar to resolve.
    :param func: The function being analyzed.
    :param args: All args from the Union.
    :param i: Index of the TypeVar in the args.
    """
    bound_type = arg.__bound__
    if not bound_type or not hasattr(arg, "__name__"):
        return bound_type

    type_var_name = arg.__name__

    # Map TypeVar names to their type alias names
    if "ConfigValue" in type_var_name:
        return "ConfigValueType"

    if type_var_name == "ItemCls":
        # Resolve ItemCls to the actual media item class (e.g., Artist, Album, Track)
        if hasattr(func, "__self__") and hasattr(func.__self__, "item_cls"):
            resolved_type = func.__self__.item_cls
            # Preserve other types in the union (like None for Optional)
            other_args = [a for j, a in enumerate(args) if j != i]
            if other_args:
                # Reconstruct union with resolved type
                return Union[resolved_type, *other_args]
            return resolved_type
        # Fallback to bound if we can't get item_cls
        return bound_type

    # Check if the bound is MediaItemType by comparing the union
    from music_assistant_models.media_items import (  # noqa: PLC0415
        MediaItemType as media_item_type,  # noqa: N813
    )

    if bound_type == media_item_type:
        return "MediaItemType"

    # Fallback to the bound type
    return bound_type


def _is_type_hint(value_type: Any) -> bool:
    """
    Check if a type annotation is or contains type[X].

    Handles both ``type[X]`` and ``type[X] | None``.
    """
    origin = get_origin(value_type)
    if origin is type:
        return True
    if origin is Union or origin is UnionType:
        return any(get_origin(arg) is type for arg in get_args(value_type))
    return False


def _parse_fixed_length_tuple(
    name: str,
    value: Any,
    value_type: Any,
    subtypes: tuple[Any, ...],
    allow_value_convert: bool,
) -> tuple[Any, ...]:
    """
    Parse a value against a fixed-length tuple annotation.

    :param name: Name of the value, used in error messages.
    :param value: The raw (json) value to parse.
    :param value_type: The tuple annotation to parse against.
    :param subtypes: The type arguments of the tuple annotation, one per position.
    :param allow_value_convert: Whether conversion of common type mistakes is allowed.
    """
    # a fixed-length tuple annotates every position separately, so each member is
    # parsed against its own type and kept, including the members that are None
    if len(value) != len(subtypes):
        msg = (
            f"Value of type {type(value)} is invalid for {name}, "
            f"expected value of type {value_type}"
        )
        raise TypeError(msg)
    return tuple(
        parse_value(f"{name}[{index}]", subvalue, subtype, allow_value_convert=allow_value_convert)
        for index, (subvalue, subtype) in enumerate(zip(value, subtypes, strict=True))
    )


def _parse_sequence(
    name: str,
    value: Any,
    value_type: Any,
    origin: Any,
    allow_value_convert: bool,
) -> Any:
    """
    Parse a value against a homogeneous sequence annotation.

    :param name: Name of the value, used in error messages.
    :param value: The raw (json) value to parse.
    :param value_type: The sequence annotation to parse against.
    :param origin: The unsubscripted origin of the annotation.
    :param allow_value_convert: Whether conversion of common type mistakes is allowed.
    """
    subtypes = get_args(value_type)
    # a None member is only kept when the element type admits it, so a plain annotation
    # like list[str] still shrugs off the nulls a client may have sent along
    keep_none = bool(subtypes) and (
        subtypes[0] is NoneType
        or (get_origin(subtypes[0]) in (Union, UnionType) and NoneType in get_args(subtypes[0]))
    )
    # For abstract types like Sequence and Iterable, use list as the concrete type
    concrete_type = list if origin in (Sequence, Iterable) else origin
    return concrete_type(
        parse_value(name, subvalue, subtypes[0], allow_value_convert=allow_value_convert)
        for subvalue in value
        if subvalue is not None or keep_none
    )


def _parse_dict(
    name: str,
    value: Any,
    value_type: Any,
    allow_value_convert: bool,
) -> dict[Any, Any]:
    """
    Parse a value against a dict annotation.

    :param name: Name of the value, used in error messages.
    :param value: The raw (json) value to parse.
    :param value_type: The dict annotation to parse against.
    :param allow_value_convert: Whether conversion of common type mistakes is allowed.
    """
    subkey_type = get_args(value_type)[0]
    subvalue_type = get_args(value_type)[1]
    return {
        parse_value(f"{name} key", subkey, subkey_type): parse_value(
            f"{name}[{subkey}]", subvalue, subvalue_type, allow_value_convert=allow_value_convert
        )
        for subkey, subvalue in value.items()
    }


def _parse_union(
    name: str,
    value: Any,
    value_type: Any,
    allow_value_convert: bool,
) -> Any:
    """
    Parse a value against a union annotation.

    :param name: Name of the value, used in error messages.
    :param value: The raw (json) value to parse.
    :param value_type: The union annotation to parse against.
    :param allow_value_convert: Whether conversion of common type mistakes is allowed.
    """
    sub_value_types = get_args(value_type)
    if value is None and NoneType in sub_value_types:
        # an optional annotation with no value needs no further parsing
        return None
    # try them all strictly first, so an int matches `int` before `float` in a union,
    # then retry with conversion so a JSON whole number is accepted for `float | None`
    convert_passes = (False, True) if not allow_value_convert else (True,)
    for convert in convert_passes:
        for sub_arg_type in sub_value_types:
            try:
                return parse_value(name, value, sub_arg_type, allow_value_convert=convert)
            except KeyError, TypeError, ValueError, MissingField:
                pass
    # if we get to this point, all possibilities failed
    # find out if we should raise or log this
    err = f"Value of type {type(value)} is invalid for {name}, expected value of type {value_type}"
    if NoneType not in sub_value_types:
        # raise exception, we have no idea how to handle this value
        raise TypeError(err)
    # failed to parse the (sub) value but None allowed, log only
    logging.getLogger(__name__).warning(err)
    return None


def _convert_common_value(value: Any, value_type: Any) -> Any:
    """
    Convert common type mistakes in raw (json) data, or return the value untouched.

    :param value: The raw (json) value to convert.
    :param value_type: The type to convert the value to.
    """
    if value_type is float and isinstance(value, int):
        return float(value)
    if value_type is int and isinstance(value, float):
        return int(value)
    if value_type is int and isinstance(value, str) and value.isnumeric():
        return int(value)
    if value_type is float and isinstance(value, str) and value.isnumeric():
        return float(value)
    if value_type is bool and isinstance(value, str | int):
        return try_parse_bool(value)
    return value


def _redact_secrets(data: Any, secret: bool) -> Any:
    """
    Return decoded API message data with its secrets replaced by the placeholder.

    :param data: Decoded API message data (dicts, lists and scalars).
    :param secret: Whether every string in the data is a secret.
    """
    if isinstance(data, str):
        if (secret and data) or data.startswith(_EMBEDDED_IMAGE_PREFIX):
            return _REDACTED
        return _RE_JWT.sub(_REDACTED, data) if "eyJ" in data else data
    if isinstance(data, list):
        return [_redact_secrets(item, secret) for item in data]
    if isinstance(data, dict):
        return {
            key: _redact_secrets(value, secret or _is_secret_key(key))
            for key, value in data.items()
        }
    return data


def _is_secret_key(key: str) -> bool:
    """
    Return whether every string under the given key of API message data is a secret.

    :param key: A key of decoded API message data.
    """
    lowered = key.lower()
    return lowered in _SECRET_KEYS or lowered.endswith(_SECRET_KEY_SUFFIXES)
