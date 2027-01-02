"""
Tests for the per-player AudioSource session record.

The session holds what an external source is, who owns it and what it reports,
without any of it living in a queue item. These tests drive the sessions and the mixin directly.
"""

from collections import defaultdict
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, ProviderFeature, StreamType
from music_assistant_models.media_items import AudioFormat, AudioSource
from music_assistant_models.media_items.provider_mapping import ProviderMapping
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.players import PlayerController
from music_assistant.controllers.players.audio_source_sessions import (
    AudioSourceSession,
    AudioSourceSessions,
)
from music_assistant.controllers.players.audio_sources import PlayerAudioSourcesMixin
from music_assistant.controllers.players.state_updates import PLAYER_UPDATE_DEBOUNCE
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.plugin import PluginProvider

PLAYER_ID = "player-1"
PROVIDER_INSTANCE = "spotify_connect--abc"
SOURCE_ID = "main"


def _audio_source(item_id: str = SOURCE_ID, *, can_seek: bool = False) -> AudioSource:
    return AudioSource(
        item_id=item_id,
        provider=PROVIDER_INSTANCE,
        name="Spotify Connect",
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain="spotify_connect",
                provider_instance=PROVIDER_INSTANCE,
            )
        },
        can_play_pause=True,
        can_seek=can_seek,
    )


class _Controller(PlayerAudioSourcesMixin):
    """Minimal stand-in for the parts of PlayerController the mixin relies on."""

    def __init__(self, provider: object | None) -> None:
        self.mass = MagicMock()
        self.mass.get_provider.return_value = provider
        # the sessions reach this stand-in as the players controller
        self.mass.players = self
        self.refresh_source = self.mass.streams.audio_processing.refresh_source = MagicMock()
        self.audio_sources = AudioSourceSessions(self.mass)
        # kept under its own name so assertions can read the mock's call record
        self.log_mock = MagicMock()
        self.logger = self.log_mock
        self.updated_players: list[str] = []
        self.players: dict[str, MagicMock] = defaultdict(MagicMock)

    def get_player(self, player_id: str, *_args: object) -> Any:
        """Return a player for any id."""
        return self.players[player_id]

    def trigger_player_update(
        self,
        player_id: str,
        force_update: bool = False,
        debounce_delay: float = PLAYER_UPDATE_DEBOUNCE,
    ) -> None:
        """Record that a player update was signalled."""
        self.updated_players.append(player_id)


def _streamdetails(metadata: StreamMetadata) -> StreamDetails:
    return StreamDetails(
        provider=PROVIDER_INSTANCE,
        item_id=SOURCE_ID,
        audio_format=AudioFormat(content_type=ContentType.PCM_S16LE),
        media_type=MediaType.AUDIO_SOURCE,
        stream_type=StreamType.CUSTOM,
        stream_metadata=metadata,
    )


def _plugin_provider(*, with_feature: bool = True) -> MagicMock:
    provider = MagicMock(spec=PluginProvider)
    provider.instance_id = PROVIDER_INSTANCE
    provider.supported_features = {ProviderFeature.AUDIO_SOURCE} if with_feature else set()
    return provider


def test_no_session_by_default() -> None:
    """A player with nothing playing on it has no session and no source."""
    ctrl = _Controller(_plugin_provider())
    assert ctrl.audio_sources.get(PLAYER_ID) is None
    assert ctrl.get_player_audio_source(PLAYER_ID) is None


def test_started_session_resolves_source_and_provider() -> None:
    """A started session resolves to its AudioSource and owning plugin."""
    provider = _plugin_provider()
    ctrl = _Controller(provider)
    source = _audio_source()
    session = ctrl.audio_sources.start(PLAYER_ID, source, PROVIDER_INSTANCE)

    assert session.player_id == PLAYER_ID
    assert session.source_id == SOURCE_ID
    assert session.streamdetails is None
    assert session.stream_metadata is None
    assert session.stream_session_id is None
    assert session.started_at > 0

    assert ctrl.audio_sources.get(PLAYER_ID) is session
    assert ctrl.get_player_audio_source(PLAYER_ID) == (source, provider)


def test_starting_a_second_session_replaces_the_first() -> None:
    """A player outputs one source at a time, so a new session replaces the old."""
    ctrl = _Controller(_plugin_provider())
    first = ctrl.audio_sources.start(PLAYER_ID, _audio_source("first"), PROVIDER_INSTANCE)
    second = ctrl.audio_sources.start(PLAYER_ID, _audio_source("second"), PROVIDER_INSTANCE)

    current = ctrl.audio_sources.get(PLAYER_ID)
    assert current is second
    assert current.source_id == "second"
    cast("MagicMock", ctrl.mass.streams.audio_processing.clear_source).assert_called_once_with(
        PLAYER_ID, first.playback_session_id
    )


def test_ending_a_session_drops_and_returns_it() -> None:
    """Ending a session removes it from the player and hands it back."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    assert ctrl.audio_sources.end(PLAYER_ID) is session
    cast("MagicMock", ctrl.mass.streams.audio_processing.clear_source).assert_called_once_with(
        PLAYER_ID, session.playback_session_id
    )
    assert ctrl.audio_sources.get(PLAYER_ID) is None
    # ending twice is harmless
    assert ctrl.audio_sources.end(PLAYER_ID) is None


def test_sessions_are_isolated_per_player() -> None:
    """A session on one player is invisible to another."""
    ctrl = _Controller(_plugin_provider())
    ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    assert ctrl.audio_sources.get("player-2") is None
    assert ctrl.get_player_audio_source("player-2") is None


def test_source_unresolvable_when_provider_is_gone() -> None:
    """A session whose plugin has unloaded resolves to nothing."""
    ctrl = _Controller(None)
    ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    assert ctrl.audio_sources.get(PLAYER_ID) is not None
    assert ctrl.get_player_audio_source(PLAYER_ID) is None


def test_source_unresolvable_when_the_feature_was_turned_off() -> None:
    """A provider that dropped the AUDIO_SOURCE feature at runtime is skipped."""
    ctrl = _Controller(_plugin_provider(with_feature=False))
    ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    assert ctrl.get_player_audio_source(PLAYER_ID) is None


def test_source_unresolvable_when_the_provider_delivers_no_audio_sources() -> None:
    """
    A provider without the AudioSource contract behind the instance id is skipped.

    It declares the AUDIO_SOURCE feature so the feature guard cannot be what
    rejects it — only the isinstance check can.
    """
    not_a_source_provider = MagicMock(spec=MusicProvider)
    not_a_source_provider.supported_features = {ProviderFeature.AUDIO_SOURCE}
    ctrl = _Controller(not_a_source_provider)
    ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    assert ctrl.get_player_audio_source(PLAYER_ID) is None


def test_metadata_update_is_accepted_before_streamdetails_exist() -> None:
    """The owning plugin can replay what it knows the moment it claims the player."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    metadata = StreamMetadata(title="Take Five", artist="Dave Brubeck")

    ctrl.audio_sources.update_metadata(PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, metadata)

    assert session.streamdetails is None
    assert session.stream_metadata is metadata
    assert session.stream_metadata_last_updated is not None
    assert ctrl.updated_players == [PLAYER_ID]


def test_metadata_update_rejected_for_another_source() -> None:
    """Metadata for a source that is not the one playing is dropped."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    ctrl.audio_sources.update_metadata(
        PLAYER_ID, "some-other-source", PROVIDER_INSTANCE, StreamMetadata(title="Nope")
    )

    assert session.stream_metadata is None
    assert ctrl.updated_players == []
    assert ctrl.log_mock.debug.called


def test_metadata_update_rejected_for_another_provider() -> None:
    """Metadata from a provider that does not own the session is dropped."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    ctrl.audio_sources.update_metadata(
        PLAYER_ID, SOURCE_ID, "airplay_receiver--xyz", StreamMetadata(title="Nope")
    )

    assert session.stream_metadata is None
    assert ctrl.updated_players == []
    assert ctrl.log_mock.debug.called


def test_metadata_update_rejected_when_nothing_is_playing() -> None:
    """Metadata for a player with no session is dropped without raising."""
    ctrl = _Controller(_plugin_provider())

    ctrl.audio_sources.update_metadata(
        PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, StreamMetadata(title="Nope")
    )

    assert ctrl.audio_sources.get(PLAYER_ID) is None
    assert ctrl.updated_players == []
    assert ctrl.log_mock.debug.called


def test_codec_update_shows_the_codec_and_keeps_the_stream_format() -> None:
    """Another codec of a running stream is published, without touching what the stream is."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    streamdetails = _streamdetails(StreamMetadata(title="Live"))
    streamdetails.audio_format = AudioFormat(
        content_type=ContentType.ALAC, codec_type=ContentType.ALAC, sample_rate=48000, bit_depth=24
    )
    decoded = AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24)
    streamdetails.decoded_audio_format = decoded
    session.attach_streamdetails(streamdetails)

    ctrl.audio_sources.update_codec(PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, ContentType.AAC)

    assert streamdetails.audio_format == AudioFormat(
        content_type=ContentType.AAC, codec_type=ContentType.AAC, sample_rate=48000, bit_depth=24
    )
    assert streamdetails.audio_format.output_format_str == "aac"
    assert streamdetails.decoded_audio_format is decoded
    ctrl.refresh_source.assert_called_once_with(PLAYER_ID)


@pytest.mark.parametrize(
    ("player_id", "source_id", "provider"),
    [
        pytest.param("player-2", SOURCE_ID, PROVIDER_INSTANCE, id="nothing_playing"),
        pytest.param(PLAYER_ID, "other", PROVIDER_INSTANCE, id="another_source"),
        pytest.param(PLAYER_ID, SOURCE_ID, "airplay_receiver", id="another_provider"),
    ],
)
def test_codec_update_of_a_source_that_does_not_play_is_dropped(
    player_id: str, source_id: str, provider: str
) -> None:
    """A codec only lands on the stream of the source that reports it."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    session.attach_streamdetails(_streamdetails(StreamMetadata(title="Live")))

    ctrl.audio_sources.update_codec(player_id, source_id, provider, ContentType.AAC)

    assert session.streamdetails is not None
    assert session.streamdetails.audio_format.content_type is ContentType.PCM_S16LE
    ctrl.refresh_source.assert_not_called()


def test_codec_update_before_the_stream_exists_is_dropped() -> None:
    """A codec reported before the first stream request has nothing to update."""
    ctrl = _Controller(_plugin_provider())
    ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    ctrl.audio_sources.update_codec(PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, ContentType.AAC)

    ctrl.refresh_source.assert_not_called()


def test_reconnecting_the_same_source_keeps_its_metadata() -> None:
    """
    A drop and reconnect re-stamps the stream token without losing what was known.

    The queue-borne path reuses the cached streamdetails on a reconnect, so the
    reported track survives one; a fresh session per stream request would blank it
    until the plugin happened to push again.
    """
    ctrl = _Controller(_plugin_provider())
    source = _audio_source()
    first = ctrl.audio_sources.start(PLAYER_ID, source, PROVIDER_INSTANCE)
    audio_details = MagicMock()
    first.active_source_audio = audio_details
    first_session_id = first.playback_session_id
    ctrl.audio_sources.update_metadata(
        PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, StreamMetadata(title="Take Five")
    )

    again = ctrl.audio_sources.start(PLAYER_ID, source, PROVIDER_INSTANCE)

    assert again is first
    assert again.stream_metadata is not None
    assert again.stream_metadata.title == "Take Five"
    assert again.started_at == first.started_at
    assert again.active_source_audio is audio_details
    cast("MagicMock", ctrl.mass.streams.audio_processing.clear_source).assert_called_once_with(
        PLAYER_ID,
        first_session_id,
        preserve_details=True,
    )


def test_selecting_a_different_source_does_not_keep_the_old_metadata() -> None:
    """A different source is a new session, so nothing carries over."""
    ctrl = _Controller(_plugin_provider())
    ctrl.audio_sources.start(PLAYER_ID, _audio_source("first"), PROVIDER_INSTANCE)
    ctrl.audio_sources.update_metadata(
        PLAYER_ID, "first", PROVIDER_INSTANCE, StreamMetadata(title="Take Five")
    )

    second = ctrl.audio_sources.start(PLAYER_ID, _audio_source("second"), PROVIDER_INSTANCE)

    assert second.source_id == "second"
    assert second.stream_metadata is None


def test_attaching_streamdetails_adopts_their_metadata() -> None:
    """The placeholder a plugin sets in get_stream_details is what the session reports."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    session.attach_streamdetails(_streamdetails(StreamMetadata(title="VBAN | Studio")))

    assert session.streamdetails is not None
    assert session.stream_metadata is not None
    assert session.stream_metadata.title == "VBAN | Studio"
    assert session.stream_metadata_last_updated is not None


def test_attaching_streamdetails_does_not_overwrite_a_reported_track() -> None:
    """A source that already reported something keeps it: the placeholder is only a fallback."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    ctrl.audio_sources.update_metadata(
        PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, StreamMetadata(title="Take Five")
    )

    session.attach_streamdetails(_streamdetails(StreamMetadata(title="Spotify Connect | Kitchen")))

    assert session.stream_metadata is not None
    assert session.stream_metadata.title == "Take Five"


def test_source_id_is_provider_scoped_and_uri_is_unique() -> None:
    """Every shipped plugin names its only source "main", so the uri is the unique handle."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    assert session.source_id == "main"
    assert session.source_uri != session.source_id
    assert session.source_uri is not None
    assert PROVIDER_INSTANCE in session.source_uri


def test_mixin_is_attached_to_the_real_player_controller() -> None:
    """The carrier is wired into PlayerController and its store is initialised."""
    mass = MagicMock()
    mass.config.get_raw_core_config_value.return_value = "INFO"
    controller = PlayerController(mass)

    assert isinstance(controller, PlayerAudioSourcesMixin)
    assert list(controller.audio_sources) == []
    assert controller.audio_sources.get("no-such-player") is None


def test_reselecting_adopts_a_rebuilt_source() -> None:
    """
    A plugin that rebuilds its source with new capabilities gets those reported.

    spotify_connect and yandex_ynison rebuild the AudioSource whenever a
    capability flag changes; ynison's _update_source_capabilities even overwrites
    the queue item's snapshot so the new flags reach the UI without waiting for
    the next play. A session that kept the first object would report stale flags.
    """
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(can_seek=False), PROVIDER_INSTANCE)
    ctrl.audio_sources.update_metadata(
        PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, StreamMetadata(title="Take Five")
    )

    rebuilt = _audio_source(can_seek=True)
    again = ctrl.audio_sources.start(PLAYER_ID, rebuilt, PROVIDER_INSTANCE)

    assert again is session
    assert again.source is rebuilt
    assert again.source.can_seek is True
    # the reported track still survives the reselect
    assert again.stream_metadata is not None
    assert again.stream_metadata.title == "Take Five"


def test_a_fallback_only_source_follows_a_changed_placeholder() -> None:
    """
    A source that never reports keeps taking its placeholder from the stream details.

    vban_receiver and sendspin never call update_stream_metadata, so the
    placeholder is all they have. Adopting one must not stop a later one landing:
    a VBAN reconnect from a different sender describes something else.
    """
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    session.attach_streamdetails(_streamdetails(StreamMetadata(title="VBAN | Studio")))
    assert session.stream_metadata is not None
    assert session.stream_metadata.title == "VBAN | Studio"

    session.attach_streamdetails(_streamdetails(StreamMetadata(title="VBAN | Booth")))
    assert session.stream_metadata.title == "VBAN | Booth"
    assert session.stream_metadata_reported is False


def test_claiming_a_session_stamps_the_stream_token() -> None:
    """A stream request claiming the live session becomes the one serving it."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)

    assert ctrl.audio_sources.claim(session, session.playback_session_id, "tok-1") is True
    assert session.stream_session_id == "tok-1"


def test_a_reconnect_does_not_take_away_a_player_the_source_is_moving_to() -> None:
    """
    Only the first stream request for a selection evicts the other players.

    A player already streaming the source reconnects through the same claim, and
    it must not undo a handover whose target has not started streaming yet.
    """
    ctrl = _Controller(_plugin_provider())
    source = _audio_source()
    session_a = ctrl.audio_sources.start("player-a", source, PROVIDER_INSTANCE)
    ctrl.audio_sources.claim(session_a, session_a.playback_session_id, "tok-a1")
    session_b = ctrl.audio_sources.start("player-b", source, PROVIDER_INSTANCE)

    # player-a's renderer drops and re-opens the stream while the move is pending
    assert ctrl.audio_sources.claim(session_a, session_a.playback_session_id, "tok-a2")

    assert ctrl.audio_sources.get("player-b") is session_b
    assert "player-b" not in ctrl.updated_players

    # the handover still completes once player-b actually streams
    assert ctrl.audio_sources.claim(session_b, session_b.playback_session_id, "tok-b1")

    assert ctrl.audio_sources.get("player-a") is None
    assert ctrl.updated_players == ["player-a"]


def test_a_claimed_token_outlives_the_stream_that_stamped_it() -> None:
    """
    The stream token records that a selection was streamed, not that it still is.

    A paused source keeps the player while its stream is torn down, and what
    separates it from one that was never streamed at all is this token.
    """
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    ctrl.audio_sources.claim(session, session.playback_session_id, "tok-1")

    session.attach_streamdetails(_streamdetails(StreamMetadata(title="Take Five")))

    assert session.stream_session_id == "tok-1"


def test_claiming_a_superseded_session_is_refused() -> None:
    """A stream request set up for a session the player has left behind is turned away."""
    ctrl = _Controller(_plugin_provider())
    first = ctrl.audio_sources.start(PLAYER_ID, _audio_source("first"), PROVIDER_INSTANCE)
    second = ctrl.audio_sources.start(PLAYER_ID, _audio_source("second"), PROVIDER_INSTANCE)

    assert ctrl.audio_sources.claim(first, first.playback_session_id, "tok-1") is False
    assert first.stream_session_id is None
    # the live session is not claimable with a stale playback token either
    assert ctrl.audio_sources.claim(second, "a-token-from-before", "tok-2") is False
    assert second.stream_session_id is None


def test_a_handover_evicts_the_old_player_only_on_claim() -> None:
    """
    A source moving between players leaves the old one only when the stream claims it.

    Starting the new session is not the commit: a takeover that never produces a
    stream request must leave the source untouched on the player that has it.
    """
    ctrl = _Controller(_plugin_provider())
    source = _audio_source()
    session_a = ctrl.audio_sources.start("player-a", source, PROVIDER_INSTANCE)
    session_b = ctrl.audio_sources.start("player-b", source, PROVIDER_INSTANCE)

    clear_source = cast("MagicMock", ctrl.mass.streams.audio_processing.clear_source)
    assert ctrl.audio_sources.get("player-a") is session_a
    assert ctrl.audio_sources.get("player-b") is session_b
    assert "player-a" not in ctrl.updated_players
    clear_source.assert_not_called()

    assert ctrl.audio_sources.claim(session_b, session_b.playback_session_id, "tok-1")

    assert ctrl.audio_sources.get("player-a") is None
    assert ctrl.updated_players == ["player-a"]
    clear_source.assert_called_once_with("player-a", session_a.playback_session_id)

    # a renderer reconnect re-claims the same session without another eviction
    assert ctrl.audio_sources.claim(session_b, session_b.playback_session_id, "tok-2")

    assert ctrl.updated_players == ["player-a"]
    clear_source.assert_called_once()


def test_a_reported_track_is_not_replaced_by_a_later_placeholder() -> None:
    """Once the source has reported, stream details stop overriding it."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    session.attach_streamdetails(_streamdetails(StreamMetadata(title="Spotify Connect | Kitchen")))

    ctrl.audio_sources.update_metadata(
        PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, StreamMetadata(title="Take Five")
    )
    assert session.stream_metadata_reported is True

    # a reconnect brings fresh stream details carrying only the placeholder again
    session.attach_streamdetails(_streamdetails(StreamMetadata(title="Spotify Connect | Kitchen")))

    assert session.stream_metadata is not None
    assert session.stream_metadata.title == "Take Five"


def test_live_source_recognised_by_the_uri_it_publishes() -> None:
    """The uri a session publishes as active source is recognised as MA's own."""
    ctrl = _Controller(_plugin_provider())
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    assert session.source_uri is not None

    assert ctrl.is_live_audio_source(session.source_uri)
    assert not ctrl.is_live_audio_source("tv")
    assert not ctrl.is_live_audio_source(PLAYER_ID)

    ctrl.audio_sources.end(PLAYER_ID)
    assert not ctrl.is_live_audio_source(session.source_uri)


def _claimed_session(ctrl: _Controller) -> AudioSourceSession:
    session = ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    ctrl.audio_sources.claim(session, session.playback_session_id, "tok-1")
    ctrl.updated_players.clear()
    return session


def test_analysis_metadata_shows_without_counting_as_the_sources_own() -> None:
    """A recognised song is shown, and the plugin's next report still replaces it."""
    ctrl = _Controller(_plugin_provider())
    session = _claimed_session(ctrl)
    recognised = StreamMetadata(title="Take Five")

    ctrl.audio_sources.show_analysis_metadata(
        session, session.playback_session_id, "tok-1", recognised
    )

    assert session.stream_metadata is recognised
    assert session.stream_metadata_reported is False
    assert ctrl.updated_players == [PLAYER_ID]
    session.attach_streamdetails(_streamdetails(StreamMetadata(title="Turntable")))
    assert session.stream_metadata is not None
    assert session.stream_metadata.title == "Turntable"


def test_analysis_metadata_never_replaces_what_the_plugin_reported() -> None:
    """Once the plugin reported, what analysis recognises is not shown."""
    ctrl = _Controller(_plugin_provider())
    session = _claimed_session(ctrl)
    owners = StreamMetadata(title="From the plugin")
    ctrl.audio_sources.update_metadata(PLAYER_ID, SOURCE_ID, PROVIDER_INSTANCE, owners)

    ctrl.audio_sources.show_analysis_metadata(
        session, session.playback_session_id, "tok-1", StreamMetadata(title="Recognised")
    )

    assert session.stream_metadata is owners


def test_analysis_metadata_of_a_superseded_stream_is_dropped() -> None:
    """A report about a stream that no longer serves the session is not shown."""
    ctrl = _Controller(_plugin_provider())
    session = _claimed_session(ctrl)
    first_playback = session.playback_session_id
    # the same source reselected keeps the session object with fresh tokens
    ctrl.audio_sources.start(PLAYER_ID, _audio_source(), PROVIDER_INSTANCE)
    ctrl.audio_sources.claim(session, session.playback_session_id, "tok-2")

    ctrl.audio_sources.show_analysis_metadata(
        session, first_playback, "tok-1", StreamMetadata(title="Old")
    )
    ctrl.audio_sources.show_analysis_metadata(
        session, session.playback_session_id, "tok-1", StreamMetadata(title="Old")
    )

    assert session.stream_metadata is None
    assert not ctrl.updated_players


def test_withdrawn_analysis_metadata_falls_back_to_the_placeholder() -> None:
    """Withdrawing restores what the stream details carry, and nothing else is touched."""
    ctrl = _Controller(_plugin_provider())
    session = _claimed_session(ctrl)
    placeholder = StreamMetadata(title="Turntable")
    session.attach_streamdetails(_streamdetails(placeholder))
    recognised = StreamMetadata(title="Take Five")
    ctrl.audio_sources.show_analysis_metadata(
        session, session.playback_session_id, "tok-1", recognised
    )

    ctrl.audio_sources.withdraw_analysis_metadata(session, StreamMetadata(title="Another report"))
    assert session.stream_metadata is recognised
    ctrl.audio_sources.withdraw_analysis_metadata(session, recognised)

    assert session.stream_metadata is placeholder
    assert ctrl.updated_players == [PLAYER_ID, PLAYER_ID]
