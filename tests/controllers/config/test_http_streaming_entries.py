"""Tests for the settings a protocol only gets when it streams over HTTP."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import PlayerFeature

from music_assistant.constants import (
    CONF_ENABLE_ICY_METADATA,
    CONF_ENTRY_SAMPLE_RATES,
    CONF_PLAYBACK_METHOD,
)
from tests.common import MockProtocol

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


class _PushedProtocol(MockProtocol):
    """A protocol of a community provider that is fed its audio over a protocol of its own."""

    @property
    def uses_http_streaming(self) -> bool:
        """Return False: the audio is pushed to it."""
        return False


@pytest.mark.parametrize(
    ("protocol_class", "gets_http_entries"), [(MockProtocol, True), (_PushedProtocol, False)]
)
async def test_http_entries_follow_what_the_protocol_declares(
    mass_minimal: MusicAssistant, protocol_class: type[MockProtocol], gets_http_entries: bool
) -> None:
    """A protocol of any provider that does not stream over HTTP gets no HTTP settings."""
    _, protocol = attach_on_config(
        mass_minimal,
        "community",
        "community_1",
        features={PlayerFeature.PLAY_MEDIA},
        protocol_class=protocol_class,
    )

    keys = {entry.key for entry in await mass_minimal.config._get_protocol_config_entries(protocol)}

    assert (CONF_ENABLE_ICY_METADATA in keys) is gets_http_entries
    assert (CONF_ENTRY_SAMPLE_RATES.key in keys) is gets_http_entries
    # the settings that do not depend on HTTP streaming stay
    assert CONF_PLAYBACK_METHOD in keys
