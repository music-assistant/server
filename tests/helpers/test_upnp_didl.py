"""Tests for the DIDL-Lite metadata handed to UPnP players."""

import pytest

from music_assistant.helpers.upnp import create_didl_metadata
from music_assistant.models.player import PlayerMedia

_BASE_URL = "http://192.168.1.124:8097"


@pytest.mark.parametrize(
    ("utf8", "title"),
    [(False, "Gr&#252;&#223;e &amp; Mehr"), (True, "Grüße &amp; Mehr")],
)
def test_metadata_unicode_and_xml_escaping(utf8: bool, title: str) -> None:
    """Preserve XML escaping with either representation of non-ASCII characters."""
    media = PlayerMedia(uri="http://example.test/ö.mp3", title="Grüße & Mehr")
    metadata = create_didl_metadata(media, utf8=utf8)
    assert f"<dc:title>{title}</dc:title>" in metadata
    assert ">http://example.test/&#246;.mp3</res>" in metadata


def test_metadata_uses_numeric_references_by_default() -> None:
    """Keep the existing non-ASCII representation as the default."""
    media = PlayerMedia(uri="http://example.test/track.mp3", title="Grüße & Mehr")
    assert "<dc:title>Gr&#252;&#223;e &amp; Mehr</dc:title>" in create_didl_metadata(media)


def _seeked_track() -> PlayerMedia:
    """Return a track started 4 s before its end."""
    return PlayerMedia(
        uri="library://track/1",
        title="Buena",
        duration=198,
        stream_duration=4,
        queue_item_id="q2",
    )


@pytest.mark.parametrize(
    ("url", "duration"),
    [
        (f"{_BASE_URL}/flow/session1/queue1/q2/player1.flac", "00:03:18"),
        (f"{_BASE_URL}/single/session1/queue1/q2/player1.flac", "00:00:04"),
    ],
    ids=["flow", "single_item"],
)
def test_only_a_flow_gets_the_whole_track_after_a_seek(url: str, duration: str) -> None:
    """A stream of one item ends after the seconds left; a flow carries on into the next track."""
    didl = create_didl_metadata(_seeked_track(), url)

    assert f'<res duration="{duration}"' in didl


def test_a_track_played_from_its_start_gets_its_duration() -> None:
    """Without a seek, the duration is the track's own."""
    media = PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="q2")

    didl = create_didl_metadata(media, f"{_BASE_URL}/single/session1/queue1/q2/player1.flac")

    assert '<res duration="00:03:18"' in didl


@pytest.mark.parametrize(
    ("duration", "told"), [(198, "00:03:18"), (198.0, "00:03:18"), (198.6, "00:03:19")]
)
def test_a_duration_is_told_in_whole_seconds(duration: float, told: str) -> None:
    """A whole duration reads as before, one with a fraction as the nearest second."""
    media = PlayerMedia(
        uri="library://track/1", title="Buena", duration=duration, queue_item_id="q2"
    )

    didl = create_didl_metadata(media, f"{_BASE_URL}/single/session1/queue1/q2/player1.flac")

    assert f'<res duration="{told}"' in didl


@pytest.mark.parametrize(("served_as_file", "flag"), [(True, "01"), (False, "00")])
@pytest.mark.parametrize(("codec", "mime_type"), [("wav", "audio/wav"), ("mp3", "audio/mpeg")])
def test_only_a_track_served_as_a_file_offers_byte_seek(
    served_as_file: bool, flag: str, codec: str, mime_type: str
) -> None:
    """The metadata says what the stream itself answers: parts only of a file."""
    media = PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="q2")
    url = f"{_BASE_URL}/single/session1/queue1/q2/player1.{codec}"

    didl = create_didl_metadata(media, url, served_as_file)

    assert f'protocolInfo="http-get:*:{mime_type}:DLNA.ORG_OP={flag};' in didl


def test_a_stream_without_a_duration_offers_no_byte_seek() -> None:
    """A flow stream or a radio station answers no request for a part."""
    media = PlayerMedia(uri="library://radio/1", title="Station")

    didl = create_didl_metadata(media, f"{_BASE_URL}/flow/session1/queue1/q2/player1.flac")

    assert "DLNA.ORG_OP=00;" in didl
