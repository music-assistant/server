"""Tests for the part of the troubleshooter that asks an AI engine: its reply and suggestions."""

from __future__ import annotations

import pytest
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.controllers.config.troubleshoot.ai import (
    AIReply,
    get_suggested_changes,
    parse_ai_reply,
)

SETTINGS = {
    "flow_mode": ConfigEntry(key="flow_mode", type=ConfigEntryType.BOOLEAN, value=False),
    "delay": ConfigEntry(key="delay", type=ConfigEntryType.INTEGER, value=0, range=(-500, 500)),
    "quality": ConfigEntry(
        key="quality",
        type=ConfigEntryType.STRING,
        value="high",
        options=[
            ConfigValueOption("high"),
            ConfigValueOption("low"),
            ConfigValueOption("lowest", disabled=True),
        ],
    ),
    "sample_rate": ConfigEntry(
        key="sample_rate",
        type=ConfigEntryType.INTEGER,
        value=44100,
        options=[ConfigValueOption(44100), ConfigValueOption(48000)],
    ),
}


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            '{"answer": "Try a lower quality.", "settings": [{"key": "quality"}], '
            '"analysis": "Network too slow."}',
            AIReply("Try a lower quality.", "Network too slow.", [{"key": "quality"}]),
        ),
        # a model that wraps the JSON in a code fence, or writes around it
        (
            '```json\n{"answer": "A", "settings": [], "analysis": "B"}\n```',
            AIReply("A", "B"),
        ),
        ('Here you go: {"answer": "A", "analysis": "B"} Hope it helps!', AIReply("A", "B")),
        # an answer or analysis alone stands in for the other
        ('{"answer": "A"}', AIReply("A", "A")),
        ('{"analysis": "B", "settings": "none"}', AIReply("B", "B")),
        # a reply that is no JSON is the answer itself, without suggestions
        ("Restart the player.", AIReply("Restart the player.", "Restart the player.")),
        ('{"answer": "A", broken', AIReply('{"answer": "A", broken', '{"answer": "A", broken')),
    ],
)
def test_parse_ai_reply(reply: str, expected: AIReply) -> None:
    """A reply is read as JSON where it holds it, else as the answer itself."""
    assert parse_ai_reply(reply) == expected


@pytest.mark.parametrize("reply", ["", "  ", '{"settings": []}', '{"answer": 5}'])
def test_parse_ai_reply_without_an_answer(reply: str) -> None:
    """A reply without an answer is no reply."""
    with pytest.raises(ValueError, match="answer"):
        parse_ai_reply(reply)


def test_suggested_changes_are_validated() -> None:
    """Only a setting that was sent, with a value it takes and is not in effect, is offered."""
    suggested = [
        "flow_mode",
        {"key": "unknown", "value": True},
        {"key": "flow_mode", "value": "yes"},
        {"key": "flow_mode", "value": True},
        # the same setting twice
        {"key": "flow_mode", "value": False},
        {"key": "delay", "value": 900},
        {"key": "delay", "value": 2.5},
        {"key": "delay", "value": 0},
        {"key": "quality", "value": "lowest"},
        {"key": "quality", "value": "high"},
        # a model gives the value of an option as a string or as a number
        {"key": "sample_rate", "value": "48000"},
    ]

    changes = get_suggested_changes(suggested, SETTINGS)

    assert [(change.key, change.value) for change in changes] == [
        ("flow_mode", True),
        ("sample_rate", 48000),
    ]


def test_suggested_changes_are_capped() -> None:
    """No more than three settings are offered."""
    suggested = [
        {"key": "flow_mode", "value": True},
        {"key": "delay", "value": -20.0},
        {"key": "quality", "value": "low"},
        {"key": "sample_rate", "value": 48000},
    ]

    changes = get_suggested_changes(suggested, SETTINGS)

    assert [(change.key, change.value) for change in changes] == [
        ("flow_mode", True),
        ("delay", -20),
        ("quality", "low"),
    ]
    # the entries are copies, set to the suggested values
    assert SETTINGS["flow_mode"].value is False
