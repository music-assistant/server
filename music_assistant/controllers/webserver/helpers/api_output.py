"""What the API sends a client: the resolvers that shape a result while it is serialized."""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

from music_assistant_models.media_items.metadata import IMAGE_PROXY_ID_RESOLVER
from music_assistant_models.queue_ids import CLIENT_QUEUE_ID_RESOLVER
from music_assistant_models.translations import TRANSLATION_RESOLVER

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant import MusicAssistant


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
    # A task created in the block copies the resolver with the context, and one that starts
    # eagerly runs its first step inside the block. So the resolver names a queue by its player
    # only for the task or thread that serializes, and for nobody once the block has ended.
    serializer: object | None = _current_task_or_thread()

    def client_queue_id(queue_id: str) -> str:
        if serializer is not _current_task_or_thread():
            return queue_id
        return mass.player_queues.player_id_for(queue_id)

    image_token = IMAGE_PROXY_ID_RESOLVER.set(mass.metadata.get_image_proxy_id)
    translation_token = TRANSLATION_RESOLVER.set(
        partial(mass.translations.get_translation, locale=locale)
    )
    queue_token = CLIENT_QUEUE_ID_RESOLVER.set(client_queue_id)
    try:
        yield
    finally:
        serializer = None
        CLIENT_QUEUE_ID_RESOLVER.reset(queue_token)
        TRANSLATION_RESOLVER.reset(translation_token)
        IMAGE_PROXY_ID_RESOLVER.reset(image_token)


def client_error_text(mass: MusicAssistant, error: Exception) -> str:
    """
    Return the text of an unexpected error of a command the way an API client receives it.

    :param mass: The MusicAssistant instance.
    :param error: The error the command raised.
    """
    if isinstance(error, KeyError) and len(error.args) == 1 and isinstance(error.args[0], str):
        # a command on a queue that is not registered fails on the lookup of the queue's id
        error = KeyError(mass.player_queues.player_id_for(error.args[0]))
    return str(error) or error.__class__.__name__


def _current_task_or_thread() -> object:
    """Return the task that runs now, or the thread when no task runs on it."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return task or threading.current_thread()
