"""Which volume control a player takes when its settings are saved."""

from __future__ import annotations

import pytest
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import IdentifierType, PlayerFeature
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    CONF_ENABLED,
    CONF_PROTOCOL_KEY_SPLITTER,
    CONF_VOLUME_CONTROL,
)

from .harness import Scenario

LIVING = {
    IdentifierType.MAC_ADDRESS: "54:78:C9:E6:0D:B0",
    IdentifierType.IP_ADDRESS: "192.168.1.30",
}


@pytest.mark.skipif(
    not hasattr(ConfigEntry, "check_offered"),
    reason="needs a models release that checks offered config options",
)
async def test_a_player_with_native_volume_takes_no_dlna_volume_control(
    scenario: Scenario,
) -> None:
    """A SoundTouch controls its own volume, so its DLNA output is no choice for it."""
    soundtouch = await scenario.add_provider("bose_soundtouch")
    dlna = await scenario.add_provider("dlna")
    native = soundtouch.protocol("soundtouch_living", "Living", identifiers=LIVING)
    audio = dlna.protocol("dlna_living", "Living", role="audio", identifiers=LIVING)
    await scenario.register(native)
    await scenario.register(audio)
    await scenario.idle()
    player_id = scenario.single_player(native, audio).player_id

    with pytest.raises(InvalidDataError):
        await scenario.mass.config.save_player_config(
            player_id, {CONF_VOLUME_CONTROL: "dlna_living"}
        )

    config = await scenario.mass.config.get_player_config(player_id)
    assert config.values[CONF_VOLUME_CONTROL].value != "dlna_living"


async def test_an_output_switched_on_takes_the_volume_control_in_the_same_save(
    scenario: Scenario,
) -> None:
    """A player without volume of its own switches on its DLNA output and hands it the volume."""
    wiim = await scenario.add_provider("wiim")
    dlna = await scenario.add_provider("dlna")
    native = wiim.protocol(
        "wiim_living",
        "Living",
        identifiers=LIVING,
        supported_features={PlayerFeature.PLAY_MEDIA, PlayerFeature.PAUSE},
    )
    audio = dlna.protocol("dlna_living", "Living", role="audio", identifiers=LIVING)
    await scenario.register(native)
    await scenario.register(audio)
    await scenario.idle()
    player_id = scenario.single_player(native, audio).player_id
    switch = f"dlna_living{CONF_PROTOCOL_KEY_SPLITTER}{CONF_ENABLED}"
    await scenario.configure_player(player_id, **{switch: False})

    save = await scenario.command(
        scenario.mass.config.save_player_config(
            player_id, {switch: True, CONF_VOLUME_CONTROL: "dlna_living"}
        )
    )
    await scenario.advance(30)
    await save

    config = await scenario.mass.config.get_player_config(player_id)
    assert config.values[CONF_VOLUME_CONTROL].value == "dlna_living"
