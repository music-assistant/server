"""
Unit tests for the volume and mute state held by the Sendspin bridge player role.

The role's copy of the volume and mute is what the visible Sendspin player
reports, and it moves in two directions: a command coming down from Sendspin,
which the bridge has to forward to its player, and state observed on the player
itself, which has to reach the Sendspin side without being pushed back at the
player it was just read from.

A role built on SelectableFormatBridgeRole also plays the format Sendspin selects
of those it lists.
"""

from unittest.mock import MagicMock
from uuid import uuid4

from aiosendspin.models.player import SupportedAudioFormat
from aiosendspin.models.types import AudioCodec
from aiosendspin.server import VolumeChangedEvent
from aiosendspin.server.audio import AudioFormat
from aiosendspin.server.roles.player.types import PlayerRoleProtocol

from music_assistant.providers.sendspin.bridge_role import (
    BridgePlayerRole,
    SelectableFormatBridgeRole,
)


def _make_role(
    *, initial_volume: int = 40, initial_muted: bool = False
) -> tuple[BridgePlayerRole, MagicMock, MagicMock, MagicMock]:
    """Build a wired-up bridge role with its client mock and volume/mute callbacks."""
    client = MagicMock()
    role = BridgePlayerRole(client=client)
    on_volume_change = MagicMock()
    on_mute_change = MagicMock()
    role.set_callbacks(
        on_audio_chunk=MagicMock(),
        on_volume_change=on_volume_change,
        on_mute_change=on_mute_change,
        on_stream_start=MagicMock(),
        on_stream_end=MagicMock(),
        initial_volume=initial_volume,
        initial_muted=initial_muted,
    )
    client.reset_mock()
    return role, client, on_volume_change, on_mute_change


def _make_selectable_role(
    formats: list[tuple[int, int]],
) -> tuple[SelectableFormatBridgeRole, MagicMock]:
    """Build a role whose client lists stereo PCM formats in its hello, with its client mock."""
    client = MagicMock()
    client.info.player_support.supported_formats = [
        SupportedAudioFormat(
            codec=AudioCodec.PCM, channels=2, sample_rate=sample_rate, bit_depth=bit_depth
        )
        for sample_rate, bit_depth in formats
    ]
    return SelectableFormatBridgeRole(client=client), client


def _plays(role: SelectableFormatBridgeRole) -> tuple[int, int, int]:
    """Return the sample rate, bit depth and channels the role asks Sendspin for."""
    requirements = role.get_audio_requirements()
    assert requirements is not None
    return requirements.sample_rate, requirements.bit_depth, requirements.channels


def _pcm(sample_rate: int, bit_depth: int) -> AudioFormat:
    """Return a stereo format as Sendspin names one."""
    return AudioFormat(sample_rate=sample_rate, bit_depth=bit_depth, channels=2)


def _emitted_volume_events(client: MagicMock) -> list[VolumeChangedEvent]:
    """Return the volume-changed events the role emitted on its client."""
    return [
        call.args[0]
        for call in client._signal_event.call_args_list
        if isinstance(call.args[0], VolumeChangedEvent)
    ]


def test_wiring_the_callbacks_seeds_the_state_the_player_is_in() -> None:
    """A bridge registering a muted player starts out reporting it as muted."""
    role, _, _, _ = _make_role(initial_volume=35, initial_muted=True)

    assert role.get_player_volume() == 35
    assert role.get_player_muted() is True


def test_a_command_from_sendspin_is_forwarded_to_the_bridge() -> None:
    """A volume or mute command is applied and handed to the bridge to carry out."""
    role, client, on_volume_change, on_mute_change = _make_role()

    role.set_player_volume(70)
    role.set_player_mute(True)

    assert role.get_player_volume() == 70
    assert role.get_player_muted() is True
    on_volume_change.assert_called_once_with(70)
    on_mute_change.assert_called_once_with(True)
    assert [(event.volume, event.muted) for event in _emitted_volume_events(client)] == [
        (70, False),
        (70, True),
    ]


def test_state_observed_on_the_player_is_not_pushed_back_at_it() -> None:
    """
    State read off the player reaches Sendspin without being sent back down.

    Forwarding it would hand the player a value it just reported, which for a
    device that answers every volume command with feedback never settles.
    """
    role, client, on_volume_change, on_mute_change = _make_role()

    role.update_player_state(volume=55, muted=True)

    assert role.get_player_volume() == 55
    assert role.get_player_muted() is True
    on_volume_change.assert_not_called()
    on_mute_change.assert_not_called()
    assert [(event.volume, event.muted) for event in _emitted_volume_events(client)] == [(55, True)]


def test_only_the_state_that_is_known_is_adopted() -> None:
    """A player that cannot report a level keeps the level the role already has."""
    role, _, _, _ = _make_role(initial_volume=40)

    role.update_player_state(volume=None, muted=True)

    assert role.get_player_volume() == 40
    assert role.get_player_muted() is True


def test_unchanged_state_is_not_announced_again() -> None:
    """Re-reading the same volume and mute off the player is not an update."""
    role, client, _, _ = _make_role(initial_volume=40, initial_muted=False)

    role.update_player_state(volume=40, muted=False)

    assert _emitted_volume_events(client) == []


def test_audio_requirements_follow_the_group_channel_resolver() -> None:
    """A bridge role receives the per-member channel selected by Sendspin."""
    role, client, _, _ = _make_role()
    client.client_id = "airplay-bridge"
    client.group.get_channel_for_player.return_value = uuid4()

    role.setup_audio_requirements()
    first_requirements = role.get_audio_requirements()

    assert first_requirements is not None
    assert first_requirements.channel_id == client.group.get_channel_for_player.return_value

    client.group.get_channel_for_player.return_value = uuid4()
    second_requirements = role.get_audio_requirements()

    assert second_requirements is not None
    assert second_requirements.channel_id == client.group.get_channel_for_player.return_value
    assert second_requirements.channel_id != first_requirements.channel_id


def test_a_stream_clear_reaches_the_bridge_that_takes_it() -> None:
    """A clear of the stream is handed to the bridge, and one wired without a callback ignores it."""
    role, _, _, _ = _make_role()
    role.on_stream_clear()

    on_stream_clear = MagicMock()
    role.set_callbacks(
        on_audio_chunk=MagicMock(),
        on_volume_change=MagicMock(),
        on_mute_change=MagicMock(),
        on_stream_start=MagicMock(),
        on_stream_end=MagicMock(),
        on_stream_clear=on_stream_clear,
    )
    role.on_stream_clear()

    on_stream_clear.assert_called_once_with()


def test_a_bridge_takes_a_timed_clear_only_when_it_asked_for_them() -> None:
    """A bridge that does not take such clears has its group clear all of its audio instead."""
    role, _, _, _ = _make_role()
    assert not role.supports_timestamped_clear()
    assert role.get_replace_lead_us() == 0

    on_stream_clear_from = MagicMock()
    role.take_timed_clears(on_stream_clear_from, lambda: 2550)

    assert role.supports_timestamped_clear()
    role.on_stream_clear_from(1_000_500, 1_000_000)
    # the audio comes again from the start of the chunk that holds the cut
    on_stream_clear_from.assert_called_once_with(1_000_000)


def test_the_replace_lead_is_read_from_the_bridge_when_it_is_asked_for() -> None:
    """The lead a timed clear needs follows the player of the bridge, in microseconds."""
    role, _, _, _ = _make_role()
    lead_ms = [2550]
    role.take_timed_clears(MagicMock(), lambda: lead_ms[0])
    assert role.get_replace_lead_us() == 2_550_000

    lead_ms[0] = 3300

    assert role.get_replace_lead_us() == 3_300_000


def test_a_selectable_role_is_a_player_role_without_a_delay_of_its_own() -> None:
    """Sendspin selects formats on it and leaves the delay of its player to the bridge."""
    role, _ = _make_selectable_role([(44100, 16)])

    assert isinstance(role, PlayerRoleProtocol)
    # a plain bridge role plays its one fixed format
    assert not isinstance(BridgePlayerRole(client=MagicMock()), PlayerRoleProtocol)
    assert role.state_supported_commands == []
    role.set_output_delay(150)
    assert role.get_output_delay_ms() == 0


def test_a_selectable_role_plays_the_format_sendspin_selects_of_those_it_lists() -> None:
    """It plays its first format by default, another listed one on request, and no other."""
    role, _ = _make_selectable_role([(44100, 16), (48000, 24)])

    assert role.set_preferred_format(None)
    assert _plays(role) == (44100, 16, 2)
    assert role.set_preferred_format(_pcm(48000, 24), AudioCodec.PCM)
    assert _plays(role) == (48000, 24, 2)
    # one it does not list leaves it on the format it plays
    assert not role.set_preferred_format(_pcm(96000, 24), AudioCodec.PCM)
    assert not role.set_preferred_format(_pcm(48000, 24), AudioCodec.FLAC)
    assert _plays(role) == (48000, 24, 2)
    assert role.set_preferred_format(None)
    assert _plays(role) == (44100, 16, 2)


def test_a_selectable_role_reports_another_format_to_the_group() -> None:
    """Its group starts a stream that plays over only when the format of the role changes."""
    role, client = _make_selectable_role([(44100, 16), (48000, 24)])

    role.set_preferred_format(None)
    role.set_preferred_format(None)
    client.group.on_role_format_changed.assert_not_called()

    role.set_preferred_format(_pcm(48000, 24), AudioCodec.PCM)

    client.group.on_role_format_changed.assert_called_once_with(role)
