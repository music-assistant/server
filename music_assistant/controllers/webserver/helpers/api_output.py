"""What the API sends a client: the resolvers that shape a result while it is serialized."""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Any

from music_assistant_models.media_items.metadata import IMAGE_PROXY_ID_RESOLVER
from music_assistant_models.queue_ids import CLIENT_QUEUE_ID_RESOLVER
from music_assistant_models.translations import TRANSLATION_RESOLVER

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant import MusicAssistant

# the task that serializes for an API client on a thread right now, None for a callback or a
# thread without an event loop; unlike a context variable, it does not pass to a task that is
# created meanwhile
_output = threading.local()
_NOT_SERIALIZING = object()


@contextmanager
def api_output_context(mass: MusicAssistant, locale: str | None) -> Iterator[None]:
    """
    Serialize for an API client inside the block.

    What the block serializes gets image proxy ids, texts in the locale of the client and each
    queue named by the id of its player. A task created in the block keeps naming a queue by
    its own id.

    :param mass: The MusicAssistant instance.
    :param locale: The UI locale of the client, None for the default.
    """
    image_token = IMAGE_PROXY_ID_RESOLVER.set(mass.metadata.get_image_proxy_id)
    translation_token = TRANSLATION_RESOLVER.set(
        partial(mass.translations.get_translation, locale=locale)
    )
    queue_token = CLIENT_QUEUE_ID_RESOLVER.set(partial(_client_queue_id, mass))
    serializer_before = getattr(_output, "serializer", _NOT_SERIALIZING)
    _output.serializer = _current_task()
    try:
        yield
    finally:
        _output.serializer = serializer_before
        CLIENT_QUEUE_ID_RESOLVER.reset(queue_token)
        TRANSLATION_RESOLVER.reset(translation_token)
        IMAGE_PROXY_ID_RESOLVER.reset(image_token)


def _client_queue_id(mass: MusicAssistant, queue_id: str) -> str:
    """
    Return the id a client knows a queue by, inside the serialization for a client.

    A task created during a serialization copies this resolver with the context, and one that
    starts eagerly runs its first step inside the serialization. Outside the serialization
    that bound it, the resolver returns the id as it is, so such a task saves a queue under its
    own id.

    :param mass: The MusicAssistant instance.
    :param queue_id: The id of a queue, or of another source of a player.
    """
    if getattr(_output, "serializer", _NOT_SERIALIZING) is not _current_task():
        return queue_id
    return mass.player_queues.player_id_for(queue_id)


def _current_task() -> asyncio.Task[Any] | None:
    """Return the task that runs now, None in a callback or a thread without an event loop."""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None
