"""Problems a provider or a player protocol offers in the troubleshooter of Music Assistant."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

# a player plays ahead of or behind the other players of its group, or the picture on the TV
PROBLEM_OUT_OF_SYNC: Final[str] = "out_of_sync"


@dataclass(frozen=True)
class TroubleshootProblem:
    """
    A problem the troubleshooter offers as a card, with the settings that help with it.

    Picking the card offers its settings, set to the proposed values, for the user to save. When
    every proposed value is in effect already and none is for the user to set, the troubleshooter
    goes on to report the problem instead.

    Its texts come from the strings of the provider that declares it: the card label is
    ``config_entries.troubleshoot_problem.options.<id>`` (with an optional
    ``option_descriptions.<id>``) and the explanation above the settings is
    ``config_entries.troubleshoot_<id>.label``. A problem the troubleshooter shares between
    providers, such as ``out_of_sync``, has its card label in the common strings already.

    A problem with a hand-over first asks the user to pick between that and the settings, under
    ``config_entries.troubleshoot_<id>_fix``: its ``label`` is the question and its ``options``
    (with optional ``option_descriptions``) are ``<handover_step_id>`` and ``change_settings``.
    The step the hand-over finishes on has its title and description under
    ``setup_flow.<handover_step_id>``, which also tell where to find what it hands over to, for a
    client that does not know the step.
    """

    # id: the slug of the problem
    id: str
    # settings: the settings that help, by their bare config key, each with the value to propose;
    # None leaves the value to the user, who starts from the current one
    settings: dict[str, ConfigValueType] = field(default_factory=dict)
    # handover_step_id: for a problem of a player protocol, the FINISH step a client hands over
    # on to something else that helps, such as a page of the provider, offered next to the
    # settings; its result holds the player_id
    handover_step_id: str | None = None
