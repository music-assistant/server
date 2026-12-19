"""Tests for the setup flow of the MPD Library provider against a real MPD."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web
from music_assistant_models.enums import FlowStepType

from music_assistant.providers.mpd_library.constants import (
    ACCESS_HTTP,
    ACCESS_LOCAL,
    CONF_AUDIO_ACCESS,
    CONF_HOST,
    CONF_HTTP_BASE_URL,
    CONF_MUSIC_DIRECTORY,
)
from tests.controllers.storage.conftest import make_location, set_locations

from .conftest import _free_port

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from music_assistant_models.setup_flow import SetupFlowStep

    from music_assistant.mass import MusicAssistant

    from .conftest import MPDServer


@pytest.fixture(autouse=True)
def _media_location(e2e_mass: MusicAssistant, tmp_path: Path) -> None:
    """
    Make the temporary folder of the test a storage location music sources may read.

    :param e2e_mass: The Music Assistant that runs the flow.
    :param tmp_path: The temporary folder of the test, which holds the music of its MPD.
    """
    set_locations(e2e_mass.storage, make_location(tmp_path))


@pytest.fixture
async def music_web_server(mpd_server: MPDServer) -> AsyncGenerator[str]:
    """
    Serve the music directory of the test's MPD over HTTP, and return its base URL.

    :param mpd_server: The MPD of the test.
    """
    app = web.Application()
    app.router.add_static("/music", mpd_server.music_directory)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        yield f"http://127.0.0.1:{port}/music"
    finally:
        await runner.cleanup()


async def _submit(
    mass: MusicAssistant, step: SetupFlowStep, values: dict[str, Any]
) -> SetupFlowStep:
    """
    Submit a form step of a flow and return the next step.

    :param mass: The Music Assistant that runs the flow.
    :param step: The form step.
    :param values: The values to submit.
    """
    assert step.type == FlowStepType.FORM
    return await mass.config.submit_setup_flow(step.flow_id, values)


def _error_keys(step: SetupFlowStep) -> dict[str, str]:
    """
    Return the translation key of each error of a step, by field.

    Read it before the next submit, which clears the errors of the step.

    :param step: The step.
    """
    return {field: ref.key for field, ref in step.error_translations.items()}


async def test_a_local_server_is_set_up_with_its_music_directory(
    e2e_mass: MusicAssistant, mpd_server: MPDServer
) -> None:
    """On MPD's unix socket the music directory is filled in, and the source is created."""
    step = await e2e_mass.config.setup_provider("mpd_library")
    step = await _submit(e2e_mass, step, {CONF_HOST: str(mpd_server.socket_path)})

    assert step.step_id == "audio"
    values = {entry.key: entry.value for entry in step.entries}
    assert values[CONF_MUSIC_DIRECTORY] == str(mpd_server.music_directory)
    step = await _submit(e2e_mass, step, {**values, CONF_AUDIO_ACCESS: ACCESS_LOCAL})

    assert step.type == FlowStepType.FINISH
    assert step.result is not None
    assert e2e_mass.get_provider(step.result["instance_id"]) is not None


async def test_a_wrong_music_directory_is_refused(
    e2e_mass: MusicAssistant, mpd_server: MPDServer, tmp_path: Path
) -> None:
    """A folder without the songs of MPD is refused, a missing one and one outside too."""
    (tmp_path / "empty").mkdir()
    step = await e2e_mass.config.setup_provider("mpd_library")
    step = await _submit(e2e_mass, step, {CONF_HOST: "127.0.0.1", "port": mpd_server.port})

    errors = []
    for folder in (tmp_path / "empty", tmp_path / "missing", "/usr/share"):
        step = await _submit(
            e2e_mass, step, {CONF_AUDIO_ACCESS: ACCESS_LOCAL, CONF_MUSIC_DIRECTORY: str(folder)}
        )
        errors.append(_error_keys(step))

    assert errors == [
        {CONF_MUSIC_DIRECTORY: "song_not_in_music_directory"},
        {CONF_MUSIC_DIRECTORY: "music_directory_not_found"},
        {CONF_MUSIC_DIRECTORY: "folder_not_allowed"},
    ]


async def test_the_base_url_must_serve_the_music_directory(
    e2e_mass: MusicAssistant, mpd_server: MPDServer, music_web_server: str
) -> None:
    """A base URL is accepted only when the songs of MPD can be fetched below it."""
    step = await e2e_mass.config.setup_provider("mpd_library")
    step = await _submit(e2e_mass, step, {CONF_HOST: "127.0.0.1", "port": mpd_server.port})

    wrong = await _submit(
        e2e_mass,
        step,
        {CONF_AUDIO_ACCESS: ACCESS_HTTP, CONF_HTTP_BASE_URL: f"{music_web_server}/elsewhere"},
    )
    assert _error_keys(wrong) == {CONF_HTTP_BASE_URL: "song_not_at_base_url"}
    done = await _submit(
        e2e_mass, wrong, {CONF_AUDIO_ACCESS: ACCESS_HTTP, CONF_HTTP_BASE_URL: music_web_server}
    )

    assert done.type == FlowStepType.FINISH


async def test_an_unreachable_server_is_reported(e2e_mass: MusicAssistant) -> None:
    """A server that does not answer is reported on the first step."""
    step = await e2e_mass.config.setup_provider("mpd_library")
    step = await _submit(e2e_mass, step, {CONF_HOST: "127.0.0.1", "port": _free_port()})

    assert step.step_id == "user"
    assert _error_keys(step) == {"base": "connect_failed"}


@pytest.mark.parametrize("mpd_server", [{"password": "s3cret"}], indirect=True)
async def test_the_password_is_checked(e2e_mass: MusicAssistant, mpd_server: MPDServer) -> None:
    """A wrong password is reported; the right one leads on to the audio step."""
    step = await e2e_mass.config.setup_provider("mpd_library")
    wrong = await _submit(
        e2e_mass, step, {CONF_HOST: "127.0.0.1", "port": mpd_server.port, "password": "nope"}
    )
    assert _error_keys(wrong) == {"base": "password_refused"}
    right = await _submit(
        e2e_mass, wrong, {CONF_HOST: "127.0.0.1", "port": mpd_server.port, "password": "s3cret"}
    )

    assert right.step_id == "audio"


@pytest.mark.parametrize("mpd_server", [{"password": "s3cret"}], indirect=True)
async def test_a_missing_password_is_reported(
    e2e_mass: MusicAssistant, mpd_server: MPDServer
) -> None:
    """A server that needs a password, set up without one, says so on the first step."""
    step = await e2e_mass.config.setup_provider("mpd_library")
    step = await _submit(e2e_mass, step, {CONF_HOST: "127.0.0.1", "port": mpd_server.port})

    assert step.step_id == "user"
    assert _error_keys(step) == {"base": "password_needed"}
