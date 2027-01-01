"""The analysis workers in the settings of the streams controller: pair requests and workers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

if TYPE_CHECKING:
    from music_assistant.controllers.streams.analysis_workers import (
        AnalysisWorkerPool,
        PairedWorker,
    )

_CATEGORY: Final = "audio_analysis"
# The key of each line and button ends in the id of its worker.
_REQUEST: Final = "analysis_worker_request_"
_APPROVE: Final = "analysis_worker_approve_"
_REJECT: Final = "analysis_worker_reject_"
_STATE: Final = "analysis_worker_state_"
_REMOVE: Final = "analysis_worker_remove_"
_MARKDOWN_SYNTAX: Final = re.compile(r"[!-/:-@\[-`{-~]")


def worker_config_entries(pool: AnalysisWorkerPool) -> list[ConfigEntry]:
    """
    Return a line with its buttons for every pending pair request and every paired worker.

    :param pool: The pool of analysis workers.
    """
    entries: list[ConfigEntry] = []
    for pair_request in pool.pair_requests.pending:
        name, worker_id = pair_request.name, pair_request.worker_id
        entries += [
            _entry(_REQUEST, worker_id, "request", [_as_markdown(name), pair_request.code]),
            _entry(_APPROVE, worker_id, "approve", [name]),
            _entry(_REJECT, worker_id, "reject", [name]),
        ]
    for worker in pool.workers:
        state = _state_of(pool, worker)
        entries += [
            _entry(_STATE, worker.id, state, [_as_markdown(worker.name)]),
            _entry(_REMOVE, worker.id, "remove", [worker.name]),
        ]
    return entries


async def handle_worker_config_action(pool: AnalysisWorkerPool, action: str) -> bool:
    """
    Run the action of a button of worker_config_entries().

    Returns False for an action that is not one of them.

    :param pool: The pool of analysis workers.
    :param action: The key of the button that was pressed.
    :raises ActionUnavailable: When the pair request of the button is gone.
    """
    if action.startswith(_APPROVE):
        await pool.pair_requests.approve(action.removeprefix(_APPROVE))
    elif action.startswith(_REJECT):
        pool.pair_requests.reject(action.removeprefix(_REJECT))
    elif action.startswith(_REMOVE):
        pool.remove_worker(action.removeprefix(_REMOVE))
    else:
        return False
    return True


def _entry(prefix: str, worker_id: str, text: str, params: list[str]) -> ConfigEntry:
    """Return a line (a label) or a button (an action) of a worker, with the text it shows."""
    is_line = prefix in (_REQUEST, _STATE)
    return ConfigEntry(
        key=f"{prefix}{worker_id}",
        type=ConfigEntryType.LABEL if is_line else ConfigEntryType.ACTION,
        translation_key=f"analysis_worker_{text}",
        translation_params=params,
        category=_CATEGORY,
        destructive=prefix == _REMOVE,
    )


def _state_of(pool: AnalysisWorkerPool, worker: PairedWorker) -> str:
    """Return what the links of a worker tell about it, as the name of its text."""
    connections = pool.connections_of(worker.id)
    if not connections:
        return "not_connected"
    providers = pool.mass.streams.audio_analysis.providers
    versions = {provider.domain: provider.analysis_version for provider in providers}
    for connection in connections:
        for domain, version in connection.providers.items():
            # the pool hands such a provider no link, so this worker does not analyse for it
            if domain in versions and versions[domain] != version:
                return "update"
    if any(connection.session_id is not None for connection in connections):
        return "analyzing"
    return "connected"


def _as_markdown(text: str) -> str:
    """Return a text that a label, which is read as Markdown, shows as it is."""
    # a character reference, as the app reads a backslash after a space as a line break
    return _MARKDOWN_SYNTAX.sub(lambda char: f"&#{ord(char.group())};", text)
