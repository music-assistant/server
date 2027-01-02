"""Fixtures for the player lifecycle scenarios."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from music_assistant.constants import MASS_LOGO_ONLINE
from music_assistant.helpers.colors import get_palette_for_url

from .harness import Scenario, xfail_origin_error

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator, Generator

    from music_assistant_models.media_items import MediaItemPalette

    from music_assistant import MusicAssistant


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """
    Boot a real server with fake player providers, ready for a scenario.

    :param tmp_path: Temporary directory for the server's storage.
    """
    scenario = Scenario(tmp_path)
    # not the monkeypatch fixture: what a test patches with that is undone before the server closes
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "music_assistant.controllers.players.state_updates.get_palette_for_url",
            _get_palette_offline,
        )
        try:
            await scenario.start()
            yield scenario
        finally:
            await scenario.close()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Fail an expected failure that the test module itself did not raise."""
    report = yield
    if getattr(report, "wasxfail", None) is not None and (
        reason := xfail_origin_error(item.path, call)
    ):
        report.outcome = "failed"
        report.longrepr = reason
        del report.wasxfail
    return report


async def _get_palette_offline(
    mass: MusicAssistant, image_url: str | None
) -> MediaItemPalette | None:
    """Return the colors of an image, none for the logo, which would come from the internet."""
    if image_url == MASS_LOGO_ONLINE:
        return None
    return await get_palette_for_url(mass, image_url)
