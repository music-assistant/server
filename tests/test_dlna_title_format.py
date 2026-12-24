"""Tests for DLNA title formatting."""

from types import SimpleNamespace
from typing import cast

import defusedxml.ElementTree as DefusedET
import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.dlna.player import DLNAPlayer


@pytest.mark.parametrize("utf8", [False, True])
@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("title", "Grüße & Mehr"),
        ("title-artist-album", "Grüße & Mehr - Ärzte - Öl"),
        ("title-artist-album-slash", "Grüße & Mehr / Ärzte / Öl"),
    ],
)
def test_display_metadata(setting: str, expected: str, utf8: bool) -> None:
    """Keep the title and other fields intact in each output format."""
    media = PlayerMedia(
        uri="http://example.test/track.mp3",
        media_type=MediaType.TRACK,
        title="Grüße & Mehr",
        artist="Ärzte",
        album="Öl",
        duration=120,
        queue_item_id="1",
    )
    player = cast(
        "DLNAPlayer",
        SimpleNamespace(
            get_config_value=lambda key, **_kwargs: utf8 if key == "dlna_title_utf8" else setting
        ),
    )
    result, metadata = DLNAPlayer._display_metadata(player, media, media.uri, False)
    root = DefusedET.fromstring(metadata)
    title = root.find(".//{http://purl.org/dc/elements/1.1/}title")
    artist = root.find(".//{urn:schemas-upnp-org:metadata-1-0/upnp/}artist")
    assert title is not None
    assert title.text == expected
    assert artist is not None
    assert artist.text == "Ärzte"
    assert media.title == "Grüße & Mehr"
    assert result.title == expected
    assert ("Grüße" in metadata) is utf8
    assert ("Ärzte" in metadata) is utf8
    assert ("&#196;rzte" in metadata) is not utf8
